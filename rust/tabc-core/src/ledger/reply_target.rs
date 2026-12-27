//! The message a reply target names: which messages a node may see, the shape of a target, and
//! finding the one message a full or a short id stands for.

use crate::consts::REPLY_TARGET_AMBIGUOUS;
use crate::refusal::{never, Refusal, Stopped};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde_json::json;

/// Fewest and most characters of a message id a reply target may be written with.
const TARGET_MIN: usize = 8;
const TARGET_MAX: usize = 36;

/// Characters a message id holds, after upper case is folded to lower case.
const ID_CHARS: &str = "0123456789abcdef-";

/// Most candidates an ambiguous target lists.
const CANDIDATES_MAX: usize = 10;

/// The messages a node may see (`?1` is the node): the ones it sent, the ones with a delivery to
/// it, and the ones to a tac it is a member of now.
pub(super) const VISIBLE: &str = "(m.sender_id = ?1 \
    OR EXISTS (SELECT 1 FROM deliveries d WHERE d.message_id = m.id AND d.recipient_id = ?1) \
    OR (m.tac_id IS NOT NULL AND EXISTS (SELECT 1 FROM tac_members tm \
        WHERE tm.tac_id = m.tac_id AND tm.member_node_id = ?1)))";

/// Takes a reply target; returns it in lower case, or the refusal for a target of another shape.
/// Nothing is looked up.
fn target_shape(target: &str) -> Result<String, Box<Refusal>> {
    let size = target.chars().count();
    let why = if !(TARGET_MIN..=TARGET_MAX).contains(&size) {
        format!("reply_to must be {TARGET_MIN} to {TARGET_MAX} characters of a message id")
    } else if !target.to_lowercase().chars().all(|c| ID_CHARS.contains(c)) {
        "reply_to may contain only 0-9, a-f and -".to_string()
    } else {
        return Ok(target.to_lowercase());
    };
    Err(invalid(&why))
}

fn invalid(why: &str) -> Box<Refusal> {
    never(
        format!("reply target invalid: {why}"),
        "REPLY_TARGET_INVALID",
        why,
        json!({"field": "reply_to", "min_length": TARGET_MIN, "max_length": TARGET_MAX}),
    )
}

/// The refusal of a reply target that is not text.
pub(super) fn not_text() -> Box<Refusal> {
    invalid("reply_to must be a string")
}

fn unavailable(target: &str, internal: &'static str) -> Box<Refusal> {
    let mut refusal = never(
        format!("reply target unavailable: {target}"),
        "REPLY_TARGET_UNAVAILABLE",
        "no message with this id that the sender sent, received, or can read in one of its tacs",
        json!({"field": "reply_to", "target": target}),
    );
    refusal.internal = Some(internal);
    refusal
}

fn ambiguous(target: &str, candidates: &[String], total: i64) -> Box<Refusal> {
    never(
        format!("reply target ambiguous: {target} matches {total} messages"),
        REPLY_TARGET_AMBIGUOUS,
        "type more of the id",
        json!({
            "field": "reply_to",
            "target": target,
            "candidates": candidates,
            "more": total - candidates.len() as i64,
        }),
    )
}

/// The one message a target names.
#[derive(Debug)]
pub(super) struct Found {
    pub id: String,
    pub thread_id: String,
}

fn found(r: &Row<'_>) -> rusqlite::Result<Found> {
    Ok(Found {
        id: r.get(0)?,
        thread_id: r.get(1)?,
    })
}

/// Takes a node and a reply target (a message id or a prefix of one); returns the one message of
/// that node's view it names.
pub(super) fn find(con: &Connection, node: &str, target: &str) -> Result<Found, Stopped> {
    let target = target_shape(target)?;
    let exact = con
        .query_row(
            &format!("SELECT m.id, m.thread_id FROM messages m WHERE m.id = ?2 AND {VISIBLE}"),
            params![node, target],
            found,
        )
        .optional()?;
    if let Some(exact) = exact {
        return Ok(exact);
    }
    let by_prefix = format!("substr(m.id, 1, length(?2)) = ?2 AND {VISIBLE}");
    let mut statement = con.prepare(&format!(
        "SELECT m.id, m.thread_id FROM messages m WHERE {by_prefix} \
          ORDER BY m.accepted_at, m.id LIMIT {}",
        CANDIDATES_MAX + 1
    ))?;
    let mut alike = statement
        .query_map([node, &target], found)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    match (alike.pop(), alike.is_empty()) {
        (None, _) => Err(unavailable(&target, why_not_visible(con, &target)?).into()),
        (Some(only), true) => Ok(only),
        (Some(last), false) => {
            alike.push(last);
            let total = con.query_row(
                &format!("SELECT count(*) FROM messages m WHERE {by_prefix}"),
                [node, &target],
                |r| r.get(0),
            )?;
            let ids: Vec<String> = alike
                .into_iter()
                .take(CANDIDATES_MAX)
                .map(|one| one.id)
                .collect();
            Err(ambiguous(&target, &ids, total).into())
        }
    }
}

/// Takes a checked target no message of the node's view has; returns "unseen" when another
/// message has it, else "unknown".
fn why_not_visible(con: &Connection, target: &str) -> rusqlite::Result<&'static str> {
    let found = con
        .query_row(
            "SELECT 1 FROM messages WHERE substr(id, 1, length(?1)) = ?1 LIMIT 1",
            [target],
            |_| Ok(()),
        )
        .optional()?;
    Ok(if found.is_some() { "unseen" } else { "unknown" })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_target_is_checked_for_its_shape_before_any_lookup() {
        assert_eq!(target_shape("ABCDEF01").unwrap(), "abcdef01");
        for bad in ["abcdef0", &"a".repeat(37), "abcdefgh", "abcdef0 "] {
            assert_eq!(
                target_shape(bad).unwrap_err().code,
                "REPLY_TARGET_INVALID",
                "{bad}"
            );
        }
    }
}
