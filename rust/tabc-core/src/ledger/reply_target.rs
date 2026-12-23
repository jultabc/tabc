//! The message a reply target names: which messages a node may see, the shape of a target, and
//! finding the one message a full or a short id stands for.

use super::ledger_error;
use super::read::Snapshot;
use crate::error::CoreError;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};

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

/// A refused request: the sentence, a code, a message, details and whether the same request may
/// work later ("never" or "as_is"). `internal` says what the answer must not: for an
/// unavailable target, whether the id is "unseen" by the node or "unknown" to the ledger.
#[derive(Debug, PartialEq)]
pub struct Refusal {
    pub error: String,
    pub code: &'static str,
    pub message: String,
    pub details: Value,
    pub retry: &'static str,
    pub internal: Option<&'static str>,
}

/// Why a thread could not be given.
#[derive(Debug)]
pub enum ThreadError {
    Refused(Box<Refusal>),
    Ledger(CoreError),
}

impl From<CoreError> for ThreadError {
    fn from(e: CoreError) -> ThreadError {
        ThreadError::Ledger(e)
    }
}

impl From<Box<Refusal>> for ThreadError {
    fn from(refusal: Box<Refusal>) -> ThreadError {
        ThreadError::Refused(refusal)
    }
}

impl From<rusqlite::Error> for ThreadError {
    fn from(e: rusqlite::Error) -> ThreadError {
        ThreadError::Ledger(ledger_error(e))
    }
}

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
    Err(Box::new(Refusal {
        error: format!("reply target invalid: {why}"),
        code: "REPLY_TARGET_INVALID",
        message: why,
        details: json!({"field": "reply_to", "min_length": TARGET_MIN, "max_length": TARGET_MAX}),
        retry: "never",
        internal: None,
    }))
}

fn unavailable(target: &str, internal: &'static str) -> Box<Refusal> {
    Box::new(Refusal {
        error: format!("reply target unavailable: {target}"),
        code: "REPLY_TARGET_UNAVAILABLE",
        message: "no message with this id that the sender sent, received, or can read in one of \
                  its tacs"
            .to_string(),
        details: json!({"field": "reply_to", "target": target}),
        retry: "never",
        internal: Some(internal),
    })
}

fn ambiguous(target: &str, candidates: Vec<String>, total: i64) -> Box<Refusal> {
    let more = total - candidates.len() as i64;
    Box::new(Refusal {
        error: format!("reply target ambiguous: {target} matches {total} messages"),
        code: "REPLY_TARGET_AMBIGUOUS",
        message: "type more of the id".to_string(),
        details: json!({
            "field": "reply_to",
            "target": target,
            "candidates": candidates,
            "more": more,
        }),
        retry: "never",
        internal: None,
    })
}

impl Snapshot<'_> {
    /// Takes a node and a reply target (a message id or a prefix of one); returns the thread id of
    /// the one message of that node's view it names.
    pub(super) fn thread_of(&self, node: &str, target: &str) -> Result<String, ThreadError> {
        let target = target_shape(target)?;
        let con = self.connection();
        let exact = con
            .query_row(
                &format!("SELECT m.thread_id FROM messages m WHERE m.id = ?2 AND {VISIBLE}"),
                params![node, target],
                |r| r.get::<_, String>(0),
            )
            .optional()?;
        if let Some(thread_id) = exact {
            return Ok(thread_id);
        }
        let size = target.chars().count() as i64;
        let by_prefix = format!("substr(m.id, 1, ?2) = ?3 AND {VISIBLE}");
        let mut statement = con.prepare(&format!(
            "SELECT m.id, m.thread_id FROM messages m WHERE {by_prefix} \
              ORDER BY m.accepted_at, m.id LIMIT {}",
            CANDIDATES_MAX + 1
        ))?;
        let found = statement
            .query_map(params![node, size, target], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        match found.len() {
            0 => Err(unavailable(&target, self.why_not_visible(&target)?).into()),
            1 => Ok(found
                .into_iter()
                .next()
                .map(|(_, thread)| thread)
                .unwrap_or_default()),
            _ => {
                let total: i64 = con.query_row(
                    &format!("SELECT count(*) FROM messages m WHERE {by_prefix}"),
                    params![node, size, target],
                    |r| r.get(0),
                )?;
                let ids = found
                    .into_iter()
                    .take(CANDIDATES_MAX)
                    .map(|(id, _)| id)
                    .collect();
                Err(ambiguous(&target, ids, total).into())
            }
        }
    }

    /// Takes a checked target no message of the node's view has; returns "unseen" when another
    /// message has it, else "unknown".
    fn why_not_visible(&self, target: &str) -> rusqlite::Result<&'static str> {
        let found = self
            .connection()
            .query_row(
                "SELECT 1 FROM messages WHERE substr(id, 1, length(?1)) = ?1 LIMIT 1",
                [target],
                |_| Ok(()),
            )
            .optional()?;
        Ok(if found.is_some() { "unseen" } else { "unknown" })
    }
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
