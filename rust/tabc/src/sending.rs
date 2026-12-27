//! `send`: storing a message, or asking whether it would be stored.

use crate::bus::{self, Bus, NotAsked};
use crate::ending::{Ending, Said, FAILED, REFUSED};
use crate::fields::{list, list_or_none, object, shown, shown_or, some, start, ID_SHOWN};
use crate::http::UNREACHED;
use crate::letter::make::{self, Wanted};
use crate::letter::view::line;
use crate::listing::full_id;
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::refusal::{code_line, explain};
use crate::{refusal, tac_lookup};
use serde_json::{json, Map, Value};
use std::fmt::Display;
use std::fs;
use tabc_core::random;
use tabc_core::system;
use tabc_core::text::strip;

/// The exit code of a check whose message would be refused.
const WOULD_BE_REFUSED: u8 = 3;

const NO_RECIPIENT: &str = "a recipient is required — --to <node>, --tac <tac>, or --broadcast";

pub fn send(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let id = match given.get("--id") {
        None => {
            random::uuid().map_err(|e| Ending::because(FAILED, format!("no random bytes: {e}")))?
        }
        Some(id) => full_id(id, out)?,
    };
    let wanted = Wanted {
        text: text(given)?,
        files: given.all("--file"),
        letter_file: given.get("--letter-file"),
        is_plain: given.has("--plain"),
    };
    let body = match make::body(wanted) {
        Ok(body) => body,
        Err(why) => return failed(out, FAILED, format!("failed: {}", line(&why))),
    };
    let is_check = given.has("--check");
    let tac = given.get("--tac").filter(|tac| !tac.is_empty());
    let to = recipients(&given.all("--to"));
    if to.is_empty() && tac.is_none() && !given.has("--broadcast") {
        return match is_check {
            true => failed(out, REFUSED, format!("check failed: {NO_RECIPIENT}")),
            false => failed(out, FAILED, NO_RECIPIENT),
        };
    }
    let bus = Bus::of(Some(given.text("--sender")), out)?;
    let tac = match tac.map(|tac| tac_lookup::id_of(&bus, tac)).transpose() {
        Err(not) if is_check => return unchecked(not, out),
        found => found?,
    };
    let mut fields = Map::from_iter([
        ("from".to_string(), json!(given.text("--sender"))),
        ("to".to_string(), json!(to)),
        ("subject".to_string(), json!(given.text("--subject"))),
        ("body".to_string(), json!(body)),
        ("priority".to_string(), json!(given.text("--priority"))),
        ("message_id".to_string(), json!(id)),
    ]);
    fields.extend(
        given
            .get("--re")
            .map(|id| ("reply_to".to_string(), json!(id))),
    );
    fields.extend(tac.map(|tac| ("tac".to_string(), json!(tac))));
    if given.has("--broadcast") {
        fields.insert("broadcast".to_string(), json!(true));
    }
    match is_check {
        true => check(&bus, fields, out),
        false => store(&bus, fields, &to, &id, out),
    }
}

fn failed(out: &mut Printed, code: u8, line: impl Display) -> Result<(), Ending> {
    out.line(line);
    Err(Ending::said(code))
}

/// The text that is given, from a file or as it is. The ends of lines of a file become `\n`.
fn text(given: &Given) -> Result<Option<String>, Ending> {
    let Some(path) = given.get("--body-file").filter(|path| !path.is_empty()) else {
        return Ok(given.get("--body").map(String::from));
    };
    let unreadable = |why: String| Ending::because(FAILED, make::unreadable(path, &why));
    let bytes = fs::read(path).map_err(|e| unreadable(system::why(&e)))?;
    let text = String::from_utf8(bytes).map_err(|_| unreadable("it is not UTF-8".to_string()))?;
    Ok(Some(text.replace("\r\n", "\n").replace('\r', "\n")))
}

/// The nodes in the values of `--to`, each once, in order. A value may hold several with commas.
fn recipients(values: &[&str]) -> Vec<String> {
    let mut nodes: Vec<String> = Vec::new();
    for node in values.iter().flat_map(|value| value.split(',')).map(strip) {
        if !node.is_empty() && !nodes.iter().any(|known| known == node) {
            nodes.push(node.to_string());
        }
    }
    nodes
}

/// Sends once. When no answer comes, it is not known whether the message is stored: its id is
/// printed, with which it can be sent again without being stored twice.
fn store(
    bus: &Bus,
    fields: Map<String, Value>,
    to: &[String],
    id: &str,
    out: &mut Printed,
) -> Result<(), Ending> {
    let answer = match bus.post("/send", fields) {
        Err(NotAsked::NoAnswer(e)) if e.kind != UNREACHED => {
            let why = format!(
                "no answer from tabd ({e}); unknown whether the message is stored. Send the same \
                 command again with --id {id}: it is not stored twice"
            );
            return Err(Ending::because(FAILED, why));
        }
        other => other?,
    };
    let body = &answer.body;
    if !answer.is_ok() {
        let ending = refusal::failed(body.get("error").unwrap_or(&Value::Null), out);
        explain(body, out)?;
        return Err(ending);
    }
    stored(body, to, out).map_err(|ending| {
        let why = match ending.said {
            Said::OfCommand(why) | Said::AsIs(why) => why,
            Said::Nothing => String::new(),
        };
        Ending::because(
            ending.code,
            format!("the message {id} is stored, but {why}"),
        )
    })
}

/// Prints what tabd stored.
fn stored(body: &Value, to: &[String], out: &mut Printed) -> Result<(), Ending> {
    out.line(format!("stored id={}", shown(body, "id")?));
    for line in stored_for(body.get("info").unwrap_or(&Value::Null), to)? {
        out.line(format!("  {line}"));
    }
    let pending = object(body, "pending")?.as_object();
    for (node, count) in pending.into_iter().flatten() {
        out.line(format!("  {node}: {} pending", python::text(count)));
    }
    Ok(())
}

/// Takes what tabd says it did, and the nodes asked for; returns the lines that tell it.
fn stored_for(info: &Value, to: &[String]) -> Result<Vec<String>, Ending> {
    if let Value::String(said) = info {
        return Ok(vec![format!("({said})")]);
    }
    if info.get("recipients").is_none() {
        let line = "⚠ cannot confirm delivery — the response carried no recipients";
        return Ok(vec![line.to_string()]);
    }
    let stored = list(info, "recipients")?.iter().map(python::text);
    let stored: Vec<String> = stored.collect();
    let mut lines = vec![format!(
        "stored for: {} ({})",
        stored.join(", "),
        stored.len()
    )];
    let missing: Vec<&str> = to
        .iter()
        .filter(|node| !stored.contains(node))
        .map(String::as_str)
        .collect();
    if !missing.is_empty() {
        lines.push(format!(
            "⚠ not delivered, unregistered: {} — check registration and resend",
            missing.join(", ")
        ));
    }
    Ok(lines)
}

/// Ends a check that got no answer.
fn unchecked(not: NotAsked, out: &mut Printed) -> Result<(), Ending> {
    match not {
        NotAsked::NoAnswer(e) => failed(out, FAILED, format!("check failed: {e}")),
        NotAsked::BadKey { kind, why } => {
            failed(out, FAILED, format!("check failed: {kind}: {why}"))
        }
        other => Err(other.into()),
    }
}

/// Asks whether the message would be stored. Nothing is sent.
fn check(bus: &Bus, fields: Map<String, Value>, out: &mut Printed) -> Result<(), Ending> {
    let answer = match bus.post("/send_check", fields) {
        Err(not) => return unchecked(not, out),
        Ok(answer) => answer,
    };
    let body = &answer.body;
    let why = python::text(answer.why());
    let http = format!("check failed: HTTP {}: {why}", answer.status);
    match (answer.status, body.get("would_send")) {
        _ if answer.has_no_path() => failed(
            out,
            REFUSED,
            "check failed: this tabd has no /send_check (older than 0.2.5); nothing was sent",
        ),
        (code, _) if bus::is_refusal(code) => failed(out, REFUSED, http),
        (bus::OK, Some(would)) if python::is_true(would) => {
            let nodes = list_or_none(body, "recipients")?.iter().map(python::text);
            let nodes: Vec<String> = nodes.collect();
            out.line(format!(
                "not blocked as of {} — recipients: {}",
                shown_or(body, "checked_at", "now"),
                nodes.join(", ")
            ));
            out.line("  checked at that moment only; the send itself can still be refused");
            Ok(())
        }
        (bus::OK, Some(_)) => {
            refused(body, out)?;
            Err(Ending::said(WOULD_BE_REFUSED))
        }
        _ => failed(out, FAILED, http),
    }
}

/// Prints why a message would be refused, with the messages that are in the way.
fn refused(answer: &Value, out: &mut Printed) -> Result<(), Ending> {
    out.line(format!(
        "would be refused: {}",
        shown_or(answer, "error", "None")
    ));
    if some(answer, "code").is_some() {
        out.line(format!("  {}", code_line(answer)?));
    }
    let details = answer.get("details").unwrap_or(&Value::Null);
    let messages = list_or_none(details, "messages")?;
    for message in messages {
        out.line(format!(
            "  {}  from {}  {}",
            start(&shown_or(message, "id", ""), ID_SHOWN),
            shown_or(message, "from", "None"),
            shown_or(message, "subject", "None")
        ));
    }
    if let Some(more) = some(details, "more") {
        out.line(format!("  … {} more", python::text(more)));
    }
    if !messages.is_empty() {
        out.line("  open them with: tabc open --node <you> --id <id>, then send");
    }
    Ok(())
}
