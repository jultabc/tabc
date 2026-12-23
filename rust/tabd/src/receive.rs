//! The paths of a node's own mailbox and of its presence: `/pull`, `/mailbox`, `/reopen`, `/ack`,
//! `/beat` and `/snooze`.

use crate::answer::Answer;
use crate::limits::{PULL_HOLD, PULL_TICK};
use crate::query::{self, whole_number};
use crate::request::Request;
use crate::routes::Server;
use serde_json::{json, Value};
use std::thread;
use std::time::Instant;
use tabc_core::clock;
use tabc_core::fields::{Field, Fields, NULL};
use tabc_core::ledger::{Claimed, Ledger, Opened, Writer};

/// How many messages `/pull` gives when no limit is asked for, and at most.
const PULL_DEFAULT: i64 = 10;
const PULL_MOST: i64 = 50;

/// How many titles `/mailbox` gives when no limit is asked for, and at most.
const TITLES_DEFAULT: i64 = 50;
const TITLES_MOST: i64 = 200;

/// How many characters of an id a sentence shows.
const ID_SHOWN: usize = 8;

const SECONDS_PER_MINUTE: i64 = 60;

/// Reads the node and the limit of a query about a node's own mailbox. `most` caps the limit.
fn own_mailbox(
    request: &Request,
    node: &str,
    other: &str,
    default: i64,
    most: i64,
) -> Result<i64, Answer> {
    let query = query::plain(request.query());
    query::own_node(query.get("node").copied(), node, other)?;
    match query.get("limit") {
        None => Some(default),
        Some(text) => whole_number(text).filter(|limit| *limit >= 0),
    }
    .map(|limit| limit.min(most))
    .ok_or_else(|| Answer::sentence(400, "limit must be an integer"))
}

/// Reads the fields of a request about the node that signed it; 403 when it names another.
fn own_fields(request: &Request, node: &str) -> Result<Fields, Answer> {
    // A body that is no JSON object names no node.
    let fields = Fields::read(&request.body).unwrap_or_default();
    if fields.get("node") == Field::Text(node.to_string()) {
        Ok(fields)
    } else {
        Err(Answer::sentence(403, "a node may act only on its own node"))
    }
}

/// `GET /pull`: lends the node its next messages, and waits for one when there is none.
pub fn pull(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let other = "a node may pull only its own mailbox";
    let limit = own_mailbox(request, node, other, PULL_DEFAULT, PULL_MOST)?;
    let until = Instant::now() + PULL_HOLD;
    let ledger = Ledger::open(&server.ledger)?;
    let claimed: Claimed = loop {
        let last = Instant::now() >= until;
        if ledger.snapshot()?.has_mail(node, limit)? {
            let claimed = Writer::open(&server.ledger)?.claim(node, limit)?;
            if !claimed.is_empty() {
                break claimed;
            }
        }
        if last {
            Writer::open(&server.ledger)?.mailbox_opened(node)?;
            break Claimed::default();
        }
        thread::sleep(PULL_TICK);
    };
    Ok(Answer::new(
        200,
        json!({"messages": claimed.messages, "quarantined": claimed.quarantined}),
    ))
}

/// `GET /mailbox`: the titles of the node's unread mail.
pub fn mailbox(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let other = "a node may read only its own mailbox";
    let limit = own_mailbox(request, node, other, TITLES_DEFAULT, TITLES_MOST)?;
    Writer::open(&server.ledger)?.mailbox_opened(node)?;
    let ledger = Ledger::open(&server.ledger)?;
    let titles = ledger.snapshot()?.titles(node, limit)?;
    Ok(Answer::new(200, json!({"unread": titles})))
}

/// Takes the fields of a request; returns the full id of the message of the node's mailbox it
/// names, or the sentence that refuses it.
fn named_message(
    server: &Server,
    fields: &Fields,
    node: &str,
) -> Result<Result<String, String>, Answer> {
    let id = match fields.get("message_id") {
        Field::Absent => String::new(),
        Field::Text(id) => id,
        _ => return Ok(Err("node and message_id must be strings".to_string())),
    };
    let ledger = Ledger::open(&server.ledger)?;
    let found = ledger.snapshot()?.find_delivery(node, &id)?;
    Ok(found)
}

/// `POST /reopen`: shows one message of the node's mailbox.
pub fn reopen(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let fields = own_fields(request, node)?;
    let id = named_message(server, &fields, node)?.map_err(|why| Answer::sentence(404, &why))?;
    let taker = format!("tabd:pid{}", std::process::id());
    let opened = Writer::open(&server.ledger)?.open_message(node, &id, &taker)?;
    let shown: String = id.chars().take(ID_SHOWN).collect();
    let refused = |mut body: Value, why: String| {
        body["error"] = json!(format!("message {shown} is {why}"));
        Err(Answer::new(409, body))
    };
    match opened {
        Opened::Shown {
            state,
            from,
            body,
            reply_to,
        } => Ok(Answer::new(
            200,
            json!({
                "ok": true,
                "id": id,
                "state": state,
                "from": from,
                "body": body,
                "reply_to": reply_to,
            }),
        )),
        Opened::Faulty { state, why } => refused(
            json!({"state": state, "quarantined": why}),
            format!("quarantined and cannot be opened ({why})"),
        ),
        Opened::Closed(state) => refused(
            json!({"state": state}),
            format!("{state} and cannot be opened"),
        ),
        Opened::Missing => Err(Answer::sentence(404, "no such delivery")),
    }
}

/// `POST /ack`: moves one delivery of the node to the state after its own.
pub fn ack(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let fields = own_fields(request, node)?;
    let refused = |why: String| Answer::new(409, json!({"ok": false, "msg": why}));
    let id = named_message(server, &fields, node)?.map_err(refused)?;
    let state = match fields.get("state") {
        Field::Absent => String::new(),
        Field::Text(state) => state,
        _ => fields.written("state").to_string(),
    };
    let done = Writer::open(&server.ledger)?
        .acknowledge(node, &id, &state)?
        .map_err(refused)?;
    Ok(Answer::new(200, json!({"ok": true, "msg": done})))
}

/// `POST /beat`: notes that the node is there.
pub fn beat(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    own_fields(request, node)?;
    if Writer::open(&server.ledger)?.beat(node)? {
        Ok(Answer::new(200, json!({"ok": true, "msg": "OK"})))
    } else {
        let body = json!({"ok": false, "msg": "unregistered node"});
        Err(Answer::new(404, body))
    }
}

/// `POST /snooze`: keeps the node's doorbell quiet for `minutes`, or ends that with 0 or less.
/// Without `minutes` nothing changes. Answers how long it stays quiet.
pub fn snooze(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let fields = own_fields(request, node)?;
    let said = match fields.get("minutes") {
        Field::Absent | Field::Other(NULL) => None,
        _ => {
            let wrong = || Answer::sentence(400, "minutes must be a number");
            let minutes = whole_number(fields.written("minutes")).ok_or_else(wrong)?;
            let until = match minutes {
                1.. => Some(
                    clock::iso_after(minutes.saturating_mul(SECONDS_PER_MINUTE))
                        .ok_or_else(wrong)?,
                ),
                _ => None,
            };
            Writer::open(&server.ledger)?.set_quiet(node, until.as_deref())?;
            Some(match until {
                Some(until) => format!("snoozed {minutes}m — {node} (until {until})"),
                None => format!("snooze cleared — {node}"),
            })
        }
    };
    let ledger = Ledger::open(&server.ledger)?;
    let (until, left) = match ledger.snapshot()?.quiet(node)? {
        Some((until, left)) => (Some(until), left),
        None => (None, 0),
    };
    let mut body = json!({"node": node, "snooze_until": until, "remain_sec": left});
    if let Some(said) = said {
        body["msg"] = json!(said);
    }
    Ok(Answer::new(200, body))
}
