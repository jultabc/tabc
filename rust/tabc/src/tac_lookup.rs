//! Finding the id of a tac by what a user typed: its id, or its name.

use crate::bus::{Bus, NotAsked};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::fields::{list_or_none, object, shown, some, start};
use crate::http::encoded;
use crate::python;
use serde_json::Value;
use tabc_core::message_id::canonical;
use tabc_core::say;
use tabc_core::text::{is_blank, python_repr, strip};

/// How many characters of a time are its date.
const TO_THE_DAY: usize = 10;

/// Returns the id to send. An id is taken as it is; a name is looked up and must be that of an
/// open tac. The id that a name stands for, and why there is none, go to standard error.
pub fn id_of(bus: &Bus, given: &str) -> Result<String, NotAsked> {
    let as_id = canonical(strip(given));
    if is_blank(given) || as_id.as_deref() == Some(given) {
        return Ok(given.to_string());
    }
    let answer = bus.get(&format!("/tac_lookup?name={}", encoded(given)))?;
    if answer.status == 404 {
        return Ok(given.to_string());
    }
    if !answer.is_ok() || some(&answer.body, "error").is_some() {
        let line = format!("failed: tac lookup: {}", python::text(answer.why()));
        return Err(Ending::line(FAILED, line).into());
    }
    let exact = object(&answer.body, "exact")?;
    if let (Value::Null, Some(id)) = (exact, as_id) {
        return Ok(id);
    }
    let is_closed = some(exact, "closed_at").is_some();
    let similar = list_or_none(&answer.body, "similar")?;
    let mut lines = Vec::new();
    if !exact.is_null() {
        let (name, id) = (shown(exact, "name")?, shown(exact, "tac_id")?);
        if !is_closed {
            say::problem(format_args!("tac {name} = {id}"));
            return Ok(id);
        }
        lines.push(format!(
            "tac {name} is closed; nothing was done. Use its identifier to read it:"
        ));
        lines.push(row(exact)?);
    } else {
        let more = match similar.is_empty() {
            true => " (list them with: tabc tac ls)",
            false => ". Similar names:",
        };
        let given = python_repr(given);
        lines.push(format!("no tac is named {given}; nothing was done{more}"));
    }
    for tac in similar {
        lines.push(row(tac)?);
    }
    lines.push("  code TAC_NAME_UNRESOLVED".to_string());
    Err(Ending::line(REFUSED, lines.join("\n")).into())
}

/// One tac in a list: name, id, and whether it is open.
fn row(tac: &Value) -> Result<String, Ending> {
    let state = match some(tac, "closed_at") {
        Some(closed) => format!("closed {}", start(&python::text(closed), TO_THE_DAY)),
        None => "open".to_string(),
    };
    let (name, id) = (shown(tac, "name")?, shown(tac, "tac_id")?);
    Ok(format!("  {name:<24} {id}  {state}"))
}
