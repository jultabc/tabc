//! The paths that only read: `/status`, `/sent`, `/thread` and `/who`.

use crate::answer::Answer;
use crate::clock;
use crate::log;
use crate::presence;
use crate::query;
use crate::request::Request;
use crate::ring::ring_text;
use crate::routes::Server;
use serde_json::{json, Value};
use tabc_core::ledger::{thread_page, Ledger, Refusal, ThreadError, PAGE_MAX, SENT_MOST};

/// The messages `/sent` gives when no limit is asked for.
const SENT_DEFAULT: i64 = 20;

/// Longest a `limit` of `/thread` may be written, in digits.
const LIMIT_DIGITS_MAX: usize = 6;

/// Takes the value of a `node` parameter and the node that signed; returns the refusal when the
/// parameter is missing or names another node.
fn own_node(asked: &str, signer: &str, other: &str) -> Result<(), Answer> {
    if asked.is_empty() {
        Err(Answer::sentence(400, "node is required"))
    } else if asked != signer {
        Err(Answer::sentence(403, other))
    } else {
        Ok(())
    }
}

fn refused(status: u16, refusal: &Refusal) -> Answer {
    Answer::refusal(
        status,
        &refusal.error,
        refusal.code,
        &refusal.message,
        refusal.details.clone(),
        refusal.retry,
    )
}

/// `GET /status`: the unread counts of the signing node, its doorbell line and the time.
pub fn status(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let query = query::plain(request.query());
    own_node(
        query.get("node").copied().unwrap_or_default(),
        node,
        "a node may read only its own mailbox",
    )?;
    let ledger = Ledger::open(&server.ledger)?;
    let snapshot = ledger.snapshot()?;
    let mut answer = snapshot.inbox_status(node)?;
    let ring = ring_text(&snapshot.unread_senders(node)?);
    answer["ring"] = ring.map_or(Value::Null, Value::from);
    answer["checked_at"] = json!(clock::now_iso());
    Ok(Answer::new(200, answer))
}

/// `GET /sent`: the messages the signing node sent, newest first.
pub fn sent(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let query = query::plain(request.query());
    own_node(
        query.get("node").copied().unwrap_or_default(),
        node,
        "a node may read only its own sent history",
    )?;
    let limit = match query.get("limit") {
        None => Some(SENT_DEFAULT),
        Some(text) => query::whole_number(text).filter(|n| (1..=SENT_MOST).contains(n)),
    };
    let limit = limit.ok_or_else(|| {
        Answer::sentence(
            400,
            &format!("limit must be an integer from 1 to {SENT_MOST}"),
        )
    })?;
    let ledger = Ledger::open(&server.ledger)?;
    let messages = ledger
        .snapshot()?
        .sent(node, limit, query.get("id").copied())?;
    Ok(Answer::new(200, json!({"messages": messages})))
}

/// `GET /thread`: one thread as the signing node sees it, a page of it.
pub fn thread(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let params = query::decoded(request.query());
    if params.values().any(|values| values.len() != 1) {
        return Err(Answer::sentence(400, "each parameter once"));
    }
    let first = |name: &str| params.get(name).map(|values| values[0].as_str());
    own_node(
        first("node").unwrap_or_default(),
        node,
        "a node may read only its own threads",
    )?;
    let target = first("id").unwrap_or_default();
    let ledger = Ledger::open(&server.ledger)?;
    let rows = match ledger.snapshot()?.thread_view(node, target) {
        Ok(rows) => rows,
        Err(ThreadError::Ledger(e)) => return Err(e.into()),
        Err(ThreadError::Refused(refusal)) => {
            if let Some(reason) = refusal.internal {
                let target = refusal.details["target"].as_str().unwrap_or_default();
                log::line(format_args!(
                    "reply target unavailable node={node} target='{target}' reason={reason}"
                ));
            }
            return Err(refused(404, &refusal));
        }
    };
    let limit = match first("limit") {
        None => PAGE_MAX,
        Some(text) => digits_limit(text),
    };
    match thread_page(&rows, limit, first("after")) {
        Ok(page) => Ok(Answer::new(
            200,
            json!({
                "messages": page.messages,
                "total": page.total,
                "returned": page.returned,
                "more": page.more,
                "next_after": page.next_after,
                "checked_at": clock::now_iso(),
            }),
        )),
        Err(refusal) => Err(refused(400, &refusal)),
    }
}

/// Takes the text of a `limit` of `/thread`; returns its number when it is up to
/// `LIMIT_DIGITS_MAX` ASCII digits, else -1.
fn digits_limit(text: &str) -> i64 {
    let digits = !text.is_empty()
        && text.len() <= LIMIT_DIGITS_MAX
        && text.bytes().all(|b| b.is_ascii_digit());
    if digits {
        text.parse().unwrap_or(-1)
    } else {
        -1
    }
}

/// `GET /who`: every node that is not removed, with what it is doing now.
pub fn who(server: &Server, _request: &Request, _node: &str) -> Result<Answer, Answer> {
    presence::refresh(&server.ledger)?;
    let ledger = Ledger::open(&server.ledger)?;
    let nodes = ledger.snapshot()?.roster()?;
    Ok(Answer::new(200, json!({"nodes": nodes})))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_page_limit_is_up_to_six_ascii_digits() {
        for (text, want) in [
            ("5", 5),
            ("000005", 5),
            ("0000005", -1),
            ("", -1),
            ("+5", -1),
            ("1_0", -1),
            ("²", -1),
        ] {
            assert_eq!(digits_limit(text), want, "{text}");
        }
    }
}
