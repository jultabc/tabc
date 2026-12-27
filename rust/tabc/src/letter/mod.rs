//! Letters: message bodies that are JSON in the form `tabc.letter.v1`.

mod json;
pub mod make;
mod mime;
pub mod rules;
pub mod view;

use serde_json::Value;
use tabc_core::letter::BODY_BYTES_MAX;

/// The start of every `format` that names a letter, and the form read here.
const RESERVED: &str = "tabc.letter.";
const V1: &str = "tabc.letter.v1";

const MAX_DEPTH: usize = 16;

/// What a body is.
#[derive(Debug, PartialEq)]
pub enum Judged {
    /// No letter: a text.
    Plain,
    V1(Value),
    /// A letter of another form; its `format`.
    Unknown(String),
    /// Named a letter, and against the rules; the first one it breaks.
    Broken(String),
}

impl Judged {
    /// The word for it in a message.
    pub fn kind(&self) -> &'static str {
        match self {
            Judged::Plain => "plain",
            Judged::V1(_) => "v1",
            Judged::Unknown(_) => "unknown",
            Judged::Broken(_) => "format-error",
        }
    }
}

/// Takes a body and tells what it is.
pub fn judge(body: &str) -> Judged {
    let (formats, _) = json::outline(body);
    if !formats.iter().any(|format| format.starts_with(RESERVED)) {
        return Judged::Plain;
    }
    let letter = match parse(body) {
        Ok(letter) => letter,
        Err(why) => return Judged::Broken(why),
    };
    match letter.get("format").and_then(Value::as_str) {
        Some(V1) => match rules::problem(&letter) {
            None => Judged::V1(letter),
            Some(why) => Judged::Broken(why),
        },
        other => Judged::Unknown(other.unwrap_or_default().to_string()),
    }
}

/// Takes the text of a letter; returns its object, or the first limit it breaks.
fn parse(text: &str) -> Result<Value, String> {
    let start = text.trim_start_matches(json::BLANKS);
    if text.len() > BODY_BYTES_MAX {
        return Err("body too large".to_string());
    }
    if !start.starts_with('{') {
        return Err("top is not an object".to_string());
    }
    if json::outline(text).1 > MAX_DEPTH {
        return Err("too deep".to_string());
    }
    json::parse(text)
}
