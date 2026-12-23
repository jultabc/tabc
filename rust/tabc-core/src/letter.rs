//! A letter as a sender asks for it to be sent, and the checks that need no ledger.

use crate::expiry;
use crate::fields::{Field, Fields, BOOLEAN, NULL};
use crate::refusal::{never, Refusal, Stopped};
use crate::text::is_blank;
use serde_json::json;

const BODY_BYTES_MAX: usize = 65_536;
const SUBJECT_BYTES_MAX: usize = 1_024;
const UNIT: &str = "utf8_bytes";

const PRIORITIES: &[&str] = &["now", "next", "batch"];
const PRIORITY_DEFAULT: &str = "next";

/// The sentence of a body that is missing and of one that is too large.
const BODY_MISSING_OR_TOO_LARGE: &str = "body is missing or too large";

/// What a field must be: in the sentence of a refusal, and in its message.
type Wanted = (&'static str, &'static str);
const A_TEXT: Wanted = ("a string", "a JSON string");
const TRUE_OR_FALSE: Wanted = ("true or false", "JSON true or false");
const TEXTS: Wanted = (
    "a string or a list of strings",
    "a JSON string or a list of them",
);

/// Who a letter is for.
#[derive(Debug, PartialEq)]
pub enum Audience {
    /// These nodes, as the sender wrote them.
    Nodes(Vec<String>),
    /// The members of the tac of this id.
    Tac(String),
    /// Every node that can receive.
    Everyone,
    /// A tac and everyone at once, which is refused.
    TacAndEveryone,
}

/// The message a letter answers.
#[derive(Debug, PartialEq)]
pub enum ReplyTo {
    Nothing,
    Message(String),
    NotText,
}

/// A letter whose fields can be stored. `thread_id` and `message_id` are never "".
#[derive(Debug)]
pub struct Letter {
    pub sender: String,
    pub audience: Audience,
    pub subject: String,
    pub body: String,
    pub priority: String,
    pub expires_at: Option<String>,
    pub reply_to: ReplyTo,
    pub message_id: Option<String>,
    pub thread_id: Option<String>,
}

/// Takes the sender and the fields of its request; returns the letter, or the first refusal.
pub fn read(sender: &str, fields: &Fields) -> Result<Letter, Stopped> {
    let (subject, body) = subject_and_body(fields)?;
    let message_id = optional_text(fields, "message_id")?;
    let thread_id = optional_text(fields, "thread_id")?;
    let expires_at = optional_text(fields, "expires_at")?;
    let audience = audience(fields)?;
    let priority = priority(fields)?;
    let expires_at = match expires_at {
        Some(text) if !text.is_empty() => Some(
            expiry::in_utc(&text)
                .ok_or_else(|| Stopped::Sentence("malformed expiry".to_string()))?,
        ),
        other => other,
    };
    Ok(Letter {
        sender: sender.to_string(),
        audience,
        subject,
        body,
        priority,
        expires_at,
        reply_to: match fields.get("reply_to") {
            Field::Absent | Field::Other(NULL) => ReplyTo::Nothing,
            Field::Text(target) => ReplyTo::Message(target),
            _ => ReplyTo::NotText,
        },
        message_id: message_id.filter(|id| !id.is_empty()),
        thread_id: thread_id.filter(|id| !id.is_empty()),
    })
}

/// The fields that hold text, in the order in which they are checked.
const TEXT_FIELDS: &[&str] = &[
    "body",
    "subject",
    "to",
    "tac",
    "priority",
    "message_id",
    "reply_to",
    "thread_id",
    "expires_at",
];

/// Checks the subject and the body: their types, then whether every text of the letter can be
/// written in UTF-8, then a missing, blank or too large one.
fn subject_and_body(fields: &Fields) -> Result<(String, String), Box<Refusal>> {
    let (subject, body) = (fields.get("subject"), fields.get("body"));
    for (name, field) in [("body", &body), ("subject", &subject)] {
        match field {
            Field::Other(NULL) if name == "body" => {}
            Field::Other(received) => return Err(wrong_type(name, A_TEXT, received)),
            _ => {}
        }
    }
    for name in TEXT_FIELDS {
        let mut values = fields.items(name).unwrap_or_default();
        values.push(fields.get(name));
        if values.contains(&Field::BrokenText) {
            return Err(not_utf8(name));
        }
    }
    let Field::Text(body) = body else {
        return Err(never(
            BODY_MISSING_OR_TOO_LARGE.to_string(),
            "BODY_MISSING",
            "body is missing",
            json!({"field": "body"}),
        ));
    };
    if is_blank(&body) {
        return Err(blank("body", "BODY_EMPTY"));
    }
    if body.len() > BODY_BYTES_MAX {
        let sentence = BODY_MISSING_OR_TOO_LARGE;
        let size = (body.len(), BODY_BYTES_MAX);
        return Err(too_large(sentence, "body", "BODY_TOO_LARGE", size));
    }
    let subject = match subject {
        Field::Text(subject) if !is_blank(&subject) => subject,
        _ => return Err(blank("subject", "SUBJECT_EMPTY")),
    };
    if subject.len() > SUBJECT_BYTES_MAX {
        let sentence = "subject is too large";
        let size = (subject.len(), SUBJECT_BYTES_MAX);
        return Err(too_large(sentence, "subject", "SUBJECT_TOO_LARGE", size));
    }
    Ok((subject, body))
}

fn audience(fields: &Fields) -> Result<Audience, Box<Refusal>> {
    let everyone = match fields.get("broadcast") {
        Field::Absent | Field::Other(NULL) => false,
        Field::Other(BOOLEAN) => fields.is_true("broadcast"),
        other => return Err(wrong_type("broadcast", TRUE_OR_FALSE, name_of(&other))),
    };
    let tac = match fields.get("tac") {
        Field::Absent | Field::Other(NULL) => None,
        Field::Text(tac) if !tac.is_empty() => Some(tac),
        _ => return Err(tac_id_invalid()),
    };
    match (tac, everyone) {
        (Some(_), true) => Ok(Audience::TacAndEveryone),
        (Some(tac), false) => Ok(Audience::Tac(tac)),
        (None, true) => Ok(Audience::Everyone),
        (None, false) => nodes(fields).map(Audience::Nodes),
    }
}

/// The nodes named in `to`. A text names one node with each of its characters.
fn nodes(fields: &Fields) -> Result<Vec<String>, Box<Refusal>> {
    if let Some(items) = fields.items("to") {
        return items
            .into_iter()
            .map(|item| match item {
                Field::Text(node) => Ok(node),
                other => Err(wrong_type("to", TEXTS, name_of(&other))),
            })
            .collect();
    }
    match fields.get("to") {
        Field::Absent => Ok(Vec::new()),
        Field::Text(names) => Ok(names.chars().map(String::from).collect()),
        other => Err(wrong_type("to", TEXTS, name_of(&other))),
    }
}

fn priority(fields: &Fields) -> Result<String, Box<Refusal>> {
    match fields.get("priority") {
        Field::Absent => Ok(PRIORITY_DEFAULT.to_string()),
        Field::Text(text) if PRIORITIES.contains(&text.as_str()) => Ok(text),
        Field::Text(_) => {
            let text = format!("priority must be one of {}", PRIORITIES.join(", "));
            let details = json!({"field": "priority", "allowed": PRIORITIES});
            Err(never(text.clone(), "FIELD_VALUE_INVALID", text, details))
        }
        other => Err(wrong_type("priority", A_TEXT, name_of(&other))),
    }
}

fn optional_text(fields: &Fields, name: &str) -> Result<Option<String>, Box<Refusal>> {
    match fields.get(name) {
        Field::Absent | Field::Other(NULL) => Ok(None),
        Field::Text(text) => Ok(Some(text)),
        other => Err(wrong_type(name, A_TEXT, name_of(&other))),
    }
}

/// The name of the JSON type of a field.
fn name_of(field: &Field) -> &'static str {
    match field {
        Field::Absent => NULL,
        Field::Text(_) | Field::BrokenText => "string",
        Field::Other(name) => name,
    }
}

fn wrong_type(field: &str, wanted: Wanted, received: &str) -> Box<Refusal> {
    never(
        format!("{field} must be {}", wanted.0),
        "FIELD_TYPE_INVALID",
        format!("{field} must be {}; received {received}", wanted.1),
        json!({"field": field, "received": received}),
    )
}

fn not_utf8(field: &str) -> Box<Refusal> {
    never(
        format!("{field} is not valid UTF-8 text"),
        "FIELD_ENCODING_INVALID",
        format!(
            "{field} contains characters that cannot be encoded as UTF-8, such as an unpaired \
             surrogate"
        ),
        json!({"field": field}),
    )
}

fn blank(field: &str, code: &'static str) -> Box<Refusal> {
    never(
        format!("{field} is empty or whitespace only"),
        code,
        format!("{field} must contain at least one non-whitespace character"),
        json!({"field": field}),
    )
}

/// `size` is the size in bytes and the limit.
fn too_large(error: &str, field: &str, code: &'static str, size: (usize, usize)) -> Box<Refusal> {
    let (bytes, limit) = size;
    never(
        error.to_string(),
        code,
        format!("{field} is {bytes} UTF-8 bytes; the limit is {limit}"),
        json!({"field": field, "bytes": bytes, "limit": limit, "unit": UNIT}),
    )
}

/// The refusal of a tac that is not written as an id.
pub(crate) fn tac_id_invalid() -> Box<Refusal> {
    never(
        "tac must be a canonical UUID; a name is not a designation".to_string(),
        "TAC_ID_INVALID",
        "address a tac by its UUID, written lowercase with hyphens; look one up by name with \
         `tabc tac search`",
        json!({"field": "tac"}),
    )
}
