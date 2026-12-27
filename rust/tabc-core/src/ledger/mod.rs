//! Access to a ledger file (`tabus.db`): reading and writing it, making a
//! new one, and judging its shape.

mod admin;
mod blockers;
mod clauses;
mod codex_mail;
mod create;
mod envelope;
mod inbox;
mod mailbox;
mod node_route;
mod nodes;
mod old_traces;
mod place;
mod presence;
mod read;
mod receive;
mod register;
mod reply_target;
mod send;
mod sent;
pub mod shape;
mod tac_read;
mod tac_write;
mod tacs;
mod thread;
mod waiting;
mod write;

pub use admin::Purged;
pub use codex_mail::{codex_nodes, states_of, CodexNode};
pub use create::{create, find_again};
pub use inbox::UnreadSender;
pub use node_route::Route;
pub use place::Place;
pub use read::{Ledger, Rows, Snapshot, Value};
pub use receive::{Claimed, Opened};
pub use register::{NotRegistered, Registered, Registration};
pub use send::Sent;
pub use sent::SENT_MOST;
pub use tac_read::{Named, TacSearch};
pub use tac_write::NewTac;
pub use tacs::is_uuid;
pub use tacs::NOT_MEMBER;
pub use thread::{thread_page, Page, ThreadRow, PAGE_MAX};
pub use waiting::{bell, waiting, Bell, Waiting};
pub use write::{Activity, Seen, Writer};

use crate::error::CoreError;
use rusqlite::ErrorCode;

/// Version of the SQLite library in this program.
pub fn sqlite_version() -> &'static str {
    rusqlite::version()
}

fn ledger_error(e: rusqlite::Error) -> CoreError {
    e.into()
}

impl From<rusqlite::Error> for CoreError {
    /// `LedgerBusy` when another process held the ledger, else `LedgerUnreadable`.
    fn from(e: rusqlite::Error) -> CoreError {
        match e.sqlite_error_code() {
            Some(
                ErrorCode::DatabaseBusy
                | ErrorCode::DatabaseLocked
                | ErrorCode::FileLockingProtocolFailed,
            ) => CoreError::LedgerBusy(e.to_string()),
            _ => CoreError::LedgerUnreadable(e.to_string()),
        }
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
