//! `thread`: an outline of one thread, with times in the zone of this machine.

use crate::bus::{self, Bus, NotAsked};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::fields::{
    list, list_or_none, need, object, short_id, shown, shown_or, some, start, whole_or,
    TO_THE_MINUTE,
};
use crate::http::encoded;
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::refusal::explain;
use serde_json::Value;
use std::ffi::CStr;
use std::mem::MaybeUninit;
use tabc_core::expiry::moment;

/// What stands before a line for each step down from the first message.
const STEP: &str = "  ";

pub fn thread(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let bus = Bus::of(given.get("--node"), out)?;
    let id = given.text("id");
    let mut target = format!(
        "/thread?node={}&id={}&limit={}",
        encoded(&bus.node),
        encoded(id),
        given.text("--limit")
    );
    if let Some(after) = given.get("--after").filter(|after| !after.is_empty()) {
        target += &format!("&after={}", encoded(after));
    }
    let answer = match bus.get(&target) {
        Ok(answer) => answer,
        Err(NotAsked::NoAnswer(e)) => return failed(out, FAILED, e),
        Err(other) => return Err(other.into()),
    };
    let body = &answer.body;
    let why = python::text(answer.why());
    match answer.status {
        _ if answer.has_no_path() => {
            failed(out, REFUSED, "this tabd has no /thread (older than 0.2.5)")
        }
        code if code == 404 || bus::is_refusal(code) => {
            out.line(format!("thread failed: {why}"));
            explain(body, out)?;
            Err(Ending::said(REFUSED))
        }
        bus::OK if body.get("messages").is_some() => {
            for message in list(body, "messages")? {
                out.line(message_line(message)?);
            }
            if some(body, "more").is_some() {
                if let Some(next) = some(body, "next_after") {
                    out.line(format!(
                        "… more after this page ({} shown here, {} in the thread). next: tabc \
                         thread --node {} --after {} {id}",
                        shown_or(body, "returned", "None"),
                        shown_or(body, "total", "None"),
                        bus.node,
                        python::text(next)
                    ));
                }
            }
            Ok(())
        }
        status => failed(out, FAILED, format!("HTTP {status}: {why}")),
    }
}

fn failed(out: &mut Printed, code: u8, why: impl std::fmt::Display) -> Result<(), Ending> {
    out.line(format!("thread failed: {why}"));
    Err(Ending::said(code))
}

/// One message of a thread: time, sender, recipients, subject and id.
fn message_line(message: &Value) -> Result<String, Ending> {
    let to = object(message, "to")?;
    let to = match (some(to, "tac"), some(to, "broadcast")) {
        (Some(tac), _) => format!("tac {}", python::text(tac)),
        (None, Some(_)) => "broadcast".to_string(),
        (None, None) => {
            let nodes = list_or_none(to, "nodes")?.iter();
            let nodes: Vec<String> = nodes.map(python::text).collect();
            match nodes.is_empty() {
                true => "-".to_string(),
                false => nodes.join(","),
            }
        }
    };
    let mark = if some(message, "parent_hidden").is_some() {
        "(re: not visible) ".to_string()
    } else if some(message, "parent_elsewhere").is_some() {
        format!("(re: {} on another page) ", short_id(message, "reply_to")?)
    } else {
        String::new()
    };
    let time = Some(need(message, "accepted_at")?).filter(|time| python::is_true(time));
    let time = time.map_or(String::new(), python::text);
    let depth = whole_or(message, "depth", 0)?;
    Ok(format!(
        "{}{} {} → {to} · {mark}{} · {}",
        STEP.repeat(depth as usize),
        local_minute(&time),
        shown(message, "sender_id")?,
        shown(message, "subject")?,
        short_id(message, "id")?
    ))
}

/// Takes a time as the ledger writes it; returns it to the minute in the zone of this machine,
/// with the name of the zone. A time without a zone is in UTC; of any other text its start.
fn local_minute(time: &str) -> String {
    let seconds = moment(time).or_else(|| moment(&format!("{time}Z")));
    let local = seconds.and_then(local);
    local.unwrap_or_else(|| start(time, TO_THE_MINUTE).to_string())
}

/// Takes seconds since 1970; returns `YYYY-MM-DD HH:MM` and the zone, both of this machine.
fn local(seconds: i64) -> Option<String> {
    let mut parts = MaybeUninit::<libc::tm>::uninit();
    // SAFETY: both pointers lead to values of their types that live through the call; the parts
    // are read only when the call says it filled them.
    let parts = unsafe {
        (!libc::localtime_r(&seconds, parts.as_mut_ptr()).is_null()).then(|| parts.assume_init())?
    };
    // SAFETY: the zone of filled parts is a text that ends with 0 and stays.
    let zone = unsafe { CStr::from_ptr(parts.tm_zone) }.to_string_lossy();
    Some(format!(
        "{:04}-{:02}-{:02} {:02}:{:02} {zone}",
        parts.tm_year + 1900,
        parts.tm_mon + 1,
        parts.tm_mday,
        parts.tm_hour,
        parts.tm_min
    ))
}
