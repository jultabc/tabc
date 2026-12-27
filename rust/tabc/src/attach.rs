//! `attach`: heartbeats and new mail in a loop, for a terminal that stays open.

use crate::bus::{acting_node, Bus, NotAsked};
use crate::ending::{Ending, Said};
use crate::fields::list;
use crate::options::Given;
use crate::presence::heartbeat;
use crate::print::Printed;
use crate::reading::{titles, TITLE};
use std::thread;
use std::time::Duration;

pub const EVERY_MIN_SEC: u64 = 2;

/// How many messages one round takes.
const PULLED_AT_ONCE: usize = 20;

/// How a round ended.
#[derive(PartialEq)]
enum State {
    Well,
    /// tabd refused, with this status.
    Refused(u16),
    NoAnswer(String),
}

impl State {
    fn is_like(&self, other: &State) -> bool {
        std::mem::discriminant(self) == std::mem::discriminant(other)
    }
}

/// Goes on until it is stopped, or until something of this machine is missing or wrong.
pub fn attach(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = acting_node(given.get("--node"), out)?;
    let every: i64 = given.number("--every").unwrap_or_default();
    out.line(format!(
        "[attach] node={node} every={every}s — Ctrl-C to detach"
    ));
    out.write()?;
    let bus = Bus::of(Some(&node), out)?;
    let every = u64::try_from(every).unwrap_or_default().max(EVERY_MIN_SEC);
    let mut last = None;
    loop {
        let state = match round(&bus, out) {
            Ok(state) => state,
            Err(NotAsked::Ended(ending)) => State::NoAnswer(why(ending)?),
            Err(NotAsked::BadKey { why, .. }) => State::NoAnswer(why),
            Err(NotAsked::NoAnswer(e)) => State::NoAnswer(e.why),
            Err(not @ NotAsked::NoKey(_)) => return Err(not.into()),
        };
        if !last.as_ref().is_some_and(|last| state.is_like(last)) {
            changed(&state, last.is_none(), out);
        }
        out.write()?;
        last = Some(state);
        thread::sleep(Duration::from_secs(every));
    }
}

/// Why an answer could not be shown; an ending that says nothing ends the command.
fn why(ending: Ending) -> Result<String, Ending> {
    match ending.said {
        Said::Nothing => Err(ending),
        Said::OfCommand(why) | Said::AsIs(why) => Ok(why),
    }
}

/// Sends one heartbeat and prints the titles of what is new.
fn round(bus: &Bus, out: &mut Printed) -> Result<State, NotAsked> {
    let node = &bus.node;
    heartbeat(bus, node)?;
    let pulled = bus.get(&format!(
        "/pull?node={node}&limit={PULLED_AT_ONCE}&mode={TITLE}"
    ))?;
    if !pulled.is_ok() {
        return Ok(State::Refused(pulled.status));
    }
    let messages = list(&pulled.body, "messages")?;
    if !messages.is_empty() {
        out.line(titles(messages)?);
        out.line("  (full view: tabc pull --mode full --node X)");
    }
    Ok(State::Well)
}

/// Prints that rounds end in another way than before.
fn changed(state: &State, is_first: bool, out: &mut Printed) {
    match state {
        State::Well if is_first => {}
        State::Well => out.line("[attach] ✓ recovered — the server is responding"),
        State::Refused(status) => out.line(format!(
            "[attach] ⚠ refused, code={status} — check registration, node key, and clock. Mail may \
             not arrive."
        )),
        State::NoAnswer(why) => out.line(format!(
            "[attach] ⚠ connection error {why} — check the server"
        )),
    }
}
