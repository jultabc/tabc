//! Reading the fields of an answer. A field that is missing or of another kind than the command
//! needs ends the command; it is never guessed.

use crate::ending::{Ending, FAILED};
use crate::python;
use serde_json::Value;

/// How many characters of a message id a listing shows. Any prefix of an id finds it.
pub const ID_SHOWN: usize = 18;

/// How many characters of a time are its date, hour and minute.
pub const TO_THE_MINUTE: usize = 16;

fn unusable(name: &str) -> Ending {
    let why = format!(
        "the answer of tabd has no usable \"{name}\"; see that tabd and tabc are of one release"
    );
    Ending::because(FAILED, why)
}

/// The field, which must be there.
pub fn need<'a>(value: &'a Value, name: &str) -> Result<&'a Value, Ending> {
    value.get(name).ok_or_else(|| unusable(name))
}

/// The field as it is printed; it must be there.
pub fn shown(value: &Value, name: &str) -> Result<String, Ending> {
    need(value, name).map(python::text)
}

/// The field as it is printed, or `missing` when it is not there.
pub fn shown_or(value: &Value, name: &str, missing: &str) -> String {
    value.get(name).map_or(missing.to_string(), python::text)
}

/// The field, unless it is not there or Python would count it as false.
pub fn some<'a>(value: &'a Value, name: &str) -> Option<&'a Value> {
    value.get(name).filter(|value| python::is_true(value))
}

/// The field, which must be a text.
pub fn need_text<'a>(value: &'a Value, name: &str) -> Result<&'a str, Ending> {
    need(value, name)?.as_str().ok_or_else(|| unusable(name))
}

/// The field, which must be a whole number of 0 or more when it is there; `missing` when it is not.
pub fn whole_or(value: &Value, name: &str, missing: u64) -> Result<u64, Ending> {
    let whole = |field: &Value| field.as_u64().ok_or_else(|| unusable(name));
    value.get(name).map_or(Ok(missing), whole)
}

/// The start of the field that a listing shows of an id.
pub fn short_id<'a>(value: &'a Value, name: &str) -> Result<&'a str, Ending> {
    need_text(value, name).map(|id| start(id, ID_SHOWN))
}

/// The items of the field, which must be a list.
pub fn list<'a>(value: &'a Value, name: &str) -> Result<&'a [Value], Ending> {
    let items = need(value, name)?
        .as_array()
        .ok_or_else(|| unusable(name))?;
    Ok(items)
}

/// The items of the field; none when it is not there or null.
pub fn list_or_none<'a>(value: &'a Value, name: &str) -> Result<&'a [Value], Ending> {
    match some(value, name) {
        Some(_) => list(value, name),
        None => Ok(&[]),
    }
}

/// The field, which must be an object when it is there; `Null` when it is not.
pub fn object<'a>(value: &'a Value, name: &str) -> Result<&'a Value, Ending> {
    match some(value, name) {
        Some(found) if found.is_object() => Ok(found),
        Some(_) => Err(unusable(name)),
        None => Ok(&Value::Null),
    }
}

/// The first `most` characters of a text.
pub fn start(text: &str, most: usize) -> &str {
    let end = text.char_indices().nth(most);
    end.map_or(text, |(end, _)| &text[..end])
}
