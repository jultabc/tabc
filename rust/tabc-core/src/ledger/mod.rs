//! Access to a ledger file (`tabus.db`): reading it, making a new one, and judging its shape.

mod clauses;
mod create;
mod old_traces;
mod read;
pub mod shape;

pub use create::create;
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
        Some(
            ErrorCode::DatabaseBusy
            | ErrorCode::DatabaseLocked
            | ErrorCode::FileLockingProtocolFailed,
        ) => CoreError::LedgerBusy(e.to_string()),
        _ => CoreError::LedgerUnreadable(e.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::ffi;

    #[test]
    fn a_ledger_in_use_is_told_from_an_unreadable_one() {
        let seen = |code| ledger_error(rusqlite::Error::SqliteFailure(ffi::Error::new(code), None));
        for code in [ffi::SQLITE_BUSY, ffi::SQLITE_LOCKED, ffi::SQLITE_PROTOCOL] {
            assert!(matches!(seen(code), CoreError::LedgerBusy(_)), "{code}");
        }
        for code in [
            ffi::SQLITE_CANTOPEN,
            ffi::SQLITE_NOTADB,
            ffi::SQLITE_CORRUPT,
        ] {
            assert!(
                matches!(seen(code), CoreError::LedgerUnreadable(_)),
                "{code}"
            );
        }
    }
}
