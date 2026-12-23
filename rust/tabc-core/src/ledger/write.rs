//! Writing to a ledger that exists: one connection, and the changes a request may make.

use super::ledger_error;
use crate::consts::LEDGER_BUSY_TIMEOUT;
use crate::error::CoreError;
use rusqlite::{params, Connection, OpenFlags, TransactionBehavior};
use std::path::Path;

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
}

impl Writer {
    /// Opens an existing ledger for writing: foreign keys on, `synchronous=NORMAL`, waiting up to
    /// `LEDGER_BUSY_TIMEOUT` for another writer.
    pub fn open(path: &Path) -> Result<Writer, CoreError> {
        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let open = || -> rusqlite::Result<Connection> {
            let con = Connection::open_with_flags(path, flags)?;
            con.busy_timeout(LEDGER_BUSY_TIMEOUT)?;
            con.pragma_update(None, "foreign_keys", true)?;
            con.pragma_update(None, "synchronous", "NORMAL")?;
            Ok(con)
        };
        Ok(Writer {
            con: open().map_err(ledger_error)?,
        })
    }

    /// The connection it writes through.
    pub(super) fn connection(&mut self) -> &mut Connection {
        &mut self.con
    }

    /// Takes what was seen of nodes, in the order to apply it; sets each node's activity,
    /// activity time and heartbeat in one transaction that holds the write lock from its start.
    /// A node with no row is left alone.
    pub fn record_activity(&mut self, seen: &[Seen]) -> Result<(), CoreError> {
        let mut write = || -> rusqlite::Result<()> {
            let tx = self
                .con
                .transaction_with_behavior(TransactionBehavior::Immediate)?;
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
            tx.commit()
        };
        write().map_err(ledger_error)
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
        assert!(Writer::open(&path).is_err());
        assert!(!path.exists());

        assert!(create(&path).unwrap());
        let setup = Connection::open(&path).unwrap();
        setup
            .execute_batch(
                "INSERT INTO nodes(node_id, last_heartbeat_at, registered_at, instance_id)
                     VALUES ('a', 't', 't', 'kept'), ('b', 't', 't', NULL);",
            )
            .unwrap();
        let mut writer = Writer::open(&path).unwrap();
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
        let ledger = Ledger::open(&path).unwrap();
        let registered = ledger
            .snapshot()
            .unwrap()
            .registered(&["nobody".to_string(), "b".to_string()])
            .unwrap();
        assert_eq!(registered, ["b"]);

        drop((setup, writer, ledger));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
