//! `dm`, `sent` and `ack`: the titles of a node's mail, and marking one.

use crate::bus::Bus;
use crate::ending::{Ending, FAILED};
use crate::fields::{list, need, short_id, shown, some};
use crate::letter::view::TRAILER;
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::reading::mark;
use crate::refusal::failed;
use serde_json::Value;
use tabc_core::message_id;

pub fn dm(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let (node, limit) = (given.text("--node"), given.text("--limit"));
    let answer = Bus::of(Some(node), out)?.get(&format!("/mailbox?node={node}&limit={limit}"))?;
    if !answer.is_ok() {
        return Err(failed(&answer.body, out));
    }
    let unread = list(&answer.body, "unread")?;
    if unread.is_empty() {
        out.line("dm is empty");
        return Ok(());
    }
    out.line(format!(
        "{} unread (ids shortened — a prefix is enough for --id):",
        unread.len()
    ));
    for (i, title) in unread.iter().enumerate() {
        out.line(format!(
            "  {}. [{}] {} (from {}, id={})",
            i + 1,
            shown(title, "state")?,
            shown(title, "subject")?,
            shown(title, "from")?,
            short_id(title, "message_id")?
        ));
    }
    Ok(())
}

/// The identifier `--id` names, in the form tabd keeps. What is wrong with it is printed.
pub fn full_id(id: &str, out: &mut Printed) -> Result<String, Ending> {
    message_id::canonical(id).ok_or_else(|| {
        out.line("failed: --id must be a full message UUID");
        Ending::said(FAILED)
    })
}

pub fn sent(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = given.text("--node");
    let mut target = format!("/sent?node={node}&limit={}", given.text("--limit"));
    let asked = given.get("--id").filter(|id| !id.is_empty());
    if let Some(id) = asked {
        let id = full_id(id, out)?;
        target += &format!("&id={id}");
    }
    let answer = Bus::of(Some(node), out)?.get(&target)?;
    if !answer.is_ok() {
        return Err(failed(&answer.body, out));
    }
    let messages = list(&answer.body, "messages")?;
    if messages.is_empty() {
        out.line("no sent messages");
    }
    for message in messages {
        let destination = match some(message, "tac_id") {
            Some(tac) => format!("tac {}", python::text(tac)),
            None => "dm".to_string(),
        };
        out.line(format!(
            "{} [{destination}] {} {}",
            shown(message, "id")?,
            shown(message, "accepted_at")?,
            shown(message, "subject")?
        ));
        for delivery in list(message, "deliveries")? {
            let state = shown(delivery, "state")?;
            out.line(format!("  {}: {state}", shown(delivery, "recipient_id")?));
        }
        if asked.is_some() {
            out.line(python::text(need(message, "body")?));
            out.line(TRAILER);
        }
    }
    Ok(())
}

pub fn ack(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = given.text("--node");
    let bus = Bus::of(Some(node), out)?;
    let answer = mark(&bus, node, given.text("--id"), given.text("--state"))?;
    if answer.is_done() {
        out.line("recorded");
        return Ok(());
    }
    let why = answer.body.get("msg").unwrap_or(&Value::Null);
    Err(failed(why, out))
}
