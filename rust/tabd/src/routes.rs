//! What each method and path does.

use crate::answer::Answer;
use crate::doorbell::Doorbell;
use crate::gate;
use crate::log;
use crate::reads;
use crate::receive;
use crate::registering;
use crate::request::Request;
use crate::send;
use crate::tac_changes;
use crate::tacs;
use crate::wake::Wake;
use serde_json::json;
use std::sync::Arc;
use tabc_core::error::CoreError;
use tabc_core::ledger::{Ledger, Place};

/// What every request of this server shares. `loopback` says whether the server's own address
/// is reachable from this machine only.
pub struct Server {
    pub ledger: Place,
    pub loopback: bool,
    pub doorbell: Doorbell,
    pub wake: Arc<Wake>,
}

/// Takes the server, a request and the node it acts as.
type Handler = fn(&Server, &Request, &str) -> Result<Answer, Answer>;

/// The paths that need a signature.
const SIGNED: &[(&str, &str, Handler)] = &[
    ("GET", "/status", reads::status),
    ("GET", "/sent", reads::sent),
    ("GET", "/thread", reads::thread),
    ("GET", "/who", reads::who),
    ("GET", "/pull", receive::pull),
    ("GET", "/mailbox", receive::mailbox),
    ("GET", "/tacs", tacs::list),
    ("GET", "/tac_check", tacs::check),
    ("GET", "/tac_lookup", tacs::lookup),
    ("GET", "/tac_search", tacs::search),
    ("GET", "/tac_messages", tacs::messages),
    ("POST", "/reopen", receive::reopen),
    ("POST", "/ack", receive::ack),
    ("POST", "/beat", receive::beat),
    ("POST", "/snooze", receive::snooze),
    ("POST", "/send", send::send),
    ("POST", "/send_check", send::send_check),
    ("POST", "/tac_create", tac_changes::create),
    ("POST", "/tac_add", tac_changes::add),
    ("POST", "/tac_remove", tac_changes::remove),
    ("POST", "/tac_rename", tac_changes::rename),
    ("POST", "/tac_close", tac_changes::close),
    ("POST", "/tac_link", tac_changes::link),
    ("POST", "/remove", registering::only_local),
    ("POST", "/restore", registering::only_local),
];

const HEALTH: (&str, &str) = ("GET", "/health");
const REGISTER: (&str, &str) = ("POST", "/register");

/// Takes a request; returns its answer. An unknown GET is 404 without a signature, an unknown
/// POST only after one.
pub fn answer(server: &Server, request: &Request) -> Answer {
    let asked = (request.method.as_str(), request.path());
    if asked == HEALTH && server.loopback {
        return health(server);
    }
    if asked == REGISTER {
        return registering::register(server, request).unwrap_or_else(|refused| refused);
    }
    let handler = SIGNED
        .iter()
        .find(|(method, path, _)| (*method, *path) == asked)
        .map(|(_, _, handler)| handler);
    if handler.is_none() && request.method == "GET" {
        return Answer::not_found();
    }
    let done = Ledger::open(&server.ledger)
        .map_err(Answer::from)
        .and_then(|ledger| gate::acting_node(request, &ledger))
        .and_then(|node| match handler {
            Some(handler) => handler(server, request, &node),
            None => Err(Answer::not_found()),
        });
    done.unwrap_or_else(|refused| refused)
}

fn health(server: &Server) -> Answer {
    match Ledger::open(&server.ledger).and_then(|ledger| ledger.answers()) {
        Ok(()) => Answer::new(
            200,
            json!({"ok": true, "db": "ok", "version": env!("CARGO_PKG_VERSION")}),
        ),
        Err(e) => {
            log::line(format_args!("ledger: {e}"));
            let ends = matches!(e, CoreError::LedgerMoved(_));
            Answer::new(503, json!({"ok": false, "db": "error"})).ending(ends)
        }
    }
}
