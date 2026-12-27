//! `beat`, `who` and `snooze`: which nodes are there, and quiet for one.

use crate::bus::{Answer, Bus, NotAsked};
use crate::ending::{Ending, FAILED};
use crate::fields::{list, need_text, shown_or, some, start, TO_THE_MINUTE};
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::refusal::failed;
use serde_json::{json, Map, Value};
use tabc_core::number::whole_number;
use tabc_core::text::strip;

const SECONDS_PER_MINUTE: i64 = 60;
const MINUTES_PER_HOUR: f64 = 60.0;

/// The words that end quiet.
const CLEARS: [&str; 3] = ["off", "0", ""];

/// Tells tabd that the node is there; returns the answer.
pub fn heartbeat(bus: &Bus, node: &str) -> Result<Answer, NotAsked> {
    bus.post("/beat", Map::from_iter([("node".to_string(), json!(node))]))
}

pub fn beat(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = given.text("--node");
    let answer = heartbeat(&Bus::of(Some(node), out)?, node)?;
    out.line(python::text(
        some(&answer.body, "msg").unwrap_or(&answer.body),
    ));
    match answer.is_done() {
        true => Ok(()),
        false => Err(Ending::said(FAILED)),
    }
}

pub fn who(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let answer = Bus::of(given.get("--node"), out)?.get("/who")?;
    if !answer.is_ok() || answer.body.get("nodes").is_none() {
        return Err(failed(answer.why(), out));
    }
    for node in list(&answer.body, "nodes")? {
        let name = need_text(node, "node_id")?;
        let mut line = format!("{name:<10} {} pending", shown_or(node, "pending", "0"));
        if some(node, "mailbox_opened_at").is_some() {
            let opened = need_text(node, "mailbox_opened_at")?;
            line += &format!(" · mailbox {}", start(opened, TO_THE_MINUTE));
        }
        out.line(line);
    }
    Ok(())
}

pub fn snooze(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = given.text("--node");
    let mut fields = Map::from_iter([("node".to_string(), json!(node))]);
    if let Some(asked) = given.get("duration") {
        let minutes = minutes(asked).ok_or_else(|| {
            let why = format!("{asked:?} is no duration; write 30m, 1h, 90 (minutes) or off");
            Ending::because(FAILED, why)
        })?;
        fields.insert("minutes".to_string(), json!(minutes));
    }
    let answer = Bus::of(Some(node), out)?.post("/snooze", fields)?;
    if !answer.is_ok() {
        let why = answer.body.get("error").unwrap_or(&Value::Null);
        return Err(failed(why, out));
    }
    let left = some(&answer.body, "remain_sec").map_or(Some(0), Value::as_i64);
    let left = left.ok_or_else(|| Ending::because(FAILED, "tabd did not say how long is left"))?;
    match left > 0 {
        true => out.line(format!(
            "snoozed — {node}, {} minutes left (absolutely silent, broadcasts included; mail still \
             arrives)",
            left / SECONDS_PER_MINUTE
        )),
        false => out.line(format!("snooze cleared — {node} (notifications on)")),
    }
    Ok(())
}

/// Takes a duration as it is typed; returns its whole minutes, 0 when it ends quiet.
fn minutes(asked: &str) -> Option<i64> {
    let asked = strip(asked).to_lowercase();
    if CLEARS.contains(&asked.as_str()) {
        return Some(0);
    }
    if let Some(hours) = asked.strip_suffix('h') {
        let hours: f64 = strip(hours).parse().ok()?;
        return hours
            .is_finite()
            .then_some((hours * MINUTES_PER_HOUR) as i64);
    }
    whole_number(strip(asked.strip_suffix('m').unwrap_or(&asked)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_duration_is_minutes() {
        for (asked, want) in [
            (" OFF ", Some(0)),
            ("", Some(0)),
            ("0h", Some(0)),
            ("90", Some(90)),
            ("30m", Some(30)),
            ("1.5H", Some(90)),
            (".5h", Some(30)),
            ("-5", Some(-5)),
            ("1.5m", None),
            ("h", None),
            ("nanh", None),
            ("infh", None),
            ("1d", None),
        ] {
            assert_eq!(minutes(asked), want, "{asked:?}");
        }
    }
}
