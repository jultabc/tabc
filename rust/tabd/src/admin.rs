//! What `tabd admin` may ask of a running server.

use crate::answer::Answer;
use crate::changes::{self, texts};
use crate::log;
use crate::routes::Server;
use tabc_core::fields::{Field, Fields};
use tabc_core::ledger::Writer;
use tabc_core::refusal::Stopped;

/// The field that names the action, and the one that names who asks.
pub const ACTION: &str = "action";
pub const BY: &str = "by";

const PURGE: &str = "purge";

/// What stands before the name of who asked, where the ledger notes it. No node id has a colon.
const LOCAL: &str = "local-admin:";

/// Takes a writer, the texts of the fields an action needs, in their order, and who asks as the
/// ledger notes it.
type Change = fn(&mut Writer, &[&str], &str) -> Result<String, Stopped>;

/// `needs`: the fields it cannot do without. `asks_first`: whether the one who asks has to confirm.
pub struct Action {
    pub name: &'static str,
    pub needs: &'static [&'static str],
    pub asks_first: bool,
    change: Change,
}

const ACTIONS: &[Action] = &[
    Action {
        name: "disable",
        needs: &["node"],
        asks_first: true,
        change: |ledger, said, by| ledger.disable_node(said[0], by),
    },
    Action {
        name: "enable",
        needs: &["node"],
        asks_first: false,
        change: |ledger, said, by| ledger.enable_node(said[0], by),
    },
    Action {
        name: PURGE,
        needs: &["node"],
        asks_first: true,
        change: |ledger, said, by| {
            let purged = ledger.purge_node(said[0], by)?;
            log::memberships_dropped(PURGE, said[0], purged.memberships_dropped);
            Ok(purged.sentence)
        },
    },
    Action {
        name: "rotate-key",
        needs: &["node", "pubkey", BY],
        asks_first: false,
        change: |ledger, said, by| ledger.rotate_key(said[0], said[1], by),
    },
    Action {
        name: "add-member",
        needs: &["tac", "node"],
        asks_first: false,
        change: |ledger, said, by| ledger.add_first_member(said[0], said[1], by),
    },
];

/// The action with this name.
pub fn action(name: &str) -> Option<&'static Action> {
    ACTIONS.iter().find(|action| action.name == name)
}

/// Takes one line; does what it asks for and returns the answer. What was done is noted in the
/// log.
pub fn answer(server: &Server, line: &[u8]) -> Answer {
    done(server, line).unwrap_or_else(|refused| refused)
}

fn done(server: &Server, line: &[u8]) -> Result<Answer, Answer> {
    let fields =
        Fields::read(line).map_err(|why| changes::not_done(&format!("the line is {why}")))?;
    let Field::Text(name) = fields.get(ACTION) else {
        return Err(changes::not_done("action is required"));
    };
    let Some(action) = action(&name) else {
        return Err(changes::not_done(&format!("unknown action: {name}")));
    };
    let said = action
        .needs
        .iter()
        .map(|field| Ok(texts(&fields, [field])?[0].take().unwrap_or_default()))
        .collect::<Result<Vec<String>, Answer>>()?;
    let said: Vec<&str> = said.iter().map(String::as_str).collect();
    let [by] = texts(&fields, [BY])?;
    let by = by.unwrap_or_default();
    if by.is_empty() && action.needs.contains(&BY) {
        return Err(changes::not_done("by is required"));
    }
    let noted = format!("{LOCAL}{}", log::said(&by));
    let mut ledger = Writer::open(&server.ledger)?;
    let answer = changes::answered((action.change)(&mut ledger, &said, &noted))?;
    let named: Vec<(&str, Option<&str>)> = action
        .needs
        .iter()
        .zip(&said)
        .filter(|(field, _)| **field != BY)
        .map(|(field, text)| (*field, Some(*text)))
        .collect();
    log::change(action.name, &noted, &named);
    Ok(answer)
}
