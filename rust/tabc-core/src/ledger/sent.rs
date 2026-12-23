//! The messages a node sent, each with the state of its deliveries.

use super::ledger_error;
use super::read::Snapshot;
use crate::error::CoreError;
use rusqlite::params;
use serde_json::{json, Value};

/// Most messages one answer holds.
pub const SENT_MOST: i64 = 200;

impl Snapshot<'_> {
    /// Takes a sender, how many messages to give (kept between 1 and `SENT_MOST`) and optionally
    /// one message id; returns that sender's messages, newest first, as JSON objects with their
    /// deliveries.
    pub fn sent(
        &self,
        sender: &str,
        limit: i64,
        message_id: Option<&str>,
    ) -> Result<Vec<Value>, CoreError> {
        self.sent_rows(sender, limit.clamp(1, SENT_MOST), message_id)
            .map_err(ledger_error)
    }

    fn sent_rows(
        &self,
        sender: &str,
        limit: i64,
        message_id: Option<&str>,
    ) -> rusqlite::Result<Vec<Value>> {
        let con = self.connection();
        let which = match message_id {
            Some(_) => "id = ?2",
            None => "?2 IS NULL",
        };
        let mut messages = con.prepare(&format!(
            "SELECT id, subject, body, accepted_at, tac_id FROM messages \
              WHERE sender_id = ?1 AND {which} \
              ORDER BY accepted_at DESC, rowid DESC LIMIT ?3"
        ))?;
        let mut deliveries = con.prepare(
            "SELECT recipient_id, state FROM deliveries WHERE message_id = ?1 ORDER BY id",
        )?;
        let found = messages
            .query_map(params![sender, message_id, limit], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    json!({
                        "id": r.get::<_, String>(0)?,
                        "subject": r.get::<_, String>(1)?,
                        "body": r.get::<_, String>(2)?,
                        "accepted_at": r.get::<_, String>(3)?,
                        "tac_id": r.get::<_, Option<String>>(4)?,
                    }),
                ))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let mut sent = Vec::new();
        for (id, mut message) in found {
            let rows = deliveries
                .query_map([&id], |r| {
                    Ok(json!({
                        "recipient_id": r.get::<_, String>(0)?,
                        "state": r.get::<_, String>(1)?,
                    }))
                })?
                .collect::<rusqlite::Result<Vec<Value>>>()?;
            message["deliveries"] = Value::Array(rows);
            sent.push(message);
        }
        Ok(sent)
    }
}
