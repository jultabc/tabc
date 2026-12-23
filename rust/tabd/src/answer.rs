//! One answer: a status and JSON, and writing it to a connection.

use crate::log;
use serde_json::{json, Value};
use std::io::{self, Write};
use tabc_core::error::CoreError;
use tabc_core::refusal::Refusal;

/// Reason phrases of the statuses this server answers with.
const PHRASES: &[(u16, &str)] = &[
    (200, "OK"),
    (400, "Bad Request"),
    (401, "Unauthorized"),
    (403, "Forbidden"),
    (404, "Not Found"),
    (408, "Request Timeout"),
    (409, "Conflict"),
    (413, "Request Entity Too Large"),
    (414, "Request-URI Too Long"),
    (431, "Request Header Fields Too Large"),
    (500, "Internal Server Error"),
    (501, "Not Implemented"),
    (503, "Service Unavailable"),
];

/// The phrase of a status, or "" for one this server does not answer with.
fn phrase(status: u16) -> &'static str {
    let found = PHRASES.iter().find(|(known, _)| *known == status);
    found.map_or("", |(_, phrase)| phrase)
}

#[derive(Debug, PartialEq)]
pub struct Answer {
    pub status: u16,
    pub body: Value,
}

impl Answer {
    pub fn new(status: u16, body: Value) -> Answer {
        Answer { status, body }
    }

    /// An answer that is one sentence.
    pub fn sentence(status: u16, text: &str) -> Answer {
        Answer::new(status, json!({"error": text}))
    }

    /// An answer that says only the phrase of its status.
    pub fn phrase(status: u16) -> Answer {
        Answer::sentence(status, phrase(status))
    }

    /// A refusal: the sentence `error`, its code, a message, details, and `retry` ("never", or
    /// "as_is" when the same request may work later).
    pub fn refusal(
        status: u16,
        error: &str,
        code: &str,
        message: &str,
        details: Value,
        retry: &str,
    ) -> Answer {
        Answer::new(
            status,
            json!({
                "error": error,
                "code": code,
                "message": message,
                "details": details,
                "retry": retry,
            }),
        )
    }

    /// The answer that carries a refusal, without what it keeps for the log.
    pub fn refused(status: u16, refusal: &Refusal) -> Answer {
        Answer::refusal(
            status,
            &refusal.error,
            refusal.code,
            &refusal.message,
            refusal.details.clone(),
            refusal.retry,
        )
    }

    /// The answer to a request whose signature was not accepted. It names no reason.
    pub fn unauthorized() -> Answer {
        Answer::sentence(401, "token")
    }

    pub fn not_found() -> Answer {
        Answer::sentence(404, "not found")
    }

    /// The answer when the server itself failed. Nothing was stored.
    pub fn internal() -> Answer {
        let text = "internal error; nothing was stored";
        Answer::refusal(500, text, "INTERNAL", text, json!({}), "as_is")
    }

    /// Writes the answer as HTTP/1.0.
    pub fn write_to(&self, out: &mut impl Write) -> io::Result<()> {
        let phrase = phrase(self.status);
        let body = self.body.to_string();
        let head = format!(
            "HTTP/1.0 {} {phrase}\r\n\
             Server: tabd/{}\r\n\
             Content-Type: application/json; charset=utf-8\r\n\
             Content-Length: {}\r\n\
             X-Robots-Tag: noindex\r\n\r\n",
            self.status,
            env!("CARGO_PKG_VERSION"),
            body.len(),
        );
        out.write_all(head.as_bytes())?;
        out.write_all(body.as_bytes())?;
        out.flush()
    }
}

impl From<CoreError> for Answer {
    /// 503 when another process held the ledger, else 500. The reason goes to the log only.
    fn from(e: CoreError) -> Answer {
        log::line(format_args!("ledger: {e}"));
        match e {
            CoreError::LedgerBusy(_) => {
                let text = "the ledger is busy; nothing was stored";
                Answer::refusal(503, text, "LEDGER_BUSY", text, json!({}), "as_is")
            }
            _ => Answer::internal(),
        }
    }
}
