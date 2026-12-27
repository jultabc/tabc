//! `read`, `open` and `pull`: showing bodies. A message is marked only when the reader took what
//! was printed of it.

use crate::bus::{Answer, Bus, NotAsked};
use crate::ending::{Ending, FAILED};
use crate::fields::{list, need, need_text, short_id, shown, some, start, ID_SHOWN};
use crate::http::{NO_JSON, NO_UTF_8};
use crate::letter::view::{render, TRAILER};
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::refusal::failed;
use crate::status::NOT_CLEAR;
use serde_json::{json, Map, Value};
use std::io;
use tabc_core::consts::TITLES_MOST;
use tabc_core::outlet::Outlet;
use tabc_core::say;
use tabc_core::states::{CLAIMED, INJECTED, READ, SETTLED};

/// How `pull` can show messages.
pub const TITLE: &str = "title";
pub const FULL: &str = "full";

/// The width of a line between messages.
const RULE_CHARS: usize = 60;

fn rule(mark: &str) -> String {
    mark.repeat(RULE_CHARS)
}

/// Standard output, and which message was last marked, for the line that says where it stopped.
struct Shown {
    outlet: Outlet,
    marked: Option<String>,
}

impl Shown {
    fn new() -> Result<Shown, Ending> {
        let outlet = Outlet::new(io::stdout())
            .map_err(|e| Ending::because(FAILED, format!("standard output cannot be used: {e}")))?;
        Ok(Shown {
            outlet,
            marked: None,
        })
    }

    /// Prints and waits until it is taken.
    fn give(&self, text: &str) -> Result<(), Ending> {
        self.outlet.give(&format!("{text}\n")).map_err(|why| {
            let until = match &self.marked {
                Some(id) => format!("marked up to {id}"),
                None => "nothing was marked".to_string(),
            };
            Ending::because(
                FAILED,
                format!("stopped, {why}; {until}, the rest stays unread and is shown again"),
            )
        })
    }
}

/// Asks tabd to record a state; returns the answer.
pub fn mark(bus: &Bus, node: &str, id: &str, state: &str) -> Result<Answer, NotAsked> {
    let fields = Map::from_iter([
        ("node".to_string(), json!(node)),
        ("message_id".to_string(), json!(id)),
        ("state".to_string(), json!(state)),
    ]);
    bus.post("/ack", fields)
}

/// Asks tabd for a message and its body; an unread one is then CLAIMED, and stays unread.
pub fn reopen(bus: &Bus, node: &str, id: &str) -> Result<Answer, NotAsked> {
    let fields = Map::from_iter([
        ("node".to_string(), json!(node)),
        ("message_id".to_string(), json!(id)),
    ]);
    bus.post("/reopen", fields)
}

/// What stands above a body.
fn head(message: &Value, id: &str) -> String {
    let from = some(message, "sender_id").or(message.get("from"));
    let mut head = format!("\n{}\nid      {id}\nfrom    ", rule("="));
    head += &from.map_or("None".to_string(), python::text);
    if let Some(parent) = message
        .get("reply_to")
        .filter(|parent| some(parent, "id").is_some())
    {
        let id = python::text(&parent["id"]);
        head += &format!("\nre      {}", start(&id, ID_SHOWN));
        if let Some(subject) = some(parent, "subject") {
            head += &format!(" {}", python::text(subject));
        }
    }
    head + "\n" + &rule("-")
}

/// A body with what stands below it.
fn body(message: &Value) -> Result<String, Ending> {
    if some(message, "body").is_none() {
        return Ok(format!("(no body)\n{}", rule("=")));
    }
    let id = some(message, "id").map_or(String::new(), python::text);
    let (text, is_letter) = render(need_text(message, "body")?, &id);
    let below = if is_letter {
        format!("\n{TRAILER}")
    } else {
        String::new()
    };
    Ok(format!("{text}\n{}{below}", rule("=")))
}

fn is_settled(message: &Value) -> bool {
    let state = message.get("state").and_then(Value::as_str);
    state.is_some_and(|state| SETTLED.contains(&state))
}

pub fn read(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = given.text("--node");
    let bus = Bus::of(Some(node), out)?;
    let listed = bus.get(&format!(
        "/mailbox?node={node}&limit={}",
        given.text("--limit")
    ))?;
    if !listed.is_ok() {
        return Err(failed(&listed.body, out));
    }
    let titles = list(&listed.body, "unread")?;
    if titles.is_empty() {
        out.line("no unread");
        return Ok(());
    }
    let mut shown = Shown::new()?;
    let mut read = 0;
    for title in titles {
        read += usize::from(read_one(&bus, node, title, &mut shown)?);
    }
    let left = bus.get(&format!("/mailbox?node={node}&limit={TITLES_MOST}"))?;
    let unread = left.body.get("unread").filter(|_| left.is_ok());
    let Some(unread) = unread.and_then(Value::as_array) else {
        let why = left
            .body
            .get("error")
            .map_or("None".to_string(), python::text);
        return shown.give(&format!(
            "\nread {read} · could not check how many remain (mailbox query failed: {why}) — \
             {NOT_CLEAR}"
        ));
    };
    let more = if unread.len() >= TITLES_MOST as usize {
        "+"
    } else {
        ""
    };
    let mut end = format!("\nread {read} · {}{more} still unread", unread.len());
    if !unread.is_empty() {
        end += "\n  (arrived during this run or beyond --limit — run read again to see them)";
    }
    shown.give(&end)
}

/// Shows one message and marks it; returns whether it is marked READ.
fn read_one(bus: &Bus, node: &str, title: &Value, shown: &mut Shown) -> Result<bool, Ending> {
    let id = need_text(title, "message_id")?;
    let short = start(id, ID_SHOWN);
    let not_open = |why: String| format!("  ⚠ {short}… could not open ({why})");
    let opened = match reopen(bus, node, id) {
        Err(NotAsked::NoAnswer(e)) if [NO_JSON, NO_UTF_8].contains(&e.kind) => {
            shown.give(&not_open(e.to_string()))?;
            return Ok(false);
        }
        other => other?,
    };
    let message = &opened.body;
    if !opened.is_ok() {
        shown.give(&not_open(python::text(opened.why())))?;
        return Ok(false);
    }
    if is_settled(message) {
        shown.give(&format!(
            "  {short}… already marked read elsewhere — skipped"
        ))?;
        return Ok(false);
    }
    let id = message.get("id").map_or(id.to_string(), python::text);
    shown.give(&format!("{}\n{}", head(message, &id), body(message)?))?;
    if message.get("state") == Some(&json!(CLAIMED)) {
        mark(bus, &bus.node, &id, INJECTED)?;
    }
    let marked = mark(bus, &bus.node, &id, READ)?;
    if marked.is_done() {
        shown.marked = Some(id);
        return Ok(true);
    }
    let why = marked
        .body
        .get("msg")
        .map_or("None".to_string(), python::text);
    shown.give(&format!(
        "  ⚠ read but could not mark READ ({why}) — it will appear again"
    ))?;
    Ok(false)
}

pub fn open(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let (node, asked) = (given.text("--node"), given.text("--id"));
    let bus = Bus::of(Some(node), out)?;
    let opened = reopen(&bus, node, asked)?;
    let message = &opened.body;
    if !opened.is_ok() {
        return Err(failed(opened.why(), out));
    }
    let id = shown(message, "id")?;
    let state = message.get("state").map_or(String::new(), python::text);
    let mut notes = String::new();
    if state == INJECTED {
        notes += "\n(reopened — not marked read)";
    }
    if is_settled(message) {
        let state = state.to_lowercase();
        notes += &format!("\n(already {state} — state unchanged)");
    }
    let shown = Shown::new()?;
    if given.has("--raw") {
        let raw = match some(message, "body") {
            Some(_) => need_text(message, "body")?,
            None => "",
        };
        say::problem(head(message, &id));
        shown.outlet.give(raw).map_err(|why| {
            Ending::because(FAILED, format!("stopped, {why}; {id} was not marked"))
        })?;
        say::problem(format_args!("{}\n{TRAILER}{notes}", rule("=")));
    } else {
        shown.give(&format!(
            "{}\n{}{notes}",
            head(message, &id),
            body(message)?
        ))?;
    }
    if !is_settled(message) {
        mark(&bus, &bus.node, &id, INJECTED)?;
    }
    Ok(())
}

pub fn pull(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let (node, limit, mode) = (
        given.text("--node"),
        given.text("--limit"),
        given.text("--mode"),
    );
    let bus = Bus::of(Some(node), out)?;
    let pulled = bus.get(&format!("/pull?node={node}&limit={limit}&mode={mode}"))?;
    if !pulled.is_ok() {
        return Err(failed(&pulled.body, out));
    }
    let messages = list(&pulled.body, "messages")?;
    if messages.is_empty() {
        out.line("nothing new");
        return Ok(());
    }
    let titles = titles(messages)?;
    if mode != FULL {
        out.line(titles);
        return Ok(());
    }
    let mut shown = Shown::new()?;
    shown.give(&titles)?;
    let mut failed = 0;
    for message in messages {
        failed += usize::from(!pull_one(&bus, message, &mut shown)?);
    }
    match failed {
        0 => Ok(()),
        failed => shown.give(&format!("[{failed} arrivals could not be recorded]")),
    }
}

/// The titles of messages that were pulled, one line for each below a line with their number.
pub fn titles(messages: &[Value]) -> Result<String, Ending> {
    let mut titles = vec![format!(
        "[{}] (ids shortened — a prefix is enough for --id)",
        messages.len()
    )];
    for (i, message) in messages.iter().enumerate() {
        let is_again = message.get("state") == Some(&json!(INJECTED));
        titles.push(format!(
            "  {}. [{}] {} (from {}, {}) id={}",
            i + 1,
            shown(message, "priority")?,
            shown(message, "subject")?,
            shown(message, "from")?,
            if is_again { "↺" } else { "●" },
            short_id(message, "id")?
        ));
    }
    Ok(titles.join("\n"))
}

/// Shows one message that was pulled; returns whether its arrival is recorded.
fn pull_one(bus: &Bus, message: &Value, shown: &mut Shown) -> Result<bool, Ending> {
    let id = need_text(message, "id")?;
    let part = |name: &str| need(message, name).map(python::text);
    shown.give(&format!(
        "\n{}\nid      {id}\nfrom    {}\nsubject {}\n{}\n{}\n{}\n{TRAILER}\n",
        rule("="),
        part("from")?,
        part("subject")?,
        rule("-"),
        part("body")?,
        rule("-"),
    ))?;
    let marked = mark(bus, &bus.node, id, INJECTED)?;
    if marked.is_done() {
        shown.marked = Some(id.to_string());
        return Ok(true);
    }
    shown.give(&format!(
        "  ⚠ could not record arrival: {}… — it may be redelivered after the lease expires",
        start(id, ID_SHOWN)
    ))?;
    Ok(false)
}
