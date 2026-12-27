//! `status`: how much unread mail a node has, and what it blocks.

use crate::bus::{self, Bus, NotAsked};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::fields::{list_or_none, object, short_id, shown, shown_or, some};
use crate::http::{NoAnswer, NO_OBJECT};
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use serde_json::{json, Value};
use std::path::PathBuf;
use tabc_core::states::{INJECTED, UNOPENED, UNREAD};
use tabc_core::text::is_blank;
use tabc_core::wake_marker::{self, Marker};

/// Added to the query to be told where the wake marker stands.
pub const LEAN: &str = "&lean=1";

/// Said when the number of unread messages could not be learned.
pub const NOT_CLEAR: &str = "do not assume the inbox is clear";

/// Why there is no count: asking again gives the same, or may work.
pub struct NoCount {
    pub again: bool,
    pub why: String,
}

impl NoCount {
    fn refused(why: impl Into<String>) -> NoCount {
        let why = why.into();
        NoCount { again: false, why }
    }

    fn failed(why: impl Into<String>) -> NoCount {
        let why = why.into();
        NoCount { again: true, why }
    }

    fn code(&self) -> u8 {
        match self.again {
            true => FAILED,
            false => REFUSED,
        }
    }
}

pub fn status(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let bus = Bus::of(given.get("--node"), out)?;
    if given.has("--lean") {
        return lean(&bus, out);
    }
    match count(&bus, "")? {
        Ok((answer, unopened)) => lines(&answer, unopened, out),
        Err(no) => {
            let why = &no.why;
            out.line(format!("status failed: {why} — {NOT_CLEAR}"));
            Err(Ending::said(no.code()))
        }
    }
}

fn malformed() -> NoCount {
    NoCount::failed("malformed /status answer")
}

/// Asks for the counts of the node; returns the answer and how many messages are not opened.
pub fn count(bus: &Bus, more: &str) -> Result<Result<(Value, u64), NoCount>, Ending> {
    let answer = match bus.get(&format!("/status?node={}{more}", bus.node)) {
        Ok(answer) => answer,
        Err(NotAsked::Ended(ending)) => return Err(ending),
        Err(NotAsked::NoKey(why)) => return Ok(Err(NoCount::refused(why))),
        Err(NotAsked::BadKey { kind, .. }) => {
            return Ok(Err(NoCount::failed(format!("no answer ({kind})"))))
        }
        Err(NotAsked::NoAnswer(e)) if e.kind == NO_OBJECT => return Ok(Err(malformed())),
        Err(NotAsked::NoAnswer(e)) => {
            return Ok(Err(NoCount::failed(format!("no answer ({})", e.kind))))
        }
    };
    Ok(match answer.status {
        _ if answer.has_no_path() => Err(NoCount::refused(
            "this tabd has no /status (older than 0.2.5)",
        )),
        code if bus::is_refusal(code) => Err(NoCount::refused(format!("HTTP {code}"))),
        bus::OK => match unopened(&answer.body) {
            Some(unopened) => Ok((answer.body, unopened)),
            None => Err(malformed()),
        },
        code => Err(NoCount::failed(format!("HTTP {code}"))),
    })
}

/// How many messages are not opened; `None` unless the answer has the count of every unread state.
fn unopened(answer: &Value) -> Option<u64> {
    let counts = answer.get("by_state")?;
    let count = |state: &&str| counts.get(state)?.as_u64();
    UNREAD.iter().map(count).collect::<Option<Vec<u64>>>()?;
    UNOPENED.iter().map(count).sum()
}

/// The file that tabd writes for the node while it waits.
pub fn marker_path(bus: &Bus) -> Result<PathBuf, NoAnswer> {
    let dir = wake_marker::port_dir(&bus.state_dir, bus.address()?.port);
    Ok(dir.join(wake_marker::file_name(&bus.node)))
}

/// Prints one JSON line for a program: where the wake marker is and what it held at this count.
fn lean(bus: &Bus, out: &mut Printed) -> Result<(), Ending> {
    let found = count(bus, LEAN)?.and_then(|(answer, _)| {
        let marker = marker(&answer).ok_or(NoCount::refused("no lean field"))?;
        let no_port = |_| NoCount::refused("no port in the daemon URL");
        Ok((marker, marker_path(bus).map_err(no_port)?))
    });
    match found {
        Ok((Marker { boot, seq, unread }, path)) => {
            out.line(python::json_line(&[
                ("status", json!("ok")),
                ("marker", json!(path.to_string_lossy())),
                ("boot", json!(boot)),
                ("seq", json!(seq)),
                ("unread", json!(unread)),
            ]));
            Ok(())
        }
        Err(no) => {
            let status = if no.again { "failed" } else { "refused" };
            let fields = [("status", json!(status)), ("reason", json!(no.why))];
            out.line(python::json_line(&fields));
            Err(Ending::said(no.code()))
        }
    }
}

/// Takes an answer; returns the count it says the wake marker holds, or `None` when it says none or
/// a part of it is not what it should be.
pub fn marker(answer: &Value) -> Option<Marker> {
    let lean = answer.get("lean")?;
    let boot = lean.get("boot")?.as_str()?;
    let is_word = !boot.is_empty() && !boot.chars().any(|c| is_blank(c.encode_utf8(&mut [0; 4])));
    let number = |name: &str| lean.get(name)?.as_u64();
    is_word.then_some(Marker {
        boot: boot.to_string(),
        seq: number("seq")?,
        unread: number("unread")?,
    })
}

/// Prints an answer for a reader.
fn lines(answer: &Value, unopened: u64, out: &mut Printed) -> Result<(), Ending> {
    let states = object(answer, "by_state")?;
    let kinds = object(answer, "by_kind")?;
    let or_none = |value: &Value, name: &str| shown_or(value, name, "None");
    out.line(format!(
        "inbox {} as of {}",
        or_none(answer, "node"),
        or_none(answer, "checked_at")
    ));
    out.line(format!(
        "  unread {}: not opened {unopened} · opened, not marked READ {}",
        shown_or(answer, "unread", "0"),
        shown_or(states, INJECTED, "0")
    ));
    out.line(format!(
        "  by kind: dm {} · tac {} · broadcast {}",
        shown_or(kinds, "dm", "0"),
        shown_or(kinds, "tac", "0"),
        shown_or(kinds, "broadcast", "0")
    ));
    let oldest = object(answer, "oldest")?;
    for (name, label) in [
        ("unopened", "oldest not opened"),
        ("opened_not_read", "oldest opened, not READ"),
    ] {
        let message = object(oldest, name)?;
        if message.is_null() {
            continue;
        }
        let place = match some(message, "tac") {
            Some(tac) => {
                let name = some(message, "tac_name").unwrap_or(tac);
                format!("  tac {}", python::text(name))
            }
            None => String::new(),
        };
        out.line(format!(
            "  {label}: {}  from {}  {}  id={}{place}",
            or_none(message, "accepted_at"),
            or_none(message, "from"),
            or_none(message, "subject"),
            short_id(message, "id")?
        ));
    }
    blocked(object(answer, "blocking")?, out)?;
    for (is_so, line) in [
        (some(kinds, "broadcast"), "  broadcasts never block a send"),
        (
            some(answer, "program"),
            "  program node: DMs never block its sends",
        ),
        (
            some(oldest, "unopened"),
            "  open with: tabc open --node <you> --id <id>",
        ),
    ] {
        if is_so.is_some() {
            out.line(line);
        }
    }
    out.line("  as of that moment only; mail can arrive or be opened right after");
    Ok(())
}

/// Prints which sends the unread mail blocks.
fn blocked(blocking: &Value, out: &mut Printed) -> Result<(), Ending> {
    let mut targets = Vec::new();
    for node in list_or_none(blocking, "dm")? {
        let unread = shown(node, "unread")?;
        targets.push(format!("dm to {} ({unread})", shown(node, "node")?));
    }
    let mut closed = Vec::new();
    for tac in list_or_none(blocking, "tac")? {
        let name = match some(tac, "name") {
            Some(name) => python::text(name),
            None => shown(tac, "tac")?,
        };
        let tac_and_count = format!("{name} ({})", shown(tac, "unread")?);
        match some(tac, "closed") {
            Some(_) => closed.push(tac_and_count),
            None => targets.push(format!("tac {tac_and_count}")),
        }
    }
    out.line(match targets.is_empty() {
        true => "  no send is blocked by unread mail".to_string(),
        false => format!(
            "  a send is refused until these are opened: {}",
            targets.join(" · ")
        ),
    });
    if !closed.is_empty() {
        out.line(format!(
            "  unread in closed tacs (a closed tac refuses sends anyway): {}",
            closed.join(" · ")
        ));
    }
    Ok(())
}
