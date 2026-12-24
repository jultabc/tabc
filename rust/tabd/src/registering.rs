//! `/register`, and the paths that end and restore a registration.

use crate::answer::Answer;
use crate::changes::{not_done, own_fields, refused, texts};
use crate::gate;
use crate::log;
use crate::request::Request;
use crate::routes::Server;
use serde_json::{json, Value};
use std::process::{self, Command};
use std::sync::OnceLock;
use tabc_core::clock;
use tabc_core::fields::{Field, Fields, BOOLEAN};
use tabc_core::ledger::{Ledger, NotRegistered, Registered, Registration, Route, Writer};
use tabc_core::python_json;
use tabc_core::refusal::Refusal;

/// The kind of a node that names none.
const KIND: &str = "generic";

/// What `capabilities` may hold that says nothing, as Python writes it, and what is stored then.
const NOTHING: &[&str] = &["null", "false", "0", "0.0", "-0.0", "\"\"", "[]"];
const NO_CAPABILITIES: &str = "{}";

/// The environment variable that names the session an instance belongs to.
const INSTANCE: &str = "TABC_INSTANCE";

/// The fields that are true or false. One that is absent is false, but for `auto_enter`.
struct Flags {
    program: bool,
    auto_enter: Option<bool>,
    take_route: bool,
    revoke_route: bool,
    route_verified: bool,
    release_route: bool,
}

impl Flags {
    /// Refuses the first field that holds another type, `release_host_id` last.
    fn read(fields: &Fields) -> Result<Flags, Answer> {
        let is_set = |name| flag(fields, name).map(|set| set.unwrap_or(false));
        let flags = Flags {
            program: is_set("program")?,
            auto_enter: flag(fields, "auto_enter")?,
            take_route: is_set("take_route")?,
            revoke_route: is_set("revoke_route")?,
            route_verified: is_set("route_verified")?,
            release_route: is_set("release_terminal_route")?,
        };
        match fields.get("release_host_id") {
            Field::Absent | Field::Text(_) | Field::BrokenText => Ok(flags),
            _ => Err(not_done("release_host_id must be a JSON string")),
        }
    }
}

/// `POST /register`: registers the node that signed. A node without a row signs with the key it
/// asks to be known by.
pub fn register(server: &Server, request: &Request) -> Result<Answer, Answer> {
    let ledger = Ledger::open(&server.ledger)?;
    let signer = gate::registering_node(request, &ledger)?;
    drop(ledger);
    let fields = own_fields(request, &signer.node)?;
    let flags = Flags::read(&fields)?;
    let [kind, instance, boot, email, key, release_host] = texts(
        &fields,
        [
            "kind",
            "instance_id",
            "boot_id",
            "email",
            "pubkey",
            "release_host_id",
        ],
    )?;
    let route = texts(&fields, ["adapter", "target", "host_id"])?;
    let revoked = texts(
        &fields,
        ["revoke_adapter", "revoke_target", "revoke_host_id"],
    )?;
    let capabilities = capabilities(&fields)?;
    let boot = named(&boot).map_or_else(
        || format!("{}-{}", process::id(), clock::now()),
        String::from,
    );
    let done = Writer::open(&server.ledger)?.register(&Registration {
        node: &signer.node,
        key: &signer.key,
        offered_key: key.as_deref(),
        kind: kind.as_deref().unwrap_or(KIND),
        instance: named(&instance).unwrap_or_else(|| this_instance()),
        boot: &boot,
        capabilities: &capabilities,
        email: email.as_deref(),
        program: flags.program,
        route: as_route(&route),
        route_verified: flags.route_verified,
        take_route: flags.take_route,
        auto_enter: flags.auto_enter,
        revoke_route: flags.revoke_route,
        revoked: as_route(&revoked),
        release_route: flags.release_route,
        release_host: release_host.as_deref(),
    });
    let done = done.map_err(|why| match why {
        NotRegistered::Key(reason) => gate::deny(request, reason),
        NotRegistered::Sentence(why) => not_done(&why),
        NotRegistered::Ledger(e) => e.into(),
    })?;
    if done.memberships_dropped > 0 {
        log::line(format_args!(
            "{} node={}: ended {} tac memberships that an earlier node of this name left",
            request.path(),
            signer.node,
            done.memberships_dropped
        ));
    }
    Ok(registered(done, flags.auto_enter.is_some()))
}

/// The answer to a registration; `asked` says whether it set automatic Enter.
fn registered(done: Registered, asked: bool) -> Answer {
    let mut body = json!({
        "ok": true,
        "msg": done.sentence,
        "auto_enter_policy": "preserve-same-route",
    });
    if let Some(released) = done.released {
        body["released_routes"] = json!(released);
    }
    body["route_active"] = Value::Bool(done.route.is_some());
    body["route_provenance_verified"] =
        Value::Bool(done.route.as_ref().is_some_and(|r| r.verified));
    if asked {
        body["auto_enter"] = Value::Bool(done.route.is_some_and(|r| r.auto_enter));
    }
    Answer::new(200, body)
}

/// `POST /remove` and `POST /restore`: refused to every node.
pub fn only_local(_: &Server, _: &Request, _: &str) -> Result<Answer, Answer> {
    Err(refused(
        403,
        &Refusal {
            error: "nodes are removed and restored only on the machine of the ledger".to_string(),
            code: "ADMIN_LOCAL_ONLY",
            message: "use `tabd admin` on the machine that runs tabd".to_string(),
            details: json!({}),
            retry: "never",
            internal: None,
        },
    ))
}

/// The truth value in a field, `None` for one that is absent; 409 when it holds another type.
fn flag(fields: &Fields, name: &str) -> Result<Option<bool>, Answer> {
    match fields.get(name) {
        Field::Absent => Ok(None),
        Field::Other(BOOLEAN) => Ok(Some(fields.is_true(name))),
        _ => Err(not_done(&format!(
            "{name} must be a JSON boolean (true or false)"
        ))),
    }
}

fn capabilities(fields: &Fields) -> Result<String, Answer> {
    if fields.get("capabilities") == Field::Absent {
        return Ok(NO_CAPABILITIES.to_string());
    }
    let written = python_json::dumps(fields.written("capabilities")).ok_or_else(|| {
        let most = python_json::DEEPEST;
        refused(
            400,
            &Refusal {
                error: "capabilities is nested too deeply".to_string(),
                code: "FIELD_TOO_DEEP",
                message: format!(
                    "capabilities may hold at most {most} levels of lists and objects"
                ),
                details: json!({"field": "capabilities", "most": most}),
                retry: "never",
                internal: None,
            },
        )
    })?;
    Ok(match NOTHING.contains(&written.as_str()) {
        true => NO_CAPABILITIES.to_string(),
        false => written,
    })
}

/// A text that is not empty.
fn named(text: &Option<String>) -> Option<&str> {
    text.as_deref().filter(|text| !text.is_empty())
}

fn as_route([adapter, target, host]: &[Option<String>; 3]) -> Route<'_> {
    Route {
        adapter: named(adapter),
        target: named(target),
        host: named(host),
    }
}

/// The instance of a node that names none: the name of this machine, and the session or the
/// process of this server.
fn this_instance() -> &'static str {
    static FOUND: OnceLock<String> = OnceLock::new();
    FOUND.get_or_init(|| {
        let machine = match Command::new("uname").arg("-n").output() {
            Ok(said) => String::from_utf8_lossy(&said.stdout).trim_end().to_string(),
            Err(e) => {
                log::line(format_args!("the name of this machine is not known: {e}"));
                String::new()
            }
        };
        match std::env::var(INSTANCE) {
            Ok(session) if !session.is_empty() => format!("{machine}/{session}"),
            _ => format!("{machine}:pid{}", process::id()),
        }
    })
}
