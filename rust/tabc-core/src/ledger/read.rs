//! Opening a ledger read-only and reading its tables in one snapshot.

use super::place::Place;
use super::shape::{self, Shape, TableKind};
use super::{clauses, ledger_error, old_traces};
use crate::consts::LEDGER_BUSY_TIMEOUT;
use crate::error::CoreError;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags, OptionalExtension, Params, Transaction};
use serde_json::{json, Map, Number, Value as Json};
use std::path::Path;

/// One stored value.
#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Integer(i64),
    Real(f64),
    Text(String),
    Blob(Vec<u8>),
}

/// Rows of one table; every row has one value per entry of `columns`, in that order.
#[derive(Debug, Clone, PartialEq)]
pub struct Rows {
    pub columns: Vec<String>,
    pub rows: Vec<Vec<Value>>,
}

impl Rows {
    /// Takes a SELECT and its parameters; returns every row it gives, in the order it gives them.
    pub(super) fn of(con: &Connection, sql: &str, params: impl Params) -> rusqlite::Result<Rows> {
        let mut statement = con.prepare(sql)?;
        let columns: Vec<String> = statement.column_names().map(String::from).collect();
        let rows = statement
            .query_map(params, |row| {
                (0..columns.len())
                    .map(|i| value(i, row.get_ref(i)?))
                    .collect()
            })?
            .collect::<rusqlite::Result<_>>()?;
        Ok(Rows { columns, rows })
    }

    /// Each row as a JSON object with every column. A value JSON cannot hold is an error.
    pub(super) fn objects(self) -> Result<Vec<Json>, CoreError> {
        let Rows { columns, rows } = self;
        rows.into_iter()
            .map(|row| {
                columns
                    .iter()
                    .zip(row)
                    .map(|(column, stored)| Ok((column.clone(), json_of(column, stored)?)))
                    .collect::<Result<Map<String, Json>, CoreError>>()
                    .map(Json::Object)
            })
            .collect()
    }
}

/// Takes a stored value; returns it as JSON. A value JSON cannot hold is an error.
fn json_of(column: &str, stored: Value) -> Result<Json, CoreError> {
    let unfit = |what: &str| CoreError::LedgerUnreadable(format!("column {column} holds {what}"));
    Ok(match stored {
        Value::Null => Json::Null,
        Value::Integer(n) => json!(n),
        Value::Text(t) => json!(t),
        Value::Real(x) => Number::from_f64(x)
            .map(Json::Number)
            .ok_or_else(|| unfit("a number"))?,
        Value::Blob(_) => return Err(unfit("bytes")),
    })
}

/// An open ledger file. It is never written.
#[derive(Debug)]
pub struct Ledger {
    con: Connection,
}

/// The content of a ledger at one moment: later writes by other processes are not seen.
#[derive(Debug)]
pub struct Snapshot<'a> {
    tx: Transaction<'a>,
}

/// Opens an existing ledger file read-only.
pub(super) fn read_only(path: &Path) -> rusqlite::Result<Connection> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let con = Connection::open_with_flags(path, flags)?;
    con.busy_timeout(LEDGER_BUSY_TIMEOUT)?;
    Ok(con)
}

impl Ledger {
    /// Opens the ledger that is served, read-only; an error when it was moved.
    pub fn open(place: &Place) -> Result<Ledger, CoreError> {
        Ok(Ledger {
            con: place.open(read_only)?,
        })
    }

    /// Opens an existing ledger file read-only. A missing file is an error and is not created.
    pub fn open_file(path: &Path) -> Result<Ledger, CoreError> {
        Ok(Ledger {
            con: read_only(path).map_err(ledger_error)?,
        })
    }

    /// Starts a snapshot of the ledger as it is now; it ends when the returned value is dropped.
    pub fn snapshot(&self) -> Result<Snapshot<'_>, CoreError> {
        let tx = self.con.unchecked_transaction().map_err(ledger_error)?;
        // SQLite fixes what a transaction sees at its first read.
        tx.query_row("SELECT count(*) FROM sqlite_schema", [], |_| Ok(()))
            .map_err(ledger_error)?;
        Ok(Snapshot { tx })
    }

    /// Takes a node id; returns its registered public key. The outer `None` is a node that is
    /// not registered, the inner one a node without a key.
    pub fn node_key(&self, node: &str) -> Result<Option<Option<String>>, CoreError> {
        self.con
            .query_row(
                "SELECT node_pubkey FROM nodes WHERE node_id = ?1",
                [node],
                |r| r.get(0),
            )
            .optional()
            .map_err(ledger_error)
    }

    /// Reads from the messages table; an error when it cannot be read.
    pub fn answers(&self) -> Result<(), CoreError> {
        self.con
            .query_row("SELECT 1 FROM messages LIMIT 1", [], |_| Ok(()))
            .optional()
            .map_err(ledger_error)?;
        Ok(())
    }
}

impl Snapshot<'_> {
    /// The journal mode of the file, such as "wal".
    pub fn journal_mode(&self) -> Result<String, CoreError> {
        self.tx
            .query_row("PRAGMA journal_mode", [], |r| r.get(0))
            .map_err(ledger_error)
    }

    /// Tables, columns, indexes and foreign keys of the file.
    pub fn shape(&self) -> Result<Shape, CoreError> {
        shape::read(&self.tx).map_err(ledger_error)
    }

    /// The shape of the file, or `LedgerShape` when it is not the shape this crate knows.
    pub fn checked_shape(&self) -> Result<Shape, CoreError> {
        let seen = self.shape()?;
        let known = shape::known().map_err(ledger_error)?;
        let accepted = old_traces::without(&seen, &known).map_err(ledger_error)?;
        let problems = shape::differences(&accepted, &known);
        if problems.is_empty() {
            Ok(seen)
        } else {
            Err(CoreError::LedgerShape(problems))
        }
    }

    /// Checks what a program that writes this ledger relies on besides its shape: clauses that
    /// are only in the text its tables were made with.
    pub fn check_clauses(&self) -> Result<(), CoreError> {
        let problems = clauses::problems(&self.tx).map_err(ledger_error)?;
        if problems.is_empty() {
            Ok(())
        } else {
            Err(CoreError::LedgerShape(problems))
        }
    }

    /// Every row of one table of `shape`, in the order the file gives them. Refused for a
    /// name that is not in `shape` and for a table that holds the search index.
    pub fn rows(&self, shape: &Shape, table: &str) -> Result<Rows, CoreError> {
        match shape.tables.get(table) {
            Some(t) if t.kind != TableKind::Shadow => self.all(table).map_err(ledger_error),
            _ => Err(CoreError::LedgerUnreadable(format!(
                "no readable table {table:?}"
            ))),
        }
    }

    fn all(&self, table: &str) -> rusqlite::Result<Rows> {
        self.select(&format!("SELECT * FROM {}", shape::quoted(table)), [])
    }

    /// Takes a SELECT and its parameters; returns every row it gives, in the order it gives them.
    pub(super) fn select(&self, sql: &str, params: impl Params) -> rusqlite::Result<Rows> {
        Rows::of(&self.tx, sql, params)
    }

    /// The connection the snapshot reads through.
    pub(super) fn connection(&self) -> &Connection {
        &self.tx
    }
}

/// Takes the value of column `index`; text that is not UTF-8 is an error.
fn value(index: usize, seen: ValueRef<'_>) -> rusqlite::Result<Value> {
    Ok(match seen {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(n) => Value::Integer(n),
        ValueRef::Real(n) => Value::Real(n),
        ValueRef::Blob(b) => Value::Blob(b.to_vec()),
        ValueRef::Text(t) => Value::Text(
            std::str::from_utf8(t)
                .map_err(|e| rusqlite::Error::Utf8Error(index, e))?
                .to_string(),
        ),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_snapshot_does_not_see_what_is_written_after_it_starts() {
        let dir = std::env::temp_dir().join(format!("tabc-core-snapshot-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let path = dir.join("tabus.db");
        let writer = Connection::open(&path).unwrap();
        writer
            .execute_batch("PRAGMA journal_mode=WAL; CREATE TABLE t (a INTEGER);")
            .unwrap();
        let ledger = Ledger::open_file(&path).unwrap();
        let count = |snapshot: &Snapshot| snapshot.all("t").unwrap().rows.len();

        let before = ledger.snapshot().unwrap();
        writer.execute("INSERT INTO t VALUES (1)", []).unwrap();
        assert_eq!(count(&before), 0);
        drop(before);
        assert_eq!(count(&ledger.snapshot().unwrap()), 1);

        drop((ledger, writer));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
