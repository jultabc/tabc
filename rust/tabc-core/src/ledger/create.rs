//! Making a new ledger.

use super::ledger_error;
use super::shape::KNOWN;
use crate::consts::LEDGER_BUSY_TIMEOUT;
use crate::error::CoreError;
use rusqlite::config::DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE as KEEP_WAL_ON_CLOSE;
use rusqlite::{Connection, OpenFlags, TransactionBehavior};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

/// Makes a ledger in a file that is missing, empty, or a database with nothing in it. In any
/// other database only what a writer that was cut short left undone is taken back. Returns
/// whether one was made. Every table is written in one transaction, and the file is found empty
/// again inside it: a call that is cut short leaves a file the next call fills, and a file that
/// got tables in the meantime is left as it is. A missing or empty file beside a `-wal` that holds
/// something is an error: SQLite writes the start of a new file before its `-wal`, so that one is
/// of a ledger that was here.
pub fn create(path: &Path) -> Result<bool, CoreError> {
    // Looked at before the ledger, which has a start once another process has made its `-wal`.
    let left = left_beside(path, &[WAL]);
    match left {
        Some(beside) if is_blank(path) => Err(left_alone(path, &beside)),
        _ => fill_blank(path).map_err(ledger_error),
    }
}

/// The ends of what SQLite keeps beside a ledger: changes not yet written into it, and pages as they
/// were before a change.
const WAL: &str = "-wal";
const JOURNAL: &str = "-journal";

/// Finds the ledger that was served at this path before; makes none. `same`: whether the file is
/// the one that was served. A missing or empty file, a database with nothing in it, and another
/// file beside which something is left are errors; of these only the third is opened.
pub fn find_again(path: &Path, same: bool) -> Result<(), CoreError> {
    let gone = || CoreError::LedgerGone(path.display().to_string());
    match left_beside(path, &[WAL, JOURNAL]) {
        Some(beside) if is_blank(path) => return Err(left_alone(path, &beside)),
        None if is_blank(path) => return Err(gone()),
        Some(beside) if !same => {
            return Err(CoreError::LedgerMixed {
                ledger: path.display().to_string(),
                beside: beside.display().to_string(),
            });
        }
        _ => {}
    }
    let con = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    con.busy_timeout(LEDGER_BUSY_TIMEOUT)?;
    con.set_db_config(KEEP_WAL_ON_CLOSE, true)?;
    match has_no_tables(&con)? {
        true => Err(gone()),
        false => Ok(()),
    }
}

/// Whether a file is missing or empty.
fn is_blank(path: &Path) -> bool {
    match fs::metadata(path) {
        Ok(file) => file.len() == 0,
        Err(e) => e.kind() == io::ErrorKind::NotFound,
    }
}

fn left_alone(ledger: &Path, beside: &Path) -> CoreError {
    CoreError::LedgerLeft {
        ledger: ledger.display().to_string(),
        beside: beside.display().to_string(),
    }
}

/// The first of the files beside a ledger, by the ends of their names, that holds something or
/// cannot be looked at.
fn left_beside(ledger: &Path, ends: &[&str]) -> Option<PathBuf> {
    let named = |end: &str| {
        let mut name = ledger.as_os_str().to_owned();
        name.push(end);
        PathBuf::from(name)
    };
    ends.iter()
        .map(|end| named(end))
        .find(|path| match fs::metadata(path) {
            Ok(file) => file.len() > 0,
            Err(e) => e.kind() != io::ErrorKind::NotFound,
        })
}

/// Whether the database of this connection holds no table.
fn has_no_tables(con: &Connection) -> rusqlite::Result<bool> {
    con.query_row("SELECT count(*) = 0 FROM sqlite_schema", [], |r| r.get(0))
}

fn fill_blank(path: &Path) -> rusqlite::Result<bool> {
    let mut con = Connection::open(path)?;
    con.busy_timeout(LEDGER_BUSY_TIMEOUT)?;
    con.set_db_config(KEEP_WAL_ON_CLOSE, true)?;
    if !has_no_tables(&con)? {
        return Ok(false);
    }
    con.pragma_update(None, "journal_mode", "WAL")?;
    let tx = con.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if !has_no_tables(&tx)? {
        return Ok(false);
    }
    tx.execute_batch(KNOWN)?;
    tx.commit()?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Barrier;
    use std::thread;

    #[test]
    fn of_many_at_once_one_makes_the_ledger_and_the_others_are_only_told_to_wait() {
        const AT_ONCE: usize = 8;
        let dir = std::env::temp_dir().join(format!("tabc-core-create-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        for round in 0..20 {
            let path = dir.join(format!("{round}.db"));
            let start = Barrier::new(AT_ONCE);
            let made: Vec<_> = thread::scope(|s| {
                let calls: Vec<_> = (0..AT_ONCE)
                    .map(|_| {
                        s.spawn(|| {
                            start.wait();
                            loop {
                                match create(&path) {
                                    Err(CoreError::LedgerBusy(_)) => {}
                                    done => return done,
                                }
                            }
                        })
                    })
                    .collect();
                calls.into_iter().map(|c| c.join().unwrap()).collect()
            });
            let made: Vec<bool> = made.into_iter().map(Result::unwrap).collect();
            assert_eq!(made.iter().filter(|m| **m).count(), 1, "round {round}");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
