//! `tac`: showing tacs and changing them.

use crate::bus::{Answer, Bus};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::fields::{list, list_or_none, object, shown, shown_or, some, start, TO_THE_MINUTE};
use crate::http::encoded;
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::refusal::failed;
use crate::tac_lookup::id_of;
use serde_json::{json, Map, Value};
use tabc_core::number::whole_number;
use tabc_core::text::{is_blank, lines, strip};

const QUERY_CHARS_MAX: usize = 500;
const FOUND_MOST: std::ops::RangeInclusive<i64> = 1..=200;

/// What the words after an action are.
#[derive(Clone, Copy, PartialEq)]
enum Word {
    /// The name of a new tac, or another text: sent as it is.
    AsIs,
    /// A tac that is there: its name is looked up.
    Tac,
}

/// An action that changes a tac: a request with the two words, the options and who does it.
struct Change {
    action: &'static str,
    path: &'static str,
    /// The field each word goes into.
    words: &'static [(&'static str, Word)],
    usage: &'static str,
}

const CHANGES: &[Change] = &[
    Change {
        action: "create",
        path: "/tac_create",
        words: &[("tac", Word::AsIs)],
        usage: "create <name> [--description X]",
    },
    Change {
        action: "add",
        path: "/tac_add",
        words: &[("tac", Word::Tac), ("node", Word::AsIs)],
        usage: "add <tac> <node>",
    },
    Change {
        action: "rm",
        path: "/tac_remove",
        words: &[("tac", Word::Tac), ("node", Word::AsIs)],
        usage: "rm <tac> <node>",
    },
    Change {
        action: "rename",
        path: "/tac_rename",
        words: &[("tac", Word::Tac), ("name", Word::AsIs)],
        usage: "rename <tac id> <new name>   (the identifier does not change)",
    },
    Change {
        action: "close",
        path: "/tac_close",
        words: &[("tac", Word::Tac)],
        usage: "close <tac> [--summary <text>]",
    },
    Change {
        action: "link",
        path: "/tac_link",
        words: &[("child", Word::Tac), ("parent", Word::Tac)],
        usage: "link <child> <parent>   (child continues from parent)",
    },
];

/// Every action, in the order the help lists them.
pub const ACTIONS: &[&str] = &[
    "create", "add", "rm", "rename", "ls", "show", "check", "close", "link", "search",
];

pub fn tac(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    match given.text("action") {
        "ls" => all(given, out),
        "show" => show(given, out),
        "check" => check(given, out),
        "search" => search(given, out),
        action => match CHANGES.iter().find(|change| change.action == action) {
            Some(change) => make(change, given, out),
            None => Err(Ending::because(
                REFUSED,
                format!("no such action: {action}"),
            )),
        },
    }
}

fn usage(text: &str, out: &mut Printed) -> Ending {
    out.line(format!("usage: tabc tac {text}"));
    Ending::said(FAILED)
}

/// Prints why, and the code of the refusal when it has one; returns the ending.
fn refused(why: &Value, answer: &Value, out: &mut Printed) -> Ending {
    let ending = failed(why, out);
    if let Some(code) = some(answer, "code") {
        let more = some(answer, "message").map(|text| format!(" · {}", python::text(text)));
        out.line(format!(
            "  code {}{}",
            python::text(code),
            more.unwrap_or_default()
        ));
    }
    ending
}

/// The error of an answer to a question; the whole body when it does not name one.
fn error(answer: &Answer) -> Option<&Value> {
    let named = some(&answer.body, "error");
    named.or((!answer.is_ok()).then_some(&answer.body))
}

/// Asks tabd; returns the body of the answer, or ends the command when that is an error.
fn asked(bus: &Bus, target: &str, out: &mut Printed) -> Result<Value, Ending> {
    let answer = bus.get(target)?;
    match error(&answer) {
        Some(why) => Err(failed(why, out)),
        None => Ok(answer.body),
    }
}

/// Sends a change and prints what tabd says of it.
fn make(change: &Change, given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let bus = Bus::of(given.get("--node"), out)?;
    let mut fields = Map::new();
    for ((field, word), place) in change.words.iter().zip(["tac", "member"]) {
        let value = match (word, given.text(place)) {
            (Word::Tac, tac) if !tac.is_empty() => id_of(&bus, tac)?,
            (_, value) => value.to_string(),
        };
        fields.insert(field.to_string(), json!(value));
    }
    if fields.values().any(|value| value == "") {
        return Err(usage(change.usage, out));
    }
    let filled = |name: &str| given.get(name).filter(|value| !value.is_empty());
    match change.action {
        "create" => {
            let label = filled("--description").or(given.get("--label"));
            fields.insert("label".to_string(), json!(label));
        }
        "close" => {
            fields.insert("summary".to_string(), json!(given.get("--summary")));
        }
        _ => {}
    }
    fields.insert("by".to_string(), json!(filled("--by").unwrap_or(&bus.node)));
    let answer = bus.post(change.path, fields)?;
    if answer.is_done() {
        out.line(shown_or(&answer.body, "msg", "None"));
        return Ok(());
    }
    let why = some(&answer.body, "msg").or(answer.body.get("error"));
    Err(refused(why.unwrap_or(&Value::Null), &answer.body, out))
}

fn all(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let answer = asked(&Bus::of(given.get("--node"), out)?, "/tacs", out)?;
    let tacs = list(&answer, "tacs")?;
    if tacs.is_empty() {
        out.line("no tacs — create one first: tabc tac create <name>");
    }
    for tac in tacs {
        let label = some(tac, "label").map(|label| format!(" ({})", python::text(label)));
        let id = shown(tac, "tac_id")?;
        let name = some(tac, "name").map(python::text);
        out.line(format!(
            "{:<20} {} members{}",
            name.as_ref().unwrap_or(&id),
            shown_or(tac, "member_count", "0"),
            label.unwrap_or_default()
        ));
        if name.is_some() {
            out.line(format!("{:<20} id {id}", ""));
        }
    }
    Ok(())
}

/// Lists the tacs whose name finds nothing.
fn check(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let answer = asked(&Bus::of(given.get("--node"), out)?, "/tac_check", out)?;
    let tacs = list(&answer, "mismatched")?;
    if tacs.is_empty() {
        out.line("every tac name resolves here");
        return Ok(());
    }
    out.line(format!(
        "{} tac(s) answer no lookup on this interpreter:",
        tacs.len()
    ));
    for tac in tacs {
        let (name, id) = (shown(tac, "name")?, shown(tac, "tac_id")?);
        out.line(format!("  {name}  id {id}"));
    }
    out.line("rename one of them to write the key again: tabc tac rename <id> <name>");
    Ok(())
}

fn search(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let bus = Bus::of(given.get("--node"), out)?;
    let tac = given.get("tac").filter(|tac| !tac.is_empty());
    let tac = tac.map(|tac| id_of(&bus, tac)).transpose()?;
    let query = given.get("--query").unwrap_or_default();
    if is_blank(query) || query.chars().count() > QUERY_CHARS_MAX {
        out.line(format!(
            "search requires --query with 1..{QUERY_CHARS_MAX} characters"
        ));
        return Err(Ending::said(REFUSED));
    }
    let limit = given.text("--limit");
    if !whole_number(limit).is_some_and(|limit| FOUND_MOST.contains(&limit)) {
        let (least, most) = (FOUND_MOST.start(), FOUND_MOST.end());
        out.line(format!("limit must be from {least} to {most}"));
        return Err(Ending::said(REFUSED));
    }
    let mut target = format!("/tac_search?q={}&limit={limit}", encoded(query));
    if let Some(tac) = tac {
        target += &format!("&tac={}", encoded(&tac));
    }
    let answer = asked(&bus, &target, out)?;
    let hits = list(&answer, "hits")?;
    out.line(format!("{} matches (read state unchanged)", hits.len()));
    for hit in hits {
        let text = |name: &str| some(hit, name).map_or(String::new(), python::text);
        out.line(format!(
            "[{}] {} {}: {}",
            shown(hit, "tac_id")?,
            shown(hit, "kind")?,
            text("id"),
            shown(hit, "subject")?
        ));
        out.line(text("body"));
    }
    Ok(())
}

/// Shows the members and the newest messages of one tac. With a node, tabd marks what it returned
/// as arrived, not as read.
fn show(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let Some(tac) = given.get("tac").filter(|tac| !tac.is_empty()) else {
        let text = "show <tac>   (add --node <you> to catch up your unread)";
        return Err(usage(text, out));
    };
    let bus = Bus::of(given.get("--node"), out)?;
    let tac = id_of(&bus, tac)?;
    let mut target = format!("/tac_messages?tac={tac}&limit={}", given.text("--limit"));
    if let Some(node) = given.get("--node") {
        target += &format!("&node={node}");
    }
    let answer = bus.get(&target)?;
    if let Some(why) = error(&answer) {
        return Err(refused(why, &answer.body, out));
    }
    let answer = answer.body;
    if answer.get("exists") == Some(&Value::Bool(false)) {
        out.line(format!("no such tac: {tac} (list them with: tabc tac ls)"));
        return Err(Ending::said(FAILED));
    }
    let messages = list(&answer, "messages")?;
    about(&answer, messages.len(), out)?;
    for message in messages {
        let time = shown_or(message, "accepted_at", "");
        out.line(format!(
            "  {} {}: {} [id={}]",
            start(&time, TO_THE_MINUTE),
            shown_or(message, "sender_id", "?"),
            shown_or(message, "subject", ""),
            shown_or(message, "id", "?")
        ));
        let body = some(message, "body").map_or(String::new(), python::text);
        for line in lines(strip(&body)) {
            out.line(format!("      {line}"));
        }
    }
    Ok(())
}

/// The lines above the messages of a tac.
fn about(answer: &Value, messages: usize, out: &mut Printed) -> Result<(), Ending> {
    let named = |tacs: &[Value]| {
        let names: Vec<String> = tacs.iter().map(python::text).collect();
        names.join(", ")
    };
    let id = shown_or(answer, "tac", "None");
    let (name, also) = match some(answer, "name") {
        Some(name) => (python::text(name), format!(" · id {id}")),
        None => (id, String::new()),
    };
    let members = match list(answer, "members")? {
        [] => "(no members)".to_string(),
        members => named(members),
    };
    let closed = some(answer, "closed_at").map(python::text);
    let state = closed.as_ref().map_or(String::new(), |time| {
        format!(" · 🔒 closed ({})", start(time, TO_THE_MINUTE))
    });
    out.line(format!(
        "[tac {name}]{also} members: {members} · {messages} messages, newest first{state}"
    ));
    if let Some(marked) = some(answer, "marked_read") {
        out.line(format!(
            "  caught up on {} returned messages (INJECTED, not READ); unreturned messages may \
             still block sending",
            python::text(marked)
        ));
    }
    if let (Some(_), Some(summary)) = (closed, some(answer, "close_summary")) {
        out.line(format!("  closing summary: {}", python::text(summary)));
    }
    let links = object(answer, "links")?;
    for (name, words) in [("parents", "continues from"), ("children", "continued by")] {
        match list_or_none(links, name)? {
            [] => {}
            tacs => out.line(format!("  {words}: {}", named(tacs))),
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_action_is_a_change_or_a_question() {
        let changes = CHANGES.iter().map(|change| change.action);
        let mut known: Vec<&str> = ["ls", "show", "check", "search"].into_iter().collect();
        known.extend(changes);
        known.sort();
        let mut listed = ACTIONS.to_vec();
        listed.sort();
        assert_eq!(listed, known);
    }
}
