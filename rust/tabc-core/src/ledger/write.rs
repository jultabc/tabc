//! Writing to a ledger that exists: one connection, and the changes a request may make.

use super::place::Place;
use crate::consts::LEDGER_BUSY_TIMEOUT;
use crate::error::CoreError;
use rusqlite::{params, Connection, OpenFlags, Transaction, TransactionBehavior};
use std::time::Duration;

/// Whether a node's terminal tab or session is working.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Activity {
    Busy,
    Idle,
}

impl Activity {
    fn word(self) -> &'static str {
        match self {
            Activity::Busy => "busy",
            Activity::Idle => "idle",
        }
    }
}

/// What was seen of one node: its activity, the time (`YYYY-MM-DDTHH:MM:SS+00:00`), and for a
/// session file the process it names, which is kept only where the node has none yet.
#[derive(Debug, Clone, PartialEq)]
pub struct Seen {
    pub node: String,
    pub activity: Activity,
    pub at: String,
    pub instance: Option<String>,
}

/// An open connection that may write. It never creates the file.
#[derive(Debug)]
pub struct Writer {
    con: Connection,
    place: Place,
}

impl Writer {
    /// Opens the ledger that is served for writing; an error when it was moved. Foreign keys on,
    /// `synchronous=NORMAL`, waiting up to `LEDGER_BUSY_TIMEOUT` for another writer.
    pub fn open(place: &Place) -> Result<Writer, CoreError> {
        Writer::open_waiting(place, LEDGER_BUSY_TIMEOUT)
    }

    /// The same, waiting up to `wait` for another writer.
    pub fn open_waiting(place: &Place, wait: Duration) -> Result<Writer, CoreError> {
        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let con = place.open(|path| Connection::open_with_flags(path, flags))?;
        con.busy_timeout(wait)?;
        con.pragma_update(None, "foreign_keys", true)?;
        con.pragma_update(None, "synchronous", "NORMAL")?;
        Ok(Writer {
            con,
            place: place.clone(),
        })
    }

    /// Starts a transaction that holds the write lock. Every change goes through here: it stops
    /// when the ledger or its lock file was moved.
    pub(super) fn begin(&mut self) -> Result<Transaction<'_>, CoreError> {
        let tx = self
            .con
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        self.place.check()?;
        Ok(tx)
    }

    /// Takes what was seen of nodes, in the order to apply it; sets each node's activity,
    /// activity time and heartbeat in one transaction that holds the write lock from its start.
    /// A node with no row is left alone.
    pub fn record_activity(&mut self, seen: &[Seen]) -> Result<(), CoreError> {
        let tx = self.begin()?;
        for one in seen {
            tx.execute(
                "UPDATE nodes SET activity_status = ?1, activity_updated_at = ?2, \
                 last_heartbeat_at = ?2, instance_id = COALESCE(instance_id, ?3) \
                 WHERE node_id = ?4",
                params![
                    one.activity.word(),
                    one.at,
                    one.instance.as_deref(),
                    one.node
                ],
            )?;
        }
        Ok(tx.commit()?)
    }
}

#[cfg(test)]
mod tests {
    use super::super::{create, Ledger};
    use super::*;

    fn seen(node: &str, activity: Activity, instance: Option<&str>) -> Seen {
        Seen {
            node: node.to_string(),
            activity,
            at: "2026-03-01T00:00:00+00:00".to_string(),
            instance: instance.map(String::from),
        }
    }

    #[test]
    fn a_missing_file_is_not_made_and_a_node_without_a_row_is_left_alone() {
        let dir = std::env::temp_dir().join(format!("tabc-core-write-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let path = dir.join("tabus.db");

        assert!(create(&path).unwrap());
        let setup = Connection::open(&path).unwrap();
        setup
            .execute_batch(
                "INSERT INTO nodes(node_id, last_heartbeat_at, registered_at, instance_id)
                     VALUES ('a', 't', 't', 'kept'), ('b', 't', 't', NULL);",
            )
            .unwrap();
        let place = crate::ledger::place::tests::of(&path);
        let mut writer = Writer::open(&place).unwrap();
        writer
            .record_activity(&[
                seen("a", Activity::Busy, Some("new")),
                seen("b", Activity::Idle, Some("new")),
                seen("b", Activity::Busy, None),
                seen("nobody", Activity::Busy, None),
            ])
            .unwrap();
        let read = |id: &str| -> (String, String, String) {
            setup
                .query_row(
                    "SELECT activity_status, last_heartbeat_at, instance_id FROM nodes WHERE node_id = ?1",
                    [id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .unwrap()
        };
        let at = "2026-03-01T00:00:00+00:00".to_string();
        assert_eq!(
            read("a"),
            ("busy".to_string(), at.clone(), "kept".to_string())
        );
        assert_eq!(read("b"), ("busy".to_string(), at, "new".to_string()));
        let rows: i64 = setup
            .query_row("SELECT count(*) FROM nodes", [], |r| r.get(0))
            .unwrap();
        assert_eq!(rows, 2);
        let ledger = Ledger::open_file(&path).unwrap();
        let registered = ledger
            .snapshot()
            .unwrap()
            .registered(&["nobody".to_string(), "b".to_string()])
            .unwrap();
        assert_eq!(registered, ["b"]);

        drop((setup, writer, ledger));
        std::fs::rename(&path, dir.join("moved.db")).unwrap();
        assert!(matches!(
            Writer::open(&place),
            Err(CoreError::LedgerMoved(_))
        ));
        assert!(!path.exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
