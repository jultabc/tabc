//! Why a request is not carried out.

use crate::error::CoreError;
use serde_json::Value;

/// A refused request: the sentence, a code, a message, details and whether the same request may
/// work later ("never", "as_is" or "after_condition"). `internal` says what the answer must not:
/// for an unavailable target, whether the id is "unseen" by the node or "unknown" to the ledger.
#[derive(Debug, PartialEq)]
pub struct Refusal {
    pub error: String,
    pub code: &'static str,
    pub message: String,
    pub details: Value,
    pub retry: &'static str,
    pub internal: Option<&'static str>,
}

/// Why nothing was done: a sentence without a code, a refusal with one, or the ledger itself.
#[derive(Debug)]
pub enum Stopped {
    Sentence(String),
    Refused(Box<Refusal>),
    Ledger(CoreError),
}

impl From<CoreError> for Stopped {
    fn from(e: CoreError) -> Stopped {
        Stopped::Ledger(e)
    }
}

impl From<Box<Refusal>> for Stopped {
    fn from(refusal: Box<Refusal>) -> Stopped {
        Stopped::Refused(refusal)
    }
}

impl From<rusqlite::Error> for Stopped {
    fn from(e: rusqlite::Error) -> Stopped {
        Stopped::Ledger(e.into())
    }
}

/// A refusal that is the same whenever the request is.
pub(crate) fn never(
    error: String,
    code: &'static str,
    message: impl Into<String>,
    details: Value,
) -> Box<Refusal> {
    Box::new(Refusal {
        error,
        code,
        message: message.into(),
        details,
        retry: "never",
        internal: None,
    })
}
