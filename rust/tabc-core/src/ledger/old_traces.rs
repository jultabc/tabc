//! Parts of older versions that a ledger may still hold and that are accepted as they are.

use super::shape::{self, Shape, Table};
use rusqlite::Connection;
use std::collections::BTreeMap;

pub(super) const DECLARED: &str = include_str!("old_traces.sql");

/// One accepted part. A ledger may have any of them.
enum Trace {
    Table(&'static str),
    Column(&'static str, &'static str),
    Index(&'static str, &'static str),
    /// Any default of a column that every INSERT gives a value.
    Default(&'static str, &'static str),
}

const TRACES: &[Trace] = &[
    Trace::Column("messages", "sender_verified"),
    Trace::Column("messages", "verify_reason"),
    Trace::Default("messages", "schema_version"),
    Trace::Default("nodes", "protocol_version"),
    Trace::Table("sig_rejects"),
    Trace::Index("tab_routes", "ux_tab_routes_target_active"),
];

/// The names of the accepted tables that a new ledger does not have.
pub(super) fn tables() -> impl Iterator<Item = &'static str> {
    TRACES.iter().filter_map(|trace| match trace {
        Trace::Table(name) => Some(*name),
        _ => None,
    })
}

/// Takes the shape of a file and the known one; returns the shape of the file with each trace
/// that is exactly as declared, and each default that does not count, replaced by what the known
/// shape has in its place.
pub(super) fn without(seen: &Shape, known: &Shape) -> rusqlite::Result<Shape> {
    let con = Connection::open_in_memory()?;
    con.execute_batch(DECLARED)?;
    let old = shape::read(&con)?;
    let mut left = seen.clone();
    for trace in TRACES {
        match trace {
            Trace::Table(name) => swap(&mut left.tables, &old.tables, &known.tables, name),
            Trace::Column(table, name) => {
                if let Some((s, o, k)) = of_table(&mut left, &old, known, table) {
                    swap(&mut s.columns, &o.columns, &k.columns, name);
                }
            }
            Trace::Default(table, name) => {
                let known = known.tables.get(*table).and_then(|t| t.columns.get(*name));
                let seen = left
                    .tables
                    .get_mut(*table)
                    .and_then(|t| t.columns.get_mut(*name));
                if let (Some(seen), Some(known)) = (seen, known) {
                    seen.default.clone_from(&known.default);
                }
            }
            Trace::Index(table, name) => {
                if let Some((s, o, k)) = of_table(&mut left, &old, known, table) {
                    swap(&mut s.indexes, &o.indexes, &k.indexes, name);
                }
            }
        }
    }
    Ok(left)
}

/// The same table of the three shapes; `None` when one of them does not have it.
fn of_table<'a>(
    seen: &'a mut Shape,
    old: &'a Shape,
    known: &'a Shape,
    name: &str,
) -> Option<(&'a mut Table, &'a Table, &'a Table)> {
    Some((
        seen.tables.get_mut(name)?,
        old.tables.get(name)?,
        known.tables.get(name)?,
    ))
}

/// Puts the known entry in the place of one that is exactly the old one, or takes it away when
/// the known shape has none.
fn swap<T: Clone + PartialEq>(
    seen: &mut BTreeMap<String, T>,
    old: &BTreeMap<String, T>,
    known: &BTreeMap<String, T>,
    name: &str,
) {
    if seen.contains_key(name) && seen.get(name) == old.get(name) {
        match known.get(name) {
            Some(entry) => seen.insert(name.to_string(), entry.clone()),
            None => seen.remove(name),
        };
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ledger::shape::{differences, known, read, KNOWN};

    /// Each trace as the change that puts it into a new ledger, then changes to it that make it
    /// something else.
    const CASES: &[(&str, &[&str])] = &[
        (
            "ALTER TABLE messages ADD COLUMN sender_verified INTEGER NOT NULL DEFAULT 0",
            &["ALTER TABLE messages ADD COLUMN sender_verified INTEGER NOT NULL DEFAULT 1"],
        ),
        (
            "ALTER TABLE messages ADD COLUMN verify_reason TEXT NOT NULL DEFAULT 'legacy'",
            &["ALTER TABLE messages ADD COLUMN verify_reason TEXT DEFAULT 'legacy'"],
        ),
        (
            "ALTER TABLE messages DROP COLUMN schema_version;
             ALTER TABLE messages ADD COLUMN schema_version TEXT NOT NULL DEFAULT 'other'",
            &["ALTER TABLE messages DROP COLUMN schema_version;
               ALTER TABLE messages ADD COLUMN schema_version TEXT DEFAULT 'other'"],
        ),
        (
            "ALTER TABLE nodes DROP COLUMN protocol_version;
             ALTER TABLE nodes ADD COLUMN protocol_version TEXT NOT NULL DEFAULT 'other'",
            &["ALTER TABLE nodes DROP COLUMN protocol_version;
               ALTER TABLE nodes ADD COLUMN protocol_version BLOB NOT NULL DEFAULT 'other'"],
        ),
        (
            "CREATE TABLE sig_rejects (id INTEGER PRIMARY KEY, at TEXT NOT NULL, mid TEXT,
             sender_id TEXT NOT NULL, recipients TEXT, verify_reason TEXT NOT NULL, subject TEXT)",
            &[
                "CREATE TABLE sig_rejects (id INTEGER, at TEXT NOT NULL, mid TEXT,
                 sender_id TEXT NOT NULL, recipients TEXT, verify_reason TEXT NOT NULL,
                 subject TEXT)",
                "CREATE TABLE sig_rejects (id INTEGER PRIMARY KEY, at TEXT NOT NULL, mid TEXT,
                 sender_id TEXT NOT NULL, recipients TEXT, verify_reason TEXT NOT NULL,
                 subject TEXT, more TEXT)",
                "CREATE TABLE sig_rejects (id INTEGER PRIMARY KEY, at TEXT NOT NULL, mid TEXT,
                 sender_id TEXT NOT NULL, recipients TEXT, verify_reason TEXT NOT NULL,
                 subject TEXT);
                 CREATE INDEX more ON sig_rejects(at)",
            ],
        ),
        (
            "DROP INDEX ux_tab_routes_target_active;
             CREATE UNIQUE INDEX ux_tab_routes_target_active
                 ON tab_routes(target) WHERE revoked_at IS NULL",
            &[
                "DROP INDEX ux_tab_routes_target_active;
                 CREATE UNIQUE INDEX ux_tab_routes_target_active ON tab_routes(target)",
                "DROP INDEX ux_tab_routes_target_active;
                 CREATE INDEX ux_tab_routes_target_active
                     ON tab_routes(target) WHERE revoked_at IS NULL",
            ],
        ),
    ];

    /// How many differences are left of a new ledger after `changes` ran on it.
    fn left(changes: &[&str]) -> usize {
        let con = Connection::open_in_memory().unwrap();
        con.execute_batch(KNOWN).unwrap();
        for change in changes {
            con.execute_batch(change).unwrap();
        }
        let known = known().unwrap();
        differences(&without(&read(&con).unwrap(), &known).unwrap(), &known).len()
    }

    #[test]
    fn each_trace_and_all_of_them_are_accepted() {
        assert_eq!(CASES.len(), TRACES.len());
        let all: Vec<&str> = CASES.iter().map(|(trace, _)| *trace).collect();
        assert_eq!(left(&all), 0);
        for one in all {
            assert_eq!(left(&[one]), 0, "{one}");
        }
    }

    #[test]
    fn a_trace_in_another_form_is_not() {
        for other in CASES.iter().flat_map(|(_, others)| *others) {
            assert_eq!(left(&[other]), 1, "{other}");
        }
    }
}
