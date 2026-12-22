//! Making a new ledger.

use super::ledger_error;
use super::shape::KNOWN;
use crate::consts::LEDGER_BUSY_TIMEOUT;
use crate::error::CoreError;
use rusqlite::config::DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE as KEEP_WAL_ON_CLOSE;
use rusqlite::{Connection, TransactionBehavior};
use std::path::Path;

/// Makes a ledger in a file that is missing, empty, or a database with nothing in it. In any
/// other database only what a writer that was cut short left undone is taken back. Returns
/// whether one was made. Every table is written in one transaction: a call that is cut short
/// leaves a file the next call fills.
pub fn create(path: &Path) -> Result<bool, CoreError> {
    fill_blank(path).map_err(ledger_error)
}

fn fill_blank(path: &Path) -> rusqlite::Result<bool> {
    let mut con = Connection::open(path)?;
    con.busy_timeout(LEDGER_BUSY_TIMEOUT)?;
    con.set_db_config(KEEP_WAL_ON_CLOSE, true)?;
    if !con.query_row("SELECT count(*) = 0 FROM sqlite_schema", [], |r| r.get(0))? {
        return Ok(false);
    }
    con.pragma_update(None, "journal_mode", "WAL")?;
    let tx = con.transaction_with_behavior(TransactionBehavior::Immediate)?;
    tx.execute_batch(KNOWN)?;
    tx.commit()?;
    Ok(true)
}
