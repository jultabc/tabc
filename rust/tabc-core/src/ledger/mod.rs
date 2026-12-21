//! Read-only access to a ledger file (`tabus.db`).

mod read;
pub mod shape;

pub use read::{Ledger, Rows, Snapshot, Value};

use crate::error::CoreError;
use rusqlite::ErrorCode;

/// Version of the SQLite library in this program.
pub fn sqlite_version() -> &'static str {
    rusqlite::version()
}

/// Takes a SQLite error; returns `LedgerBusy` when another process held the ledger, else
/// `LedgerUnreadable`.
fn ledger_error(e: rusqlite::Error) -> CoreError {
    match e.sqlite_error_code() {
        Some(ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked) => {
            CoreError::LedgerBusy(e.to_string())
        }
        _ => CoreError::LedgerUnreadable(e.to_string()),
    }
}
