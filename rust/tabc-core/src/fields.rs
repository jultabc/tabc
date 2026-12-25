//! The fields of a JSON object, each decoded only when it is asked for, and the refusals of a field
//! that holds another type than it must.

use crate::refusal::{never, Refusal};
use serde_json::error::Category;
use serde_json::json;
use serde_json::value::RawValue;
use std::collections::HashMap;
use std::fmt;

/// What a field holds.
#[derive(Debug, PartialEq)]
pub enum Field {
    Absent,
    Text(String),
    /// Text with a half of a surrogate pair, which UTF-8 cannot write.
    BrokenText,
    /// A value of another JSON type, by the name of that type.
    Other(&'static str),
}

impl Field {
    /// The name of the JSON type of the field; of one that is absent, that of null.
    pub(crate) fn type_name(&self) -> &'static str {
        match self {
            Field::Absent => NULL,
            Field::Text(_) | Field::BrokenText => "string",
            Field::Other(name) => name,
        }
    }
}

/// What a field must be: in the sentence of a refusal, and in its message.
pub(crate) type Wanted = (&'static str, &'static str);
pub(crate) const A_TEXT: Wanted = ("a string", "a JSON string");

pub const NULL: &str = "null";
pub const BOOLEAN: &str = "boolean";
const ARRAY: &str = "array";

/// The first byte of a JSON value that is not text, and the name of its type. Any other byte
/// starts a number.
const TYPES: &[(u8, &str)] = &[
    (b'n', NULL),
    (b't', BOOLEAN),
    (b'f', BOOLEAN),
    (b'[', ARRAY),
    (b'{', "object"),
];

/// The fields of one JSON object. Of a name that comes twice the last value counts.
#[derive(Debug, Default)]
pub struct Fields(HashMap<String, Box<RawValue>>);

/// Why bytes hold no fields.
#[derive(Debug, PartialEq)]
pub enum NoFields {
    NotJson,
    NotAnObject,
}

impl fmt::Display for NoFields {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            NoFields::NotJson => "not JSON text",
            NoFields::NotAnObject => "not a JSON object",
        })
    }
}

impl Fields {
    /// Takes the bytes of a JSON object in UTF-8.
    pub fn read(bytes: &[u8]) -> Result<Fields, NoFields> {
        let text = std::str::from_utf8(bytes).map_err(|_| NoFields::NotJson)?;
        serde_json::from_str(text)
            .map(Fields)
            .map_err(|e| match e.classify() {
                Category::Data => NoFields::NotAnObject,
                _ => NoFields::NotJson,
            })
    }

    pub fn get(&self, name: &str) -> Field {
        self.0
            .get(name)
            .map_or(Field::Absent, |raw| decoded(raw.get()))
    }

    /// The text of a field; `None` when it is absent or null. Refuses any other value.
    pub fn optional_text(&self, name: &str) -> Result<Option<String>, Box<Refusal>> {
        match self.get(name) {
            Field::Absent | Field::Other(NULL) => Ok(None),
            Field::Text(text) => Ok(Some(text)),
            Field::BrokenText => Err(not_utf8(name)),
            other => Err(wrong_type(name, A_TEXT, other.type_name())),
        }
    }

    /// The value of a field as it is written in JSON; "" when it is absent.
    pub fn written(&self, name: &str) -> &str {
        self.0.get(name).map_or("", |raw| raw.get())
    }

    /// Whether the field is `true`.
    pub fn is_true(&self, name: &str) -> bool {
        self.written(name) == "true"
    }

    /// The values of a field that is an array; `None` for any other field.
    pub fn items(&self, name: &str) -> Option<Vec<Field>> {
        let raw = self.0.get(name)?.get();
        let items: Vec<Box<RawValue>> = serde_json::from_str(raw).ok()?;
        Some(items.iter().map(|item| decoded(item.get())).collect())
    }
}

pub(crate) fn wrong_type(field: &str, wanted: Wanted, received: &str) -> Box<Refusal> {
    never(
        format!("{field} must be {}", wanted.0),
        "FIELD_TYPE_INVALID",
        format!("{field} must be {}; received {received}", wanted.1),
        json!({"field": field, "received": received}),
    )
}

pub(crate) fn not_utf8(field: &str) -> Box<Refusal> {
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

/// Takes one JSON value as it is written.
fn decoded(raw: &str) -> Field {
    let first = raw.as_bytes()[0];
    if first == b'"' {
        return serde_json::from_str(raw).map_or(Field::BrokenText, Field::Text);
    }
    let name = TYPES.iter().find(|(byte, _)| *byte == first);
    Field::Other(name.map_or("number", |(_, name)| name))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_field_is_decoded_alone() {
        let fields = Fields::read(
            br#"{"a": "x\n", "b": "\ud83d", "c": 1e999, "d": null, "e": [1, "y"], "a": "z", "t": true}"#,
        )
        .unwrap();
        for (name, want) in [
            ("a", Field::Text("z".to_string())),
            ("b", Field::BrokenText),
            ("c", Field::Other("number")),
            ("d", Field::Other(NULL)),
            ("e", Field::Other(ARRAY)),
            ("t", Field::Other(BOOLEAN)),
            ("x", Field::Absent),
        ] {
            assert_eq!(fields.get(name), want, "{name}");
        }
        assert!(fields.is_true("t") && !fields.is_true("c") && !fields.is_true("x"));
        let items = [Field::Other("number"), Field::Text("y".to_string())];
        assert_eq!(fields.items("e").unwrap(), items);
        assert_eq!(fields.items("a"), None);
        assert_eq!((fields.written("c"), fields.written("x")), ("1e999", ""));
    }

    #[test]
    fn other_bytes_hold_none() {
        for (bytes, want) in [
            (&b"[1]"[..], NoFields::NotAnObject),
            (b"5", NoFields::NotAnObject),
            (b"", NoFields::NotJson),
            (b"{", NoFields::NotJson),
            (b"{\"a\": NaN}", NoFields::NotJson),
            (b"{\"a\": \"\xff\"}", NoFields::NotJson),
        ] {
            assert_eq!(Fields::read(bytes).unwrap_err(), want);
        }
    }
}
