//! The unread mail of one node: the counts of its status and the groups of its doorbell line.

use super::ledger_error;
use super::read::Snapshot;
use crate::error::CoreError;
use crate::states::{self, INJECTED, UNOPENED, UNREAD};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

/// The unread mail from one sender, in one tac or in none.
#[derive(Debug, PartialEq)]
pub struct UnreadSender {
    pub sender: String,
    pub tac_id: Option<String>,
    pub tac_name: Option<String>,
    pub count: i64,
}

impl Snapshot<'_> {
    /// Takes a node id; returns what is unread in its mailbox and what blocks its sends, as
    /// the `/status` answer without `ring` and `checked_at`. Nothing is written.
    pub fn inbox_status(&self, node: &str) -> Result<Value, CoreError> {
        status(self.connection(), node).map_err(ledger_error)
    }

    /// Takes a node id; returns its unread mail grouped by sender and tac, latest first.
    pub fn unread_senders(&self, node: &str) -> Result<Vec<UnreadSender>, CoreError> {
        let sql = format!(
            "SELECT m.sender_id, m.tac_id, COALESCE(MAX(t.name), m.tac_id), COUNT(*) \
               {} GROUP BY m.sender_id, m.tac_id \
              ORDER BY MAX(d.created_at) DESC, MAX(d.id) DESC, COUNT(*) DESC",
            deliveries_and_tacs_in(UNREAD)
        );
        let read = || -> rusqlite::Result<Vec<UnreadSender>> {
            let mut statement = self.connection().prepare(&sql)?;
            let rows = statement.query_map([node], |r| {
                Ok(UnreadSender {
                    sender: r.get(0)?,
                    tac_id: r.get(1)?,
                    tac_name: r.get(2)?,
                    count: r.get(3)?,
                })
            })?;
            rows.collect()
        };
        read().map_err(ledger_error)
    }
}

/// Takes states; returns the FROM and WHERE of the deliveries to `?1` in them, each with its
/// message `m`.
pub(super) fn deliveries_in(states: &[&str]) -> String {
    joined("", states)
}

/// As `deliveries_in`, each also with the tac `t` of its message.
fn deliveries_and_tacs_in(states: &[&str]) -> String {
    joined("LEFT JOIN tacs t ON t.tac_id = m.tac_id", states)
}

fn joined(more: &str, states: &[&str]) -> String {
    format!(
        "FROM deliveries d JOIN messages m ON m.id = d.message_id {more} \
         WHERE d.recipient_id = ?1 AND d.state IN ({})",
        states::sql_list(states)
    )
}

/// The condition of a message sent to nodes by name.
pub(super) const DIRECT: &str = "m.tac_id IS NULL AND m.broadcast = 0";

/// The scope of a message, as a word.
const KIND: &str = "CASE WHEN m.tac_id IS NOT NULL THEN 'tac' \
     WHEN m.broadcast = 1 THEN 'broadcast' ELSE 'dm' END";
const KINDS: &[&str] = &["dm", "tac", "broadcast"];

fn status(con: &Connection, node: &str) -> rusqlite::Result<Value> {
    let by_state = unread_by(con, node, "d.state", UNREAD)?;
    let by_kind = unread_by(con, node, KIND, KINDS)?;
    let total: i64 = by_state.values().filter_map(Value::as_i64).sum();
    let program = con
        .query_row(
            "SELECT 1 FROM nodes WHERE node_id = ?1 AND is_program = 1",
            [node],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    let dm = if program {
        Vec::new()
    } else {
        blocking_senders(con, node)?
    };
    Ok(json!({
        "node": node,
        "program": program,
        "unread": total,
        "by_state": by_state,
        "by_kind": by_kind,
        "oldest": {
            "unopened": oldest(con, node, UNOPENED)?,
            "opened_not_read": oldest(con, node, &[INJECTED])?,
        },
        "blocking": {"dm": dm, "tac": blocking_tacs(con, node)?},
    }))
}

/// Takes a node, an SQL expression and the words it can give; returns how many unread deliveries
/// each word has.
fn unread_by(
    con: &Connection,
    node: &str,
    by: &str,
    words: &[&str],
) -> rusqlite::Result<Map<String, Value>> {
    let mut counts: Map<String, Value> = words.iter().map(|w| (w.to_string(), json!(0))).collect();
    let mut statement = con.prepare(&format!(
        "SELECT {by}, COUNT(*) {} GROUP BY 1",
        deliveries_in(UNREAD)
    ))?;
    for row in statement.query_map([node], |r| Ok((r.get(0)?, r.get::<_, i64>(1)?)))? {
        let (word, count): (String, i64) = row?;
        counts.insert(word, json!(count));
    }
    Ok(counts)
}

/// The nodes whose unopened direct mail stops `node` from sending to them.
fn blocking_senders(con: &Connection, node: &str) -> rusqlite::Result<Vec<Value>> {
    let mut statement = con.prepare(&format!(
        "SELECT m.sender_id, COUNT(*) {} AND {DIRECT} \
          GROUP BY m.sender_id ORDER BY m.sender_id",
        deliveries_in(UNOPENED)
    ))?;
    let rows = statement.query_map([node], |r| {
        Ok(json!({"node": r.get::<_, String>(0)?, "unread": r.get::<_, i64>(1)?}))
    })?;
    rows.collect()
}

/// The tacs whose unopened mail stops `node` from sending to them.
fn blocking_tacs(con: &Connection, node: &str) -> rusqlite::Result<Vec<Value>> {
    let mut statement = con.prepare(&format!(
        "SELECT m.tac_id, t.name, t.closed_at, COUNT(*) {} AND m.tac_id IS NOT NULL \
          GROUP BY m.tac_id ORDER BY m.tac_id",
        deliveries_and_tacs_in(UNOPENED)
    ))?;
    let rows = statement.query_map([node], |r| {
        let closed_at: Option<String> = r.get(2)?;
        Ok(json!({
            "tac": r.get::<_, String>(0)?,
            "name": r.get::<_, Option<String>>(1)?,
            "unread": r.get::<_, i64>(3)?,
            "closed": closed_at.is_some_and(|at| !at.is_empty()),
        }))
    })?;
    rows.collect()
}

/// Takes a node and states; returns its oldest delivery in them, or null.
fn oldest(con: &Connection, node: &str, states: &[&str]) -> rusqlite::Result<Value> {
    let sql = format!(
        "SELECT m.id, m.sender_id, m.subject, m.accepted_at, m.tac_id, d.state, t.name \
           {} ORDER BY m.accepted_at, m.rowid LIMIT 1",
        deliveries_and_tacs_in(states)
    );
    let found = con
        .query_row(&sql, [node], |r| {
            Ok(json!({
                "id": r.get::<_, String>(0)?,
                "from": r.get::<_, String>(1)?,
                "subject": r.get::<_, String>(2)?,
                "accepted_at": r.get::<_, String>(3)?,
                "state": r.get::<_, String>(5)?,
                "tac": r.get::<_, Option<String>>(4)?,
                "tac_name": r.get::<_, Option<String>>(6)?,
            }))
        })
        .optional()?;
    Ok(found.unwrap_or(Value::Null))
}
