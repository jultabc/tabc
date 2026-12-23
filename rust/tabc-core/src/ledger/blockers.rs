//! The unopened mail that stops a node from sending.

use super::inbox::{deliveries_in, DIRECT};
use crate::refusal::{Refusal, Stopped};
use crate::states::UNOPENED;
use rusqlite::{params_from_iter, Connection};
use serde_json::{json, Value};

/// Most messages a refusal lists.
const LISTED_MAX: usize = 10;

const CODE: &str = "UNREAD_BLOCKED";

/// How many unopened deliveries of a scope there are, and the oldest of them.
struct Blocking {
    count: i64,
    oldest: Vec<Value>,
}

/// Takes a node, a further condition and the values of its places from `?2` on; returns the
/// unopened mail of the node that meets it.
fn blocking(
    con: &Connection,
    node: &str,
    scope: &str,
    values: &[&str],
) -> rusqlite::Result<Blocking> {
    let from = format!("{} AND {scope}", deliveries_in(UNOPENED));
    let places = || params_from_iter(std::iter::once(&node).chain(values));
    let count = con.query_row(&format!("SELECT COUNT(*) {from}"), places(), |r| r.get(0))?;
    let oldest = con
        .prepare(&format!(
            "SELECT m.id, m.sender_id, m.subject, m.accepted_at {from} \
              ORDER BY m.accepted_at, m.rowid LIMIT {LISTED_MAX}"
        ))?
        .query_map(places(), |r| {
            Ok(json!({
                "id": r.get::<_, String>(0)?,
                "from": r.get::<_, String>(1)?,
                "subject": r.get::<_, String>(2)?,
                "accepted_at": r.get::<_, String>(3)?,
            }))
        })?
        .collect::<rusqlite::Result<_>>()?;
    Ok(Blocking { count, oldest })
}

/// Refuses while the sender has unopened mail in this tac.
pub(super) fn check_tac(con: &Connection, sender: &str, tac: &str) -> Result<(), Stopped> {
    let found = blocking(con, sender, "m.tac_id = ?2", &[tac])?;
    if found.count == 0 {
        return Ok(());
    }
    let error = format!(
        "tac '{tac}': {} unread. Read them first (tabc tac show {tac} --node {sender}). \
         For older messages, use tabc dm --node {sender} and open each message.",
        found.count
    );
    let details = json!({
        "scope": "tac",
        "tac": tac,
        "unread": found.count,
        "messages": found.oldest,
        "more": found.count - found.oldest.len() as i64,
    });
    Err(blocked(
        error,
        "open the unread messages in this tac, then send",
        details,
    ))
}

/// Refuses while the sender has unopened direct mail from one of these nodes.
pub(super) fn check_direct(
    con: &Connection,
    sender: &str,
    recipients: &[String],
) -> Result<(), Stopped> {
    let mut counts = Vec::new();
    for node in recipients {
        let scope = format!("{DIRECT} AND m.sender_id = ?2");
        let found = blocking(con, sender, &scope, &[node])?;
        if found.count > 0 {
            counts.push((node.as_str(), found.count));
        }
    }
    if counts.is_empty() {
        return Ok(());
    }
    let places: Vec<String> = (0..counts.len()).map(|i| format!("?{}", i + 2)).collect();
    let scope = format!("{DIRECT} AND m.sender_id IN ({})", places.join(","));
    let names: Vec<&str> = counts.iter().map(|(node, _)| *node).collect();
    let oldest = blocking(con, sender, &scope, &names)?.oldest;
    let total: i64 = counts.iter().map(|(_, n)| n).sum();
    let listed: Vec<String> = counts
        .iter()
        .map(|(node, n)| format!("{node} ({n})"))
        .collect();
    let nodes: Vec<Value> = counts
        .iter()
        .map(|(node, n)| json!({"node": node, "unread": n}))
        .collect();
    let error = format!(
        "read their messages first: {}. Open them with tabc open, then send. Listen before \
         speaking.",
        listed.join(", ")
    );
    let details = json!({
        "scope": "dm",
        "recipients": nodes,
        "more": total - oldest.len() as i64,
        "messages": oldest,
    });
    Err(blocked(
        error,
        "open the unread messages from these recipients, then send",
        details,
    ))
}

fn blocked(error: String, message: &str, details: Value) -> Stopped {
    Stopped::Refused(Box::new(Refusal {
        error,
        code: CODE,
        message: message.to_string(),
        details,
        retry: "after_condition",
        internal: None,
    }))
}
