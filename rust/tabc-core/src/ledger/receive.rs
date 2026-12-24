//! Handing out the mail of a node, and marking what becomes of it.

use super::envelope::Envelope;
use super::presence::note_opened;
use super::reply_target::VISIBLE;
use super::{Snapshot, Writer};
use crate::clock;
use crate::error::CoreError;
use crate::states::{self, ACCEPTED, CLAIMED, DEAD, QUARANTINED, SETTLED, TRANSITIONS, UNREAD};
use rusqlite::{params, Connection, OptionalExtension, Row, TransactionBehavior};
use serde_json::{json, Value};

/// How long a message that was handed out stays with the one who took it.
const LEASE_SEC: i64 = 120;

/// A delivery that was handed out this often is not handed out again.
const ATTEMPTS_MAX: i64 = 5;

/// The order in which mail is given: by priority, then by the time it came, then by delivery.
pub(super) const IN_ORDER: &str =
    "CASE m.priority WHEN 'now' THEN 0 WHEN 'next' THEN 1 ELSE 2 END, \
    m.accepted_at, d.id";

/// The deliveries to `?1` whose lease ended before `?2`.
fn lease_over() -> String {
    format!("recipient_id = ?1 AND state = '{CLAIMED}' AND lease_until < ?2")
}

/// The deliveries to `?1` that were handed out too often.
fn too_often() -> String {
    format!("recipient_id = ?1 AND state = '{ACCEPTED}' AND attempts >= {ATTEMPTS_MAX}")
}

/// The deliveries to `?1` that wait to be handed out.
fn ready() -> String {
    format!("recipient_id = ?1 AND state = '{ACCEPTED}'")
}

/// What one look at a mailbox gave. `quarantined`: the ids that were set aside, each with why.
#[derive(Debug, Default)]
pub struct Claimed {
    pub messages: Vec<Value>,
    pub quarantined: Vec<(String, String)>,
}

impl Claimed {
    pub fn is_empty(&self) -> bool {
        self.messages.is_empty() && self.quarantined.is_empty()
    }
}

/// What opening a message gave.
#[derive(Debug, PartialEq)]
pub enum Opened {
    /// The message and the message it answers, or null.
    Shown {
        state: String,
        from: String,
        body: String,
        reply_to: Value,
    },
    /// The message may not be handed out, for this reason.
    Faulty {
        state: String,
        why: String,
    },
    /// A delivery in this state has nothing to show.
    Closed(String),
    Missing,
}

/// Whether a node is removed.
pub(super) fn is_removed(con: &Connection, node: &str) -> rusqlite::Result<bool> {
    let found = con
        .query_row(
            "SELECT 1 FROM removed_nodes WHERE node_id = ?1",
            [node],
            |_| Ok(()),
        )
        .optional()?;
    Ok(found.is_some())
}

fn envelope(r: &Row<'_>) -> rusqlite::Result<Envelope> {
    Ok(Envelope {
        schema_version: r.get("schema_version")?,
        expires_at: r.get("expires_at")?,
        body: r.get("body")?,
        body_hash: r.get("body_hash")?,
    })
}

/// Sets a delivery aside with the reason.
fn quarantine(con: &Connection, delivery: i64, why: &str, now: &str) -> rusqlite::Result<()> {
    con.execute(
        &format!(
            "UPDATE deliveries SET state = '{QUARANTINED}', last_error = ?1, updated_at = ?2 \
              WHERE id = ?3"
        ),
        params![why, now, delivery],
    )?;
    Ok(())
}

/// Lends a delivery to `taker` until the lease ends, and counts it.
fn lend(con: &Connection, delivery: i64, taker: &str, now: &str) -> rusqlite::Result<()> {
    let lease = clock::iso_utc(clock::now() + LEASE_SEC);
    con.execute(
        &format!(
            "UPDATE deliveries SET state = '{CLAIMED}', lease_until = ?1, claimed_by = ?2, \
             attempts = attempts + 1, updated_at = ?3 WHERE id = ?4"
        ),
        params![lease, taker, now, delivery],
    )?;
    Ok(())
}

impl Snapshot<'_> {
    /// Whether a look at the mailbox of a node would change a delivery: a lease is over, one was
    /// handed out too often, or, when any are asked for, one waits.
    pub fn has_mail(&self, node: &str, limit: i64) -> Result<bool, CoreError> {
        let con = self.connection();
        if is_removed(con, node)? {
            return Ok(false);
        }
        let sql = format!(
            "SELECT EXISTS (SELECT 1 FROM deliveries WHERE ({}) OR ({}) OR ({} AND ?3 > 0))",
            lease_over(),
            too_often(),
            ready()
        );
        Ok(con.query_row(&sql, params![node, clock::now_iso(), limit], |r| r.get(0))?)
    }
}

impl Writer {
    /// Takes a node and how many messages it wants; takes back what others held too long, ends
    /// what was handed out too often, and lends the node its next messages, in one transaction.
    /// When that gives anything, the mailbox counts as opened.
    pub fn claim(&mut self, node: &str, limit: i64) -> Result<Claimed, CoreError> {
        let tx = self
            .connection()
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut claimed = Claimed::default();
        if is_removed(&tx, node)? {
            return Ok(claimed);
        }
        let now = clock::now_iso();
        tx.execute(
            &format!(
                "UPDATE deliveries SET state = '{ACCEPTED}', lease_until = NULL, \
                 claimed_by = NULL, updated_at = ?2 WHERE {}",
                lease_over()
            ),
            [node, &now],
        )?;
        tx.execute(
            &format!(
                "UPDATE deliveries SET state = '{DEAD}', updated_at = ?2 WHERE {}",
                too_often()
            ),
            [node, &now],
        )?;
        for (delivery, envelope, mut message) in waiting(&tx, node, limit)? {
            let id = message["id"].as_str().unwrap_or_default().to_string();
            if let Some(why) = envelope.fault() {
                quarantine(&tx, delivery, &why, &now)?;
                claimed.quarantined.push((id, why));
                continue;
            }
            lend(&tx, delivery, &format!("bus:{node}"), &now)?;
            message["body"] = json!(envelope.body);
            claimed.messages.push(message);
        }
        if !claimed.is_empty() {
            note_opened(&tx, node)?;
        }
        tx.commit()?;
        Ok(claimed)
    }

    /// Takes a node, the full id of a message and who opens it; lends a waiting delivery and
    /// shows the message, or says why it cannot be shown.
    pub fn open_message(&mut self, node: &str, id: &str, taker: &str) -> Result<Opened, CoreError> {
        let tx = self
            .connection()
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let Some(Stored {
            delivery,
            mut state,
            from,
            reply_to,
            envelope,
        }) = stored(&tx, node, id)?
        else {
            return Ok(Opened::Missing);
        };
        let now = clock::now_iso();
        if UNREAD.contains(&state.as_str()) {
            if let Some(why) = envelope.fault() {
                if state == ACCEPTED {
                    quarantine(&tx, delivery, &why, &now)?;
                    state = QUARANTINED.to_string();
                }
                tx.commit()?;
                return Ok(Opened::Faulty { state, why });
            }
            if state == ACCEPTED {
                lend(&tx, delivery, taker, &now)?;
                state = CLAIMED.to_string();
            }
        } else if !SETTLED.contains(&state.as_str()) {
            return Ok(Opened::Closed(state));
        } else if !envelope.is_whole() {
            return Ok(Opened::Closed(states::TAMPERED.to_string()));
        }
        let reply_to = parent(&tx, node, reply_to.as_deref())?;
        tx.commit()?;
        Ok(Opened::Shown {
            state,
            from,
            body: envelope.body,
            reply_to,
        })
    }

    /// Takes a node, the full id of a message and a state; moves the delivery there from the state
    /// before it. Returns what was done, or the sentence that refuses it.
    pub fn acknowledge(
        &mut self,
        node: &str,
        id: &str,
        state: &str,
    ) -> Result<Result<&'static str, String>, CoreError> {
        let Some((_, from, column)) = TRANSITIONS.iter().find(|(to, _, _)| *to == state) else {
            return Ok(Err(format!("unknown state {state}")));
        };
        let tx = self
            .connection()
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let current: Option<String> = tx
            .query_row(
                "SELECT state FROM deliveries WHERE recipient_id = ?1 AND message_id = ?2",
                [node, id],
                |r| r.get(0),
            )
            .optional()?;
        match current {
            None => Ok(Err("no such delivery row".to_string())),
            Some(current) if current == state => Ok(Ok("idempotent — already in that state")),
            Some(current) if current != *from => {
                Ok(Err(format!("cannot move from {current} to {state}")))
            }
            Some(_) => {
                tx.execute(
                    &format!(
                        "UPDATE deliveries SET state = ?1, {column} = ?2, updated_at = ?2 \
                          WHERE recipient_id = ?3 AND message_id = ?4"
                    ),
                    [state, &clock::now_iso(), node, id],
                )?;
                tx.commit()?;
                Ok(Ok("OK"))
            }
        }
    }
}

/// One delivery with what is shown and checked of its message.
struct Stored {
    delivery: i64,
    state: String,
    from: String,
    reply_to: Option<String>,
    envelope: Envelope,
}

/// The delivery of a message to a node.
fn stored(con: &Connection, node: &str, id: &str) -> rusqlite::Result<Option<Stored>> {
    con.query_row(
        "SELECT d.id AS delivery, d.state, m.* \
           FROM deliveries d JOIN messages m ON m.id = d.message_id \
          WHERE d.recipient_id = ?1 AND m.id = ?2",
        [node, id],
        |r| {
            Ok(Stored {
                delivery: r.get("delivery")?,
                state: r.get("state")?,
                from: r.get("sender_id")?,
                reply_to: r.get("reply_to")?,
                envelope: envelope(r)?,
            })
        },
    )
    .optional()
}

/// The waiting mail of a node, at most `limit`: each delivery, what is checked of its message,
/// and the message without its body.
fn waiting(
    con: &Connection,
    node: &str,
    limit: i64,
) -> rusqlite::Result<Vec<(i64, Envelope, Value)>> {
    con.prepare(&format!(
        "SELECT d.id AS delivery, d.attempts, m.* \
           FROM deliveries d JOIN messages m ON m.id = d.message_id \
          WHERE {} ORDER BY {IN_ORDER} LIMIT ?2",
        ready()
    ))?
    .query_map(params![node, limit], |r| {
        let text = |name: &str| r.get::<_, String>(name);
        let sender = text("sender_id")?;
        let message = json!({
            "did": r.get::<_, i64>("delivery")?,
            "state": CLAIMED,
            "attempts": r.get::<_, i64>("attempts")?,
            "id": text("id")?,
            "sender_id": sender,
            "sender": sender,
            "from": sender,
            "subject": text("subject")?,
            "accepted_at": text("accepted_at")?,
            "thread_id": text("thread_id")?,
            "reply_to": r.get::<_, Option<String>>("reply_to")?,
            "priority": text("priority")?,
            "schema_version": text("schema_version")?,
            "expires_at": r.get::<_, Option<String>>("expires_at")?,
            "body_hash": text("body_hash")?,
        });
        Ok((r.get("delivery")?, envelope(r)?, message))
    })?
    .collect()
}

/// The message a letter answers, as the node may see it: its id and subject, its id alone, or
/// null for a letter that answers nothing.
fn parent(con: &Connection, node: &str, id: Option<&str>) -> rusqlite::Result<Value> {
    let Some(id) = id.filter(|id| !id.is_empty()) else {
        return Ok(Value::Null);
    };
    let subject: Option<String> = con
        .query_row(
            &format!("SELECT m.subject FROM messages m WHERE m.id = ?2 AND {VISIBLE}"),
            [node, id],
            |r| r.get(0),
        )
        .optional()?;
    Ok(match subject {
        Some(subject) => json!({"id": id, "subject": subject}),
        None => json!({"id": id}),
    })
}
