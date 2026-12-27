//! Signed requests to tabd, in the name of one node.

use crate::ending::{Ending, FAILED, REFUSED};
use crate::fields::some;
use crate::http::{self, Address, NoAnswer, Request, NO_JSON, NO_OBJECT, NO_UTF_8, UNREACHED};
use crate::print::Printed;
use serde_json::{Map, Value};
use std::env;
use std::path::PathBuf;
use tabc_core::canonical::canonical_request;
use tabc_core::config::Config;
use tabc_core::consts::{NO_PATH, SECRET_KEY_LEN, SIGNING_HEADERS};
use tabc_core::environment::{self, StatePaths};
use tabc_core::error::CoreError;
use tabc_core::sign::sign_b58;
use tabc_core::text::strip;
use tabc_core::{clock, key, say, state_home};

/// The variable that names the node when no option does.
const NODE: &str = "TABC_NODE";

const GET: &str = "GET";
const POST: &str = "POST";

/// The status of an answer to a request that tabd accepted.
pub const OK: u16 = 200;
const SUCCESS: std::ops::Range<u16> = 200..300;

/// The status of an answer, and its body: an object. It is empty when the status is no success and
/// the body no object.
#[derive(Debug)]
pub struct Answer {
    pub status: u16,
    pub body: Value,
}

impl Answer {
    pub fn is_ok(&self) -> bool {
        self.status == OK
    }

    /// The error it names; the whole body when it names none.
    pub fn why(&self) -> &Value {
        some(&self.body, "error").unwrap_or(&self.body)
    }

    /// Whether this tabd does not know the path that was asked.
    pub fn has_no_path(&self) -> bool {
        self.status == 404 && self.body.get("error").is_some_and(|e| e == NO_PATH)
    }

    /// Whether tabd also says that it did what was asked.
    pub fn is_done(&self) -> bool {
        self.is_ok() && some(&self.body, "ok").is_some()
    }
}

/// Whether an answer with this status refuses the request itself.
pub fn is_refusal(status: u16) -> bool {
    [400, 401, 403].contains(&status)
}

/// Why a request gave no answer.
#[derive(Debug)]
pub enum NotAsked {
    /// Something of this machine is missing or wrong. Nothing was sent.
    Ended(Ending),
    /// The node has no key here. Nothing was sent.
    NoKey(String),
    /// The key of the node cannot be used. Nothing was sent. `kind` is Python's name for it.
    BadKey {
        kind: &'static str,
        why: String,
    },
    NoAnswer(NoAnswer),
}

impl From<Ending> for NotAsked {
    fn from(ending: Ending) -> NotAsked {
        NotAsked::Ended(ending)
    }
}

impl From<NotAsked> for Ending {
    fn from(not: NotAsked) -> Ending {
        match not {
            NotAsked::Ended(ending) => ending,
            NotAsked::NoKey(why) => Ending::because(REFUSED, why),
            NotAsked::BadKey { why, .. } => Ending::because(FAILED, why),
            NotAsked::NoAnswer(e) => Ending::because(
                FAILED,
                format!("no answer from tabd ({e}); see that tabd runs, then try again"),
            ),
        }
    }
}

/// Where this installation keeps its files.
pub fn state_paths() -> Result<StatePaths, Ending> {
    environment::state_paths()
        .map_err(|e| Ending::because(FAILED, format!("no state directory: {e}")))
}

/// The tabd this installation talks to, and the node that asks.
#[derive(Clone)]
pub struct Bus {
    pub node: String,
    pub url: String,
    pub state_dir: PathBuf,
}

impl Bus {
    /// Takes the node an option names, else the environment does. What is wrong with the node is
    /// printed.
    pub fn of(node: Option<&str>, out: &mut Printed) -> Result<Bus, Ending> {
        let node = acting_node(node, out)?;
        let paths = state_paths()?;
        let url = url(&paths).map_err(|e| Ending::line(FAILED, format!("config error: {e}")))?;
        if !key::is_safe_node_id(&node) {
            out.line(format!(
                "invalid node identity — node_id is not safe as a filename (alnum/-/_ only): {}",
                tabc_core::text::python_repr(&node)
            ));
            return Err(Ending::said(REFUSED));
        }
        Ok(Bus {
            node,
            url,
            state_dir: paths.dir,
        })
    }

    pub fn get(&self, target: &str) -> Result<Answer, NotAsked> {
        self.ask(GET, target, None)
    }

    pub fn post(&self, target: &str, fields: Map<String, Value>) -> Result<Answer, NotAsked> {
        self.ask(POST, target, Some(Value::from(fields).to_string()))
    }

    fn ask(&self, method: &str, target: &str, body: Option<String>) -> Result<Answer, NotAsked> {
        let secret = self.secret()?;
        let time = clock::now().to_string();
        let signed = canonical_request(&self.node, method, target, body.as_deref(), &time);
        let signature = sign_b58(&secret, &signed);
        let signed_by = [self.node.as_str(), &time, &signature];
        let mut headers: Vec<_> = SIGNING_HEADERS.into_iter().zip(signed_by).collect();
        if body.is_some() {
            headers.push(("Content-Type", "application/json; charset=utf-8"));
        }
        let request = Request {
            method,
            target,
            headers: &headers,
            body: body.as_deref(),
        };
        let sent = self
            .address()
            .and_then(|address| http::send(&address, &request))
            .and_then(|(status, body)| read(status, &body));
        sent.map_err(NotAsked::NoAnswer)
    }

    pub fn address(&self) -> Result<Address, NoAnswer> {
        Address::read(&self.url).map_err(|why| NoAnswer::new(UNREACHED, why))
    }

    /// Makes the state directory when it is missing and closes it to others.
    pub fn prepare(&self) -> Result<(), Ending> {
        let dir = &self.state_dir;
        let changed = state_home::prepare(dir)
            .map_err(|e| Ending::because(FAILED, format!("{}: {e}", dir.display())))?;
        if let Some(changed) = changed {
            say::problem(format_args!("tabus: {changed}"));
        }
        Ok(())
    }

    /// The key of the node. None is made here.
    fn secret(&self) -> Result<[u8; SECRET_KEY_LEN], NotAsked> {
        self.prepare()?;
        let unusable = |e: CoreError| NotAsked::BadKey {
            kind: match e {
                CoreError::KeyLength(_) => "ValueError",
                _ => "OSError",
            },
            why: e.to_string(),
        };
        let path = key::key_path(&self.state_dir, &self.node).map_err(unusable)?;
        if !path.exists() {
            let node = &self.node;
            return Err(NotAsked::NoKey(format!(
                "no key for node {node} on this machine; make one with: tabc register --node {node}"
            )));
        }
        key::read_secret(&self.state_dir, &self.node).map_err(unusable)
    }
}

fn url(paths: &StatePaths) -> Result<String, CoreError> {
    let from_environment = env::var_os(environment::BUS_URL);
    Config::read(&paths.config)?.bus_url(environment::BUS_URL, from_environment.as_deref())
}

/// The node that asks: the one an option names, else the one the environment names.
pub fn acting_node(given: Option<&str>, out: &mut Printed) -> Result<String, Ending> {
    let named = match given {
        Some(node) => node.to_string(),
        None => env::var_os(NODE)
            .map(|node| node.to_string_lossy().into_owned())
            .unwrap_or_default(),
    };
    let node = strip(&named);
    if !node.is_empty() {
        return Ok(node.to_string());
    }
    out.line(match given {
        Some(_) => "node identity required — explicit --node/--sender was empty",
        None => {
            "node identity required — set TABC_NODE, or use an acting-node option on commands \
             that provide one"
        }
    });
    Err(Ending::said(REFUSED))
}

/// Takes the status and the body of an answer as it came.
fn read(status: u16, body: &[u8]) -> Result<Answer, NoAnswer> {
    match object(body) {
        Ok(body) => Ok(Answer { status, body }),
        Err(e) if SUCCESS.contains(&status) => Err(e),
        Err(_) => Ok(Answer {
            status,
            body: Value::Object(Map::new()),
        }),
    }
}

/// Takes the body of an answer; returns the object it holds.
fn object(body: &[u8]) -> Result<Value, NoAnswer> {
    let text = std::str::from_utf8(body)
        .map_err(|e| NoAnswer::new(NO_UTF_8, format!("not UTF-8: {e}")))?;
    let value: Value =
        serde_json::from_str(text).map_err(|e| NoAnswer::new(NO_JSON, format!("not JSON: {e}")))?;
    match value.is_object() {
        true => Ok(value),
        false => Err(NoAnswer::new(NO_OBJECT, "JSON, but no object")),
    }
}
