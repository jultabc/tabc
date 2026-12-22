//! The shape of a ledger: reading it from a file and comparing it with the known one.

use rusqlite::Connection;
use std::collections::btree_map::Entry;
use std::collections::BTreeMap;
use std::fmt::Debug;

pub(super) const KNOWN: &str = include_str!("shape.sql");

/// Tables by name, and the names of every trigger and view.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Shape {
    pub tables: BTreeMap<String, Table>,
    pub triggers_and_views: Vec<String>,
}

/// Columns, indexes and foreign keys of one table. `columns` and `indexes` go by name.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Table {
    pub kind: TableKind,
    pub columns: BTreeMap<String, Column>,
    pub indexes: BTreeMap<String, Index>,
    pub foreign_keys: Vec<ForeignKey>,
}

/// `Shadow` is a table in which SQLite keeps the index of a virtual table; `Unknown` is a kind
/// this crate has no name for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TableKind {
    Ordinary,
    Virtual,
    Shadow,
    Unknown,
}

/// `primary_key` is the place in the primary key from 1, or 0; `hidden` is 0 for an
/// ordinary column.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Column {
    pub declared_type: String,
    pub not_null: bool,
    pub default: Option<String>,
    pub primary_key: i64,
    pub hidden: i64,
}

/// `origin` is "c" for CREATE INDEX, "u" for UNIQUE, "pk" for PRIMARY KEY.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Index {
    pub unique: bool,
    pub origin: String,
    pub partial: bool,
    pub columns: Vec<IndexColumn>,
}

/// `name` is `None` where the index holds an expression.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexColumn {
    pub name: Option<String>,
    pub descending: bool,
    pub collation: String,
}

/// One declared foreign key. `columns` holds its (own column, column of `table`) pairs in the
/// declared order.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct ForeignKey {
    pub table: String,
    pub columns: Vec<(String, Option<String>)>,
    pub on_update: String,
    pub on_delete: String,
}

/// A name as it is written inside SQL.
pub(super) fn quoted(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

/// The shape of a new ledger made by tabc 0.3.1.
pub fn known() -> rusqlite::Result<Shape> {
    let con = Connection::open_in_memory()?;
    con.execute_batch(KNOWN)?;
    read(&con)
}

/// The shape of the open database.
pub(super) fn read(con: &Connection) -> rusqlite::Result<Shape> {
    let mut tables = BTreeMap::new();
    let mut names =
        con.prepare("SELECT name, type FROM pragma_table_list WHERE schema = 'main'")?;
    let mut found = names.query([])?;
    while let Some(row) = found.next()? {
        let (name, kind): (String, String) = (row.get(0)?, row.get(1)?);
        let kind = match kind.as_str() {
            "table" => TableKind::Ordinary,
            "virtual" => TableKind::Virtual,
            "shadow" => TableKind::Shadow,
            "view" => continue, // listed in triggers_and_views
            _ => TableKind::Unknown,
        };
        if name != "sqlite_schema" {
            tables.insert(name.clone(), read_table(con, &name, kind)?);
        }
    }
    let triggers_and_views = con
        .prepare("SELECT name FROM sqlite_master WHERE type IN ('trigger', 'view') ORDER BY name")?
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(Shape {
        tables,
        triggers_and_views,
    })
}

fn read_table(con: &Connection, name: &str, kind: TableKind) -> rusqlite::Result<Table> {
    let columns = con
        .prepare(
            "SELECT name, type, \"notnull\", dflt_value, pk, hidden FROM pragma_table_xinfo(?1)",
        )?
        .query_map([name], |r| {
            let column = Column {
                declared_type: r.get(1)?,
                not_null: r.get(2)?,
                default: r.get(3)?,
                primary_key: r.get(4)?,
                hidden: r.get(5)?,
            };
            Ok((r.get(0)?, column))
        })?
        .collect::<rusqlite::Result<_>>()?;
    let mut indexes: BTreeMap<String, Index> = con
        .prepare("SELECT name, \"unique\", origin, partial FROM pragma_index_list(?1)")?
        .query_map([name], |r| {
            let index = Index {
                unique: r.get(1)?,
                origin: r.get(2)?,
                partial: r.get(3)?,
                columns: Vec::new(),
            };
            Ok((r.get(0)?, index))
        })?
        .collect::<rusqlite::Result<_>>()?;
    for (index_name, index) in &mut indexes {
        index.columns = con
            .prepare(
                "SELECT name, \"desc\", coll FROM pragma_index_xinfo(?1) WHERE key = 1 ORDER BY seqno",
            )?
            .query_map([index_name], |r| {
                Ok(IndexColumn {
                    name: r.get(0)?,
                    descending: r.get(1)?,
                    collation: r.get(2)?,
                })
            })?
            .collect::<rusqlite::Result<_>>()?;
    }
    let foreign_keys = read_foreign_keys(con, name)?;
    Ok(Table {
        kind,
        columns,
        indexes,
        foreign_keys,
    })
}

/// The foreign keys of one table, sorted; the order they are declared in is not kept.
fn read_foreign_keys(con: &Connection, name: &str) -> rusqlite::Result<Vec<ForeignKey>> {
    let mut statement = con.prepare(
        "SELECT id, \"table\", \"from\", \"to\", on_update, on_delete
         FROM pragma_foreign_key_list(?1) ORDER BY id, seq",
    )?;
    let mut found = statement.query([name])?;
    let mut by_id: BTreeMap<i64, ForeignKey> = BTreeMap::new();
    while let Some(r) = found.next()? {
        let pair = (r.get(2)?, r.get(3)?);
        match by_id.entry(r.get(0)?) {
            Entry::Occupied(key) => key.into_mut().columns.push(pair),
            Entry::Vacant(place) => {
                place.insert(ForeignKey {
                    table: r.get(1)?,
                    columns: vec![pair],
                    on_update: r.get(4)?,
                    on_delete: r.get(5)?,
                });
            }
        }
    }
    let mut keys: Vec<ForeignKey> = by_id.into_values().collect();
    keys.sort();
    Ok(keys)
}

/// Takes the shape of a file and the known one; returns one line for each difference, with
/// the names in it. Column order is not a difference. Of a shadow table only the name counts.
pub fn differences(seen: &Shape, known: &Shape) -> Vec<String> {
    let mut found = Vec::new();
    by_name(
        "table",
        &seen.tables,
        &known.tables,
        &mut found,
        table_differences,
    );
    for name in &seen.triggers_and_views {
        if !known.triggers_and_views.contains(name) {
            found.push(format!("trigger or view {name}: not known"));
        }
    }
    found
}

/// Adds one line to `found` for each difference between a table of the file and the known one.
fn table_differences(name: &str, seen: &Table, known: &Table, found: &mut Vec<String>) {
    if seen.kind != known.kind {
        found.push(unlike(&format!("table {name}"), &seen.kind, &known.kind));
    }
    if known.kind == TableKind::Shadow {
        return;
    }
    let what = format!("column {name}");
    by_name(
        &what,
        &seen.columns,
        &known.columns,
        found,
        |c, s, k, found| {
            if s != k {
                found.push(unlike(&format!("{what}.{c}"), s, k));
            }
        },
    );
    let what = format!("index {name}");
    by_name(
        &what,
        &seen.indexes,
        &known.indexes,
        found,
        |i, s, k, found| {
            if s != k {
                found.push(unlike(&format!("{what}.{i}"), s, k));
            }
        },
    );
    if seen.foreign_keys != known.foreign_keys {
        let what = format!("foreign keys of {name}");
        found.push(unlike(&what, &seen.foreign_keys, &known.foreign_keys));
    }
}

/// The line for something that is in both shapes but not the same.
fn unlike(what: &str, seen: &dyn Debug, known: &dyn Debug) -> String {
    format!("{what}: {seen:?}, known as {known:?}")
}

/// Pairs the entries of two maps: a name in only one of them is reported, a name in both
/// goes to `compare`.
fn by_name<T>(
    what: &str,
    seen: &BTreeMap<String, T>,
    known: &BTreeMap<String, T>,
    found: &mut Vec<String>,
    mut compare: impl FnMut(&str, &T, &T, &mut Vec<String>),
) {
    for (name, s) in seen {
        match known.get(name) {
            Some(k) => compare(name, s, k, found),
            None => found.push(format!("{what} {name}: not known")),
        }
    }
    for name in known.keys().filter(|n| !seen.contains_key(*n)) {
        found.push(format!("{what} {name}: missing"));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The known shape after `sql` ran on it.
    fn after(sql: &str) -> Shape {
        let con = Connection::open_in_memory().unwrap();
        con.execute_batch(KNOWN).unwrap();
        con.execute_batch(sql).unwrap();
        read(&con).unwrap()
    }

    #[test]
    fn the_known_shape_has_no_difference_from_itself() {
        let known = known().unwrap();
        assert!(known.tables.contains_key("messages"));
        assert_eq!(differences(&known, &known), Vec::<String>::new());
    }

    #[test]
    fn column_order_is_not_a_difference() {
        let moved = after(
            "ALTER TABLE nodes DROP COLUMN dnd;
             ALTER TABLE nodes ADD COLUMN dnd INTEGER NOT NULL DEFAULT 0;",
        );
        assert_eq!(differences(&moved, &known().unwrap()), Vec::<String>::new());
    }

    #[test]
    fn every_difference_is_named() {
        let other = after(
            "CREATE TABLE extra (a TEXT);
             DROP TABLE key_rotations;
             ALTER TABLE tacs ADD COLUMN prev_tac_id TEXT;
             DROP INDEX idx_messages_tac;
             CREATE VIEW seen AS SELECT 1;",
        );
        let mut found = differences(&other, &known().unwrap());
        found.sort();
        assert_eq!(
            found,
            [
                "column tacs prev_tac_id: not known",
                "index messages idx_messages_tac: missing",
                "table extra: not known",
                "table key_rotations: missing",
                "trigger or view seen: not known",
            ]
        );
    }

    /// The known shape with `tac_links` declared as `keys` say.
    fn links(keys: &str) -> Shape {
        after(&format!(
            "DROP TABLE tac_links;
             CREATE TABLE tac_links (
                 child_tac TEXT NOT NULL, parent_tac TEXT NOT NULL,
                 linked_at TEXT NOT NULL, linked_by TEXT,
                 PRIMARY KEY (child_tac, parent_tac), {keys});
             CREATE INDEX idx_tac_links_parent ON tac_links(parent_tac);"
        ))
    }

    #[test]
    fn one_foreign_key_over_two_columns_is_not_two_foreign_keys() {
        let together = links("FOREIGN KEY (child_tac, parent_tac) REFERENCES tacs(tac_id, tac_id)");
        let found = differences(&together, &known().unwrap());
        assert_eq!(found.len(), 1);
        assert!(found[0].starts_with("foreign keys of tac_links: "));
    }

    #[test]
    fn the_order_of_foreign_keys_is_not_a_difference() {
        for (one, two) in [("child_tac", "parent_tac"), ("parent_tac", "child_tac")] {
            let seen = links(&format!(
                "FOREIGN KEY ({one}) REFERENCES tacs(tac_id),
                 FOREIGN KEY ({two}) REFERENCES tacs(tac_id)"
            ));
            assert_eq!(differences(&seen, &known().unwrap()), Vec::<String>::new());
        }
    }

    #[test]
    fn names_are_quoted() {
        assert_eq!(quoted("a\"b"), "\"a\"\"b\"");
    }
}
