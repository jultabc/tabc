//! Clauses of a ledger's tables that SQLite tells only as the text the table was made with.

use super::old_traces;
use super::shape::KNOWN;
use rusqlite::Connection;
use std::collections::BTreeMap;

/// Clauses that change what a write or a comparison does. Each must be in a table as often as
/// in the same table of a new ledger, or of an older version for a table only that one had.
const COUNTED: &[&str] = &[
    "CHECK",
    "COLLATE",
    "AUTOINCREMENT",
    "ON CONFLICT",
    "DEFERRABLE",
    "STRICT",
    "WITHOUT ROWID",
];

/// The search table; how it was made must be the same but for blanks.
const SEARCH_TABLE: &str = "messages_fts";

/// A table whose CHECK must know a state that ledgers before 0.2 did not.
const STATES: (&str, &str) = ("deliveries", "'QUARANTINED'");

/// Takes an open ledger; returns one line for each table with other clauses than it should have.
/// Tables that neither a new ledger nor an older version has are not looked at.
pub(super) fn problems(con: &Connection) -> rusqlite::Result<Vec<String>> {
    let new = Connection::open_in_memory()?;
    new.execute_batch(KNOWN)?;
    let (seen, mut known) = (texts(con)?, texts(&new)?);
    let old = Connection::open_in_memory()?;
    old.execute_batch(old_traces::DECLARED)?;
    for name in old_traces::tables() {
        known.extend(texts(&old)?.remove_entry(name));
    }
    let mut found = Vec::new();
    for (name, known) in &known {
        let Some(seen) = seen.get(name) else { continue };
        let (is, should) = (bare(seen), bare(known));
        for clause in COUNTED {
            let count = |text: &str| text.matches(clause).count();
            if count(&is) != count(&should) {
                found.push(format!(
                    "table {name}: {clause} {} times, known {}",
                    count(&is),
                    count(&should)
                ));
            }
        }
        if name == SEARCH_TABLE && without_blanks(seen) != without_blanks(known) {
            found.push(format!("table {name}: made with other options"));
        }
        if name == STATES.0 && !quotes(seen, STATES.1) {
            found.push(format!("table {name}: its CHECK has no {}", STATES.1));
        }
    }
    Ok(found)
}

/// The text each table was made with, by name.
fn texts(con: &Connection) -> rusqlite::Result<BTreeMap<String, String>> {
    con.prepare("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL")?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect()
}

fn without_blanks(sql: &str) -> String {
    sql.split_whitespace().collect()
}

/// The words of a statement in capitals with one blank between them: comments and quoted text
/// are left out.
fn bare(sql: &str) -> String {
    let words: String = parts(sql)
        .map(|(kind, text)| match kind {
            Part::Word => text.to_ascii_uppercase(),
            _ => " ".to_string(),
        })
        .collect();
    words.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Whether this quoted text is in a statement outside its comments.
fn quotes(sql: &str, quoted: &str) -> bool {
    parts(sql).any(|(kind, text)| kind == Part::Quoted && text == quoted)
}

#[derive(PartialEq)]
enum Part {
    Word,
    Quoted,
    Comment,
}

/// Splits a statement into comments, quoted texts and single characters of the rest.
fn parts(sql: &str) -> impl Iterator<Item = (Part, &str)> {
    let mut rest = sql;
    std::iter::from_fn(move || {
        let first = rest.chars().next()?;
        let up_to = |end: Option<usize>, more: usize| end.map_or(rest.len(), |i| i + more);
        let (kind, size) = if rest.starts_with("--") {
            (Part::Comment, up_to(rest.find('\n'), 0))
        } else if rest.starts_with("/*") {
            (Part::Comment, up_to(rest.find("*/"), 2))
        } else if matches!(first, '\'' | '"' | '`') {
            (Part::Quoted, up_to(rest[1..].find(first), 2))
        } else {
            (Part::Word, first.len_utf8())
        };
        let (text, left) = rest.split_at(size);
        rest = left;
        Some((kind, text))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The problems of a new ledger in which `table` is made again with `from` written as `to`.
    fn after(table: &str, from: &str, to: &str) -> Vec<String> {
        let con = Connection::open_in_memory().unwrap();
        con.execute_batch(KNOWN).unwrap();
        let sql = texts(&con).unwrap()[table].clone();
        assert!(sql.contains(from), "{from}");
        let again = sql.replacen(from, to, 1);
        con.execute_batch(&format!(
            "PRAGMA foreign_keys = OFF; DROP TABLE {table}; {again}"
        ))
        .unwrap();
        problems(&con).unwrap()
    }

    #[test]
    fn a_new_ledger_has_none() {
        assert_eq!(after("deliveries", "", ""), Vec::<String>::new());
    }

    #[test]
    fn each_other_clause_is_named() {
        let last = "opened_at TEXT NOT NULL\n)";
        let cases = [
            ("deliveries", "AUTOINCREMENT", "", "AUTOINCREMENT"),
            (
                "nodes",
                "node_id              TEXT",
                "node_id TEXT COLLATE NOCASE",
                "COLLATE",
            ),
            (
                "tac_members",
                "added_by       TEXT",
                "added_by TEXT CHECK (added_by = 1)",
                "CHECK",
            ),
            ("deliveries", "'QUARANTINED', ", "", "QUARANTINED"),
            (
                "deliveries",
                "'QUARANTINED', ",
                "/* 'QUARANTINED' */",
                "QUARANTINED",
            ),
            (
                "mailbox_opens",
                "NOT NULL",
                "NOT NULL ON CONFLICT REPLACE",
                "ON CONFLICT",
            ),
            ("mailbox_opens", last, &format!("{last} STRICT"), "STRICT"),
            (
                "mailbox_opens",
                last,
                &format!("{last} WITHOUT ROWID"),
                "WITHOUT ROWID",
            ),
            (
                "tac_legacy_ids",
                "tacs(tac_id)",
                "tacs(tac_id) DEFERRABLE",
                "DEFERRABLE",
            ),
            (
                "messages_fts",
                "subject, body",
                "subject, body, tokenize='ascii'",
                "other options",
            ),
        ];
        for (table, from, to, named) in cases {
            let found = after(table, from, to);
            assert_eq!(found.len(), 1, "{to}: {found:?}");
            assert!(found[0].contains(named), "{found:?}");
        }
    }

    #[test]
    fn words_in_comments_and_quotes_do_not_count() {
        assert_eq!(
            bare("a -- STRICT 'x\n/* STRICT */ 'STRICT''s' \"b\" on\n conflict"),
            "A ON CONFLICT"
        );
    }

    #[test]
    fn an_old_table_and_an_old_column_have_their_own_clauses_only() {
        let left = |changes: &str| {
            let con = Connection::open_in_memory().unwrap();
            con.execute_batch(KNOWN).unwrap();
            con.execute_batch(changes).unwrap();
            problems(&con).unwrap().len()
        };
        let old = Connection::open_in_memory().unwrap();
        old.execute_batch(old_traces::DECLARED).unwrap();
        let table = texts(&old).unwrap()["sig_rejects"].clone();
        let column = "ALTER TABLE messages ADD COLUMN sender_verified INTEGER NOT NULL DEFAULT 0";
        assert_eq!(left(&table), 0);
        assert_eq!(left(column), 0);
        assert_eq!(left(&format!("{column} CHECK (sender_verified = 1)")), 1);
        for (from, to) in [
            ("PRIMARY KEY", "PRIMARY KEY AUTOINCREMENT"),
            ("mid           TEXT", "mid TEXT UNIQUE ON CONFLICT REPLACE"),
            ("subject       TEXT", "subject TEXT CHECK (subject <> '')"),
            ("subject       TEXT\n)", "subject TEXT) STRICT"),
            ("subject       TEXT\n)", "subject TEXT) WITHOUT ROWID"),
        ] {
            assert!(table.contains(from), "{from}");
            assert_eq!(left(&table.replacen(from, to, 1)), 1, "{to}");
        }
    }
}
