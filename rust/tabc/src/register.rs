//! `register`: a node with its key, and the way it is notified.

use crate::bus::{acting_node, Bus, NotAsked};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::fields::some;
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use serde_json::{json, Map, Value};
use std::io;
use tabc_core::consts::{ROUTE_MADE, SAME_ROUTE_KEPT};
use tabc_core::process::Here;
use tabc_core::system;
use tabc_core::tac_name::fold;
use tabc_core::terminal_route::{self, Route};
use tabc_core::{codex_thread, installation, key, sign};

pub const QUEUE: &str = "--codex-queue";
pub const TAKE: &str = "--take-route";
pub const PROGRAM: &str = "--program";
pub const PROGRAM_SHORT: &str = "--pgm";
pub const RELEASE: &str = "--release-terminal-route";
pub const ENTER: &str = "--auto-enter";
pub const ON: &str = "on";
pub const OFF: &str = "off";

const CODEX: &str = "codex";

/// The value of a field.
enum Field {
    Is(Value),
    /// The identifier of this installation, made when it is needed for the first time.
    Installation,
}

/// What was asked for.
struct Asked<'a> {
    kind: String,
    queue: bool,
    take: bool,
    /// The address given with `--program`, mostly empty.
    program: Option<&'a str>,
    release: bool,
    enter: Option<bool>,
}

impl Asked<'_> {
    fn of(given: &Given) -> Asked<'_> {
        Asked {
            kind: fold(given.text("--kind")),
            queue: given.has(QUEUE),
            take: given.has(TAKE),
            program: given.last_of(&[PROGRAM, PROGRAM_SHORT]),
            release: given.has(RELEASE),
            enter: given.get(ENTER).map(|word| word == ON),
        }
    }

    /// Why two of the options cannot be used together.
    fn conflict(&self) -> Option<&'static str> {
        let program = self.program.is_some();
        let turned_on = self.enter == Some(true);
        let conflicts = [
            (
                self.queue && self.take,
                "--codex-queue does not support --take-route",
            ),
            (
                self.queue && program,
                "--codex-queue and --program cannot be used together",
            ),
            (
                program && self.take,
                "--program and --take-route cannot be used together",
            ),
            (
                program && turned_on,
                "--program and --auto-enter on cannot be used together",
            ),
            (
                self.release && (self.enter.is_some() || self.take || self.queue || program),
                "--release-terminal-route cannot be combined with --auto-enter, --take-route, \
                 --codex-queue, or --program; registration not sent",
            ),
        ];
        let mut met = conflicts.iter().filter(|(is_met, _)| *is_met);
        met.next().map(|(_, why)| *why)
    }

    /// The route to register: that of the terminal, or that of the Codex thread instead. The error
    /// says why nothing is sent.
    fn route(&self) -> Result<Route, &'static str> {
        if self.program.is_some() {
            return Ok(Route::Unnamed);
        }
        let route = terminal_route::find(&Here);
        let by_queue = self.kind == CODEX && self.enter == Some(true);
        if self.queue && !by_queue {
            return Err("--codex-queue requires --kind codex --auto-enter on");
        }
        if !by_queue {
            return Ok(route);
        }
        match codex_thread::current(&Here) {
            None if self.queue => {
                Err("cannot verify the current Codex managed-daemon thread; registration not sent")
            }
            None => Ok(route),
            Some(_) if self.take => {
                Err("Codex queue delivery does not support --take-route; registration not sent")
            }
            Some(target) => Ok(Route::Proved {
                adapter: codex_thread::ADAPTER,
                target,
            }),
        }
    }

    /// The fields that say how the node is notified. The error says why nothing is sent.
    fn ways(&self, route: &Route) -> Result<Vec<(&'static str, Field)>, String> {
        let yes = || Field::Is(json!(true));
        let mut ways = Vec::new();
        if self.program.is_some() {
            ways.push(("program", yes()));
        }
        if self.take && *route != Route::Unproved {
            ways.push(("take_route", yes()));
        }
        match route {
            Route::Proved { adapter, .. } if self.release => {
                return Err(format!(
                    "--release-terminal-route refused: this process has its own route ({adapter}). \
                     Register without the flag here; registration not sent."
                ));
            }
            Route::Proved { adapter, target } => ways.extend([
                ("adapter", Field::Is(json!(adapter))),
                ("target", Field::Is(json!(target))),
                ("route_verified", yes()),
                ("host_id", Field::Installation),
            ]),
            _ if self.release => ways.extend([
                ("release_terminal_route", yes()),
                ("release_host_id", Field::Installation),
            ]),
            _ if self.enter == Some(true) => {
                return Err(
                    "--auto-enter on refused: this command could not verify its connection to the \
                     iTerm tab or tmux pane. Registration was not sent; existing routes are \
                     unchanged."
                        .to_string(),
                );
            }
            _ => {}
        }
        Ok(ways)
    }

    /// What tabd did not confirm although it registered the node. `said` is its message.
    fn unconfirmed(&self, answer: &Value, said: &str) -> Option<String> {
        if self.release && !answer["released_routes"].is_array() {
            return Some(format!(
                "{said}\ntabd did not confirm the terminal route release; it may be older than \
                 this client. Whether the route was released is unknown; inspect it before relying \
                 on notifications."
            ));
        }
        match self.enter {
            None if answer["auto_enter_policy"] != SAME_ROUTE_KEPT => Some(
                "tabd did not confirm setting preservation; inspect the route before relying on \
                 automatic Enter"
                    .to_string(),
            ),
            Some(enter) if answer["auto_enter"] != enter => {
                let word = if enter { ON } else { OFF };
                Some(format!(
                    "  ⚠ tabd did not confirm auto_enter={word}. Restart tabd and register again; \
                     the automatic Enter setting is unknown."
                ))
            }
            _ => None,
        }
    }

    /// Says what the registration means for being notified.
    fn explain(&self, route: &Route, answer: &Value, said: &str, node: &str, out: &mut Printed) {
        if self.take && *route == Route::Unproved {
            out.line(
                "  takeover was not attempted — this process could not prove the terminal route.",
            );
        }
        if self.program.is_some() {
            out.line("  program node — send-only event source. Incoming mail is refused.");
        } else if let Route::Proved { .. } = route {
            if !said.contains(ROUTE_MADE) {
                out.line("  ⚠ no route created — the server refused it; see the message above.");
            }
        } else if answer["route_active"] == true {
            let proof = match answer["route_provenance_verified"] == true {
                true => "verified",
                false => "unverified",
            };
            out.line(format!(
                "  existing {proof} tab route remains active; this process did not replace it."
            ));
        } else {
            out.line(format!(
                "  this command captured no terminal route. In a desktop app that is expected:\n  \
                 `tabc wait --node={node}` waits for new mail, `tabc read --node={node}` opens \
                 it,\n  or use the Claude Code plugin. In iTerm or tmux, check this node's route \
                 before\n  relying on notifications."
            ));
        }
    }
}

/// Prints why nothing is sent; returns the ending.
fn refused(why: &str, out: &mut Printed) -> Ending {
    out.line(why);
    Ending::said(REFUSED)
}

/// Why a file of the installation cannot be used.
fn unusable(name: &str, e: &io::Error) -> Ending {
    let why = format!("{name} cannot be used: {}", system::why(e));
    Ending::because(FAILED, why)
}

pub fn register(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = acting_node(given.get("--node"), out)?;
    let asked = Asked::of(given);
    if let Some(why) = asked.conflict() {
        return Err(refused(why, out));
    }
    let bus = Bus::of(Some(&node), out)?;
    bus.address().map_err(NotAsked::NoAnswer)?;
    bus.prepare()?;
    let mut fields = who(&asked, &bus)?;
    if asked.program.is_some_and(|address| !address.is_empty()) {
        out.line(
            "  ⚠ the address form of --program is not implemented yet; registering as send-only.",
        );
    }
    let route = asked.route().map_err(|why| refused(why, out))?;
    let ways = asked.ways(&route).map_err(|why| refused(&why, out))?;
    for (name, value) in ways {
        let value = match value {
            Field::Is(value) => value,
            Field::Installation => {
                let id = installation::id(&bus.state_dir);
                json!(id.map_err(|e| unusable("host_id", &e))?)
            }
        };
        fields.insert(name.to_string(), value);
    }
    let answer = bus.post("/register", fields)?;
    let said = some(&answer.body, "msg").or(some(&answer.body, "error"));
    let said = python::text(said.unwrap_or(&answer.body));
    if !answer.is_done() {
        out.line(said);
        return Err(Ending::said(FAILED));
    }
    if let Some(why) = asked.unconfirmed(&answer.body, &said) {
        out.line(why);
        return Err(Ending::said(FAILED));
    }
    out.line(&said);
    asked.explain(&route, &answer.body, &said, &node, out);
    Ok(())
}

/// The fields that say who registers. Makes the key of the node when it has none.
fn who(asked: &Asked, bus: &Bus) -> Result<Map<String, Value>, Ending> {
    let mut fields = Map::from_iter([
        ("node".to_string(), json!(bus.node)),
        ("kind".to_string(), json!(asked.kind)),
    ]);
    if let Some(enter) = asked.enter {
        fields.insert("auto_enter".to_string(), json!(enter));
    }
    let email = installation::email(&bus.state_dir).map_err(|e| unusable("user_email", &e))?;
    if let Some(email) = email {
        fields.insert("email".to_string(), json!(email));
    }
    let secret = key::ensure(&bus.state_dir, &bus.node)
        .and_then(|()| key::read_secret(&bus.state_dir, &bus.node))
        .map_err(|e| Ending::because(FAILED, e.to_string()))?;
    fields.insert("pubkey".to_string(), json!(sign::public_key_b58(&secret)));
    Ok(fields)
}
