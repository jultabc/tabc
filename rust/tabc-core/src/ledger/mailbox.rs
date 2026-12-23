//! Finding a message in the mailbox of a node, and listing what is unread there.

use super::receive::IN_ORDER;
use super::Snapshot;
use crate::error::CoreError;
use crate::states::{self, UNREAD};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};

/// Most ids an ambiguous id lists, and how many characters of each.
const CANDIDATES_MAX: usize = 8;
const CANDIDATE_CHARS: usize = 12;

impl Snapshot<'_> {
    /// Takes a node and the id of a message in its mailbox, or the start of one, in any case;
    /// returns the full id, or the sentence that refuses it.
    pub fn find_delivery(&self, node: &str, id: &str) -> Result<Result<String, String>, CoreError> {
        if id.is_empty() {
            return Ok(Err("node and message_id are required".to_string()));
        }
        let con = self.connection();
        let exact = con
            .query_row(
                "SELECT 1 FROM deliveries WHERE recipient_id = ?1 AND message_id = ?2",
                [node, id],
                |_| Ok(()),
            )
            .optional()?;
        if exact.is_some() {
            return Ok(Ok(id.to_string()));
        }
        let alike: Vec<String> = con
            .prepare(
                "SELECT message_id FROM deliveries \
                  WHERE recipient_id = ?1 AND lower(substr(message_id, 1, ?2)) = ?3 \
                  ORDER BY message_id",
            )?
            .query_map(
                params![node, id.chars().count() as i64, id.to_ascii_lowercase()],
                |r| r.get(0),
            )?
            .collect::<rusqlite::Result<_>>()?;
        Ok(match alike.as_slice() {
            [] => Err(format!(
                "no such delivery: nothing starting with {id} in {node}'s mailbox"
            )),
            [only] => Ok(only.clone()),
            several => Err(ambiguous(id, several)),
        })
    }

    /// The unread mail of a node, at most `limit`, without bodies.
    pub fn titles(&self, node: &str, limit: i64) -> Result<Vec<Value>, CoreError> {
        let titles = self
            .connection()
            .prepare(&format!(
                "SELECT d.id, m.id, d.state, m.subject, m.sender_id, m.priority \
                   FROM deliveries d JOIN messages m ON m.id = d.message_id \
                  WHERE d.recipient_id = ?1 AND d.state IN ({}) ORDER BY {IN_ORDER} LIMIT ?2",
                states::sql_list(UNREAD)
            ))?
            .query_map(params![node, limit], |r| {
                Ok(json!({
                    "did": r.get::<_, i64>(0)?,
                    "message_id": r.get::<_, String>(1)?,
                    "state": r.get::<_, String>(2)?,
                    "subject": r.get::<_, String>(3)?,
                    "from": r.get::<_, String>(4)?,
                    "priority": r.get::<_, String>(5)?,
                }))
            })?
            .collect::<rusqlite::Result<_>>()?;
        Ok(titles)
    }
}

fn ambiguous(id: &str, alike: &[String]) -> String {
    let shown: Vec<String> = alike
        .iter()
        .take(CANDIDATES_MAX)
        .map(|one| one.chars().take(CANDIDATE_CHARS).collect())
        .collect();
    let more = match alike.len() - shown.len() {
        0 => String::new(),
        more => format!(" and {more} more"),
    };
    format!(
        "ambiguous: {} messages start with {id} — use more characters (candidates: {}{more})",
        alike.len(),
        shown.join(", ")
    )
}
