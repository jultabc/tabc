//! The paths that send a letter: `/send`, and `/send_check`, which says what `/send` would do.

use crate::answer::Answer;
use crate::log;
use crate::request::Request;
use crate::routes::Server;
use serde_json::{json, Value};
use tabc_core::base58;
use tabc_core::clock;
use tabc_core::fields::{Field, Fields};
use tabc_core::ledger::{Ledger, Writer, NOT_MEMBER};
use tabc_core::letter::{self, Letter};
use tabc_core::message_id;
use tabc_core::refusal::Stopped;

/// Reads the letter of a request; 403 when it is sent in the name of another node.
fn letter_of(request: &Request, node: &str) -> Result<Result<Letter, Stopped>, Answer> {
    // A body that is no JSON object names no sender.
    let fields = Fields::read(&request.body).unwrap_or_default();
    if fields.get("from") != Field::Text(node.to_string()) {
        return Err(Answer::sentence(403, "a node may send only as itself"));
    }
    Ok(letter::read(node, &fields))
}

/// Takes why a letter was refused; returns the status of the answer and its body.
fn refused(node: &str, why: Stopped) -> Result<(u16, Value), Answer> {
    match why {
        Stopped::Ledger(e) => Err(e.into()),
        Stopped::Sentence(text) => Ok((400, json!({"error": text}))),
        Stopped::Refused(refusal) => {
            log::unavailable_target(node, &refusal);
            let status = if refusal.code == NOT_MEMBER { 403 } else { 400 };
            let mut body = Answer::refused(status, &refusal).body;
            if status == 403 {
                body["msg"] = json!(refusal.error);
            }
            Ok((status, body))
        }
    }
}

/// `POST /send`: stores the letter once and rings the doorbell of its recipients.
pub fn send(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let unnamed_id = message_id::from_signature(
        &base58::decode(&request.header("X-Node-Sig")).map_err(Answer::from)?,
    );
    let sent = letter_of(request, node)?.and_then(|letter| {
        let sent = Writer::open(&server.ledger)?.send(&letter, &unnamed_id)?;
        Ok((letter, sent))
    });
    let (letter, sent) = match sent {
        Ok(done) => done,
        Err(why) => {
            let (status, body) = refused(node, why)?;
            return Err(Answer::new(status, body));
        }
    };
    let info = if sent.stored {
        let rung = server.doorbell.ring(&server.ledger, &letter, &sent);
        if let Err(why) = &rung {
            log::line(format_args!("doorbell of {} not rung: {why}", sent.id));
        }
        json!({
            "recipients": sent.recipients,
            "doorbell_ok": rung.is_ok(),
            "doorbell_err": rung.err().unwrap_or_default(),
        })
    } else {
        json!("identical envelope resent — not stored twice")
    };
    Ok(Answer::new(
        200,
        json!({"id": sent.id, "info": info, "pending": sent.pending}),
    ))
}

/// `POST /send_check`: whether the letter would be sent, and to whom. Nothing is written.
pub fn send_check(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let checked = letter_of(request, node)?.and_then(|letter| {
        let ledger = Ledger::open(&server.ledger)?;
        let recipients = ledger.snapshot()?.send_check(&letter)?;
        Ok(recipients)
    });
    let body = match checked {
        Ok(recipients) => json!({
            "would_send": true,
            "recipients": recipients,
            "checked_at": clock::now_iso(),
        }),
        Err(why) => {
            let (_, mut body) = refused(node, why)?;
            body["would_send"] = json!(false);
            body
        }
    };
    Ok(Answer::new(200, body))
}
