//! Sending a letter: whether the ledger lets it be sent, and storing it.

use super::nodes::{standing, Standing, REMOVED};
use super::reply_target::{self, Found};
use super::{blockers, ledger_error, tacs, Snapshot, Writer};
use crate::canonical::hex_sha256;
use crate::clock;
use crate::consts::PROTOCOL_VERSION;
use crate::letter::{Audience, Letter, ReplyTo};
use crate::refusal::Stopped;
use crate::states::ACCEPTED;
use rusqlite::{ffi, params, Connection, OptionalExtension, TransactionBehavior};
use serde_json::{json, Map, Value};

/// The name in `to` that stands for every other node that is not removed.
const ALL: &str = "all";

/// Whom a letter goes to and what it answers.
struct Judged {
    recipients: Vec<String>,
    parent: Option<Found>,
}

/// A letter in the ledger. `stored`: false when the same letter was already there. `pending`:
/// unread deliveries of the sender's messages, by recipient.
#[derive(Debug)]
pub struct Sent {
    pub id: String,
    pub stored: bool,
    pub recipients: Vec<String>,
    pub pending: Map<String, Value>,
}

impl Snapshot<'_> {
    /// Takes a letter; returns the nodes it would be delivered to, or why it would be refused.
    pub fn send_check(&self, letter: &Letter) -> Result<Vec<String>, Stopped> {
        Ok(judge(self.connection(), letter)?.recipients)
    }
}

impl Writer {
    /// Takes a letter and the id it gets when it names none; judges and stores it in one
    /// transaction that holds the write lock from its start. A refused letter changes nothing.
    pub fn send(&mut self, letter: &Letter, unnamed_id: &str) -> Result<Sent, Stopped> {
        let tx = self
            .connection()
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let judged = judge(&tx, letter)?;
        let row = Row::of(letter, &judged, unnamed_id);
        let stored = match store(&tx, letter, &row, &judged.recipients) {
            Ok(()) => true,
            Err(e) if is_taken(&e) => false,
            Err(e) => return Err(e.into()),
        };
        if !stored && !is_same(&tx, letter, &row, &judged.recipients)? {
            return Err(Stopped::Sentence(format!(
                "conflict: id={} already holds different content",
                row.id
            )));
        }
        let pending = pending(&tx, &letter.sender)?;
        tx.commit()?;
        Ok(Sent {
            id: row.id,
            stored,
            recipients: judged.recipients,
            pending,
        })
    }
}

/// The columns of a message that do not stand in its letter as they are stored.
struct Row {
    id: String,
    thread_id: String,
    reply_to: Option<String>,
    body_hash: String,
    tac_id: Option<String>,
}

impl Row {
    fn of(letter: &Letter, judged: &Judged, unnamed_id: &str) -> Row {
        let id = letter
            .message_id
            .clone()
            .unwrap_or_else(|| unnamed_id.to_string());
        let thread_id = match &judged.parent {
            Some(parent) => parent.thread_id.clone(),
            None => letter.thread_id.clone().unwrap_or_else(|| id.clone()),
        };
        Row {
            thread_id,
            reply_to: judged.parent.as_ref().map(|parent| parent.id.clone()),
            body_hash: hex_sha256(&letter.body),
            tac_id: match &letter.audience {
                Audience::Tac(tac) => Some(tac.clone()),
                _ => None,
            },
            id,
        }
    }
}

/// Decides, without writing, whether a letter can be sent.
fn judge(con: &Connection, letter: &Letter) -> Result<Judged, Stopped> {
    let sender = letter.sender.as_str();
    let refused = |text: String| Err(Stopped::Sentence(text));
    match standing(con, sender)? {
        Standing::Unregistered => return refused(format!("unregistered sender: {sender}")),
        Standing::Removed => {
            return refused(format!(
                "a removed node cannot send: {sender} (restore it first)"
            ))
        }
        Standing::Active => {}
    }
    let parent = match &letter.reply_to {
        ReplyTo::Nothing => None,
        ReplyTo::Message(target) => Some(reply_target::find(con, sender, target)?),
        ReplyTo::NotText => return Err(reply_target::not_text().into()),
    };
    let recipients = receiving(con, named(con, letter)?)?;
    let direct = matches!(letter.audience, Audience::Nodes(_));
    if direct && !is_node(con, sender, "is_program = 1")? {
        blockers::check_direct(con, sender, &recipients)?;
    }
    Ok(Judged { recipients, parent })
}

/// Takes the nodes a letter names; returns those that can receive. Refuses when one of them is a
/// program, or when none is left.
fn receiving(con: &Connection, named: Vec<String>) -> Result<Vec<String>, Stopped> {
    let can = |node: &String, condition: &str| {
        is_node(
            con,
            node,
            &format!("node_id NOT IN {REMOVED} AND {condition}"),
        )
    };
    let refused = |text: String| Err(Stopped::Sentence(text));
    let mut programs = Vec::new();
    let mut recipients = Vec::new();
    for node in named {
        if can(&node, "is_program = 1")? {
            programs.push(node);
        } else if can(&node, "1")? {
            recipients.push(node);
        }
    }
    if !programs.is_empty() {
        return refused(format!(
            "program nodes are send-only and cannot receive: {}",
            programs.join(", ")
        ));
    }
    if recipients.is_empty() {
        return refused("no valid recipients".to_string());
    }
    Ok(recipients)
}

/// The nodes a letter names, those that cannot receive included. A tac names its members but the
/// sender and the program nodes.
fn named(con: &Connection, letter: &Letter) -> Result<Vec<String>, Stopped> {
    let sender = letter.sender.as_str();
    match &letter.audience {
        Audience::TacAndEveryone => Err(Stopped::Sentence(
            "broadcast and tac are mutually exclusive: an announcement goes to everyone, a tac \
             to its members"
                .to_string(),
        )),
        Audience::Everyone => Ok(others(con, sender, "is_program = 0")?),
        Audience::Tac(tac) => {
            tacs::check(con, sender, tac)?;
            blockers::check_tac(con, sender, tac)?;
            let mut members = Vec::new();
            for member in tacs::members(con, tac)? {
                if member != sender && !is_node(con, &member, "is_program = 1")? {
                    members.push(member);
                }
            }
            if members.is_empty() {
                return Err(Stopped::Sentence(format!(
                    "tac '{tac}': no valid members once the sender is excluded"
                )));
            }
            Ok(members)
        }
        Audience::Nodes(nodes) if *nodes == [ALL] => Ok(others(con, sender, "1")?),
        Audience::Nodes(nodes) => Ok(nodes.clone()),
    }
}

/// Whether a node has a row that meets a condition.
fn is_node(con: &Connection, node: &str, condition: &str) -> rusqlite::Result<bool> {
    let found = con
        .query_row(
            &format!("SELECT 1 FROM nodes WHERE node_id = ?1 AND {condition}"),
            [node],
            |_| Ok(()),
        )
        .optional()?;
    Ok(found.is_some())
}

/// Every node but `sender` that is not removed and meets a condition, ordered by name.
fn others(con: &Connection, sender: &str, condition: &str) -> rusqlite::Result<Vec<String>> {
    con.prepare(&format!(
        "SELECT node_id FROM nodes WHERE node_id != ?1 AND node_id NOT IN {REMOVED} \
          AND {condition} ORDER BY node_id"
    ))?
    .query_map([sender], |r| r.get(0))?
    .collect()
}

/// Writes the message, its search text and one delivery for each recipient.
fn store(
    con: &Connection,
    letter: &Letter,
    row: &Row,
    recipients: &[String],
) -> rusqlite::Result<()> {
    let now = clock::now_iso();
    con.execute(
        "INSERT INTO messages (id, sender_id, client_ts, accepted_at, subject, body, body_hash, \
         reply_to, thread_id, schema_version, expires_at, priority, tac_id, broadcast) \
         VALUES (?1, ?2, ?3, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13)",
        params![
            row.id,
            letter.sender,
            now,
            letter.subject,
            letter.body,
            row.body_hash,
            row.reply_to,
            row.thread_id,
            PROTOCOL_VERSION,
            letter.expires_at,
            letter.priority,
            row.tac_id,
            letter.audience == Audience::Everyone,
        ],
    )?;
    con.execute(
        "INSERT INTO messages_fts (rowid, subject, body) VALUES (?1, ?2, ?3)",
        params![con.last_insert_rowid(), letter.subject, letter.body],
    )?;
    let mut deliver = con.prepare(
        "INSERT INTO deliveries (message_id, recipient_id, state, created_at, updated_at) \
         VALUES (?1, ?2, ?3, ?4, ?4)",
    )?;
    for node in recipients {
        deliver.execute(params![row.id, node, ACCEPTED, now])?;
    }
    Ok(())
}

/// Whether an insert failed because a key was already there.
fn is_taken(e: &rusqlite::Error) -> bool {
    matches!(
        e.sqlite_error().map(|e| e.extended_code.get()),
        Some(ffi::SQLITE_CONSTRAINT_PRIMARYKEY | ffi::SQLITE_CONSTRAINT_UNIQUE)
    )
}

/// Whether the message that has this id holds the same letter: sender, body, subject, priority,
/// reply target, thread, expiry and recipients.
fn is_same(
    con: &Connection,
    letter: &Letter,
    row: &Row,
    recipients: &[String],
) -> rusqlite::Result<bool> {
    let same = con
        .query_row(
            "SELECT sender_id = ?2 AND body_hash = ?3 AND subject = ?4 AND priority = ?5 \
                AND reply_to IS ?6 AND thread_id = ?7 AND expires_at IS ?8 \
               FROM messages WHERE id = ?1",
            params![
                row.id,
                letter.sender,
                row.body_hash,
                letter.subject,
                letter.priority,
                row.reply_to,
                row.thread_id,
                letter.expires_at,
            ],
            |r| r.get(0),
        )
        .optional()?
        .unwrap_or(false);
    let mut before: Vec<String> = con
        .prepare("SELECT recipient_id FROM deliveries WHERE message_id = ?1")?
        .query_map([&row.id], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let mut now = recipients.to_vec();
    before.sort();
    now.sort();
    Ok(same && before == now)
}

/// Unread deliveries of a sender's messages by recipient, the most first.
fn pending(con: &Connection, sender: &str) -> Result<Map<String, Value>, Stopped> {
    let sql = format!(
        "SELECT d.recipient_id, COUNT(*) FROM deliveries d JOIN messages m ON m.id = d.message_id \
          WHERE m.sender_id = ?1 AND d.state IN ({}) GROUP BY d.recipient_id \
          ORDER BY COUNT(*) DESC, d.recipient_id",
        crate::states::sql_list(crate::states::UNREAD)
    );
    let counts = con
        .prepare(&sql)?
        .query_map([sender], |r| Ok((r.get(0)?, json!(r.get::<_, i64>(1)?))))?
        .collect::<rusqlite::Result<_>>()
        .map_err(ledger_error)?;
    Ok(counts)
}
