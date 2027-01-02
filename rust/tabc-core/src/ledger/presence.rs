//! What a node says of itself: that it is there, that it wants quiet, that it opened its mailbox.

use super::nodes::REMOVED;
use super::{Snapshot, Writer};
use crate::clock;
use crate::error::CoreError;
use crate::expiry;
use rusqlite::{Connection, OptionalExtension};

impl Writer {
    /// Notes that a node is there now. False when it has no row or is removed.
    pub fn beat(&mut self, node: &str) -> Result<bool, CoreError> {
        let tx = self.begin()?;
        let changed = tx.execute(
            &format!(
                "UPDATE nodes SET last_heartbeat_at = ?1 \
                  WHERE node_id = ?2 AND node_id NOT IN {REMOVED}"
            ),
            [&clock::now_iso(), node],
        )?;
        tx.commit()?;
        Ok(changed > 0)
    }

    /// Keeps the doorbell of a node quiet until this time, or not at all.
    pub fn set_quiet(&mut self, node: &str, until: Option<&str>) -> Result<(), CoreError> {
        let tx = self.begin()?;
        tx.execute(
            "UPDATE nodes SET snooze_until = ?1 WHERE node_id = ?2",
            [until, Some(node)],
        )?;
        Ok(tx.commit()?)
    }

    /// Notes that a node opened its mailbox now.
    pub fn mailbox_opened(&mut self, node: &str) -> Result<(), CoreError> {
        let tx = self.begin()?;
        note_opened(&tx, node)?;
        Ok(tx.commit()?)
    }
}

/// Writes that a node opened its mailbox now, in the local time of this machine.
pub(super) fn note_opened(con: &Connection, node: &str) -> rusqlite::Result<()> {
    con.execute(
        "INSERT INTO mailbox_opens (node, opened_at) \
         VALUES (?1, strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')) \
         ON CONFLICT (node) DO UPDATE SET opened_at = excluded.opened_at",
        [node],
    )?;
    Ok(())
}

impl Snapshot<'_> {
    /// Until when the doorbell of a node is quiet, and how many whole seconds are left; `None`
    /// when it is not quiet.
    pub fn quiet(&self, node: &str) -> Result<Option<(String, i64)>, CoreError> {
        Ok(quiet(self.connection(), node)?)
    }
}

pub(super) fn quiet(con: &Connection, node: &str) -> rusqlite::Result<Option<(String, i64)>> {
    let until: Option<Option<String>> = con
        .query_row(
            "SELECT snooze_until FROM nodes WHERE node_id = ?1",
            [node],
            |r| r.get(0),
        )
        .optional()?;
    Ok(until.flatten().and_then(|until| {
        let left = clock::seconds_until(expiry::moment(&until)?);
        (left > 0.0).then_some((until, left as i64))
    }))
}
