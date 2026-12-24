//! tabd: the server that keeps the ledger and answers signed requests.
//!
//! Exit codes: 1 the address could not be taken or a setting is wrong, 2 wrong arguments, the
//! port is in use or the ledger cannot be served, 75 another tabd holds the ledger, or the ledger
//! or its lock file was moved while it ran. Otherwise it runs until a signal ends it.

mod admin;
mod admin_socket;
mod answer;
mod changes;
mod doorbell;
mod gate;
mod home;
mod length;
mod limits;
mod lock;
mod log;
mod options;
mod presence;
mod query;
mod random;
mod reading;
mod reads;
mod receive;
mod registering;
mod request;
mod ring;
mod routes;
mod send;
mod serve;
mod tac_changes;
mod tacs;
mod user;
mod wake;

use answer::AS_IS;
use doorbell::Doorbell;
use lock::{Held, NotHeld};
use options::Options;
use serde_json::Value;
use std::io;
use std::net::{SocketAddr, TcpListener, ToSocketAddrs};
use std::panic;
use std::path::Path;
use std::process::ExitCode;
use std::sync::Arc;
use tabc_core::config::Config;
use tabc_core::consts::{EXIT_REFUSED, EXIT_TRY_AGAIN};
use tabc_core::environment;
use tabc_core::error::CoreError;
use tabc_core::ledger::{self, Ledger, Place};
use wake::Wake;

const EXIT_FAILED: u8 = 1;

/// Why the server did not start, as the exit code and a line for the log.
struct NotStarted(u8, String);

impl From<CoreError> for NotStarted {
    fn from(e: CoreError) -> NotStarted {
        let code = match e {
            CoreError::LedgerBusy(_) => EXIT_TRY_AGAIN,
            CoreError::Config(_) => EXIT_FAILED,
            _ => EXIT_REFUSED,
        };
        NotStarted(code, e.to_string())
    }
}

impl From<NotHeld> for NotStarted {
    fn from(e: NotHeld) -> NotStarted {
        match e {
            NotHeld::Taken(p) => NotStarted(
                EXIT_TRY_AGAIN,
                format!("another tabd serves {}", p.display()),
            ),
            NotHeld::ManyNames(p) => NotStarted(
                EXIT_REFUSED,
                format!("{} has more than one hard link", p.display()),
            ),
            NotHeld::Failed(p, e) => {
                NotStarted(EXIT_REFUSED, format!("ledger {}: {e}", p.display()))
            }
        }
    }
}

fn failed(e: io::Error) -> NotStarted {
    NotStarted(EXIT_FAILED, e.to_string())
}

/// Takes the port, then the ledger, makes a new one when there is none, checks its shape, and
/// only then serves.
fn run(options: &Options) -> Result<(), NotStarted> {
    let paths = environment::state_paths().map_err(failed)?;
    let port = match options.port {
        Some(port) => port,
        None => Config::read(&paths.config)?.bus_port(),
    };
    let listener = listen(&options.bind, port)?;
    let address = listener.local_addr().map_err(failed)?;
    home::prepare(&paths.dir).map_err(failed)?;
    let held = lock::hold(&paths.ledger)?;
    let (_open, place) = checked(&held)?;
    let wake = Arc::new(Wake::new(&paths.dir, address.port(), &held.ledger).map_err(failed)?);
    wake.start().map_err(failed)?;
    let server = Arc::new(routes::Server {
        ledger: place,
        loopback: address.ip().is_loopback(),
        doorbell: Doorbell {
            spool: environment::doorbell_spool(&paths.dir),
        },
        wake,
    });
    let admin = admin_socket::open(&paths.dir)
        .and_then(|listener| admin_socket::start(listener, Arc::clone(&server)));
    if let Err(e) = admin {
        log::line(format_args!("tabd admin is off: {e}"));
    }
    log::line(format_args!(
        "http://{}:{} listening. \
         Every request except GET /health is authenticated by node-key signature.",
        options.bind,
        address.port()
    ));
    serve::forever(&listener, server)
}

/// Finds the ledger or makes a new one, checks its shape, and marks it as served. Returns it open
/// and where it is: while it is open the files beside it stay, and others can open it read-only.
fn checked(held: &Held) -> Result<(Ledger, Place), NotStarted> {
    if held.is_marked().map_err(failed)? {
        ledger::find_again(&held.ledger).map_err(|e| gone(e, held.path()))?;
    } else if ledger::create(&held.ledger)? {
        log::line(format_args!("new ledger {}", held.ledger.display()));
    }
    let opened = Ledger::open(&held.ledger)?;
    let snapshot = opened.snapshot()?;
    snapshot.checked_shape()?;
    snapshot.check_clauses()?;
    let unfound = snapshot.tac_key_mismatches()?;
    drop(snapshot);
    if !unfound.is_empty() {
        log::line(format_args!(
            "{} tac(s) have a stored key that is not the one of their name; \
             tabc tac check lists them",
            unfound.len()
        ));
    }
    Ok((opened, held.mark().map_err(failed)?))
}

/// Takes why the ledger that was served before was not found; adds how to start without it.
fn gone(e: CoreError, lock: &Path) -> NotStarted {
    let is_gone = matches!(e, CoreError::LedgerGone(_));
    let NotStarted(code, mut why) = e.into();
    if is_gone {
        why.push_str(&format!(
            "; put it back, or remove {} to start with a new one",
            lock.display()
        ));
    }
    NotStarted(code, why)
}

/// Listens on the first IPv4 address of `bind`.
fn listen(bind: &str, port: u16) -> Result<TcpListener, NotStarted> {
    let failed = |e: io::Error| NotStarted(EXIT_FAILED, format!("{bind}:{port}: {e}"));
    let address = (bind, port)
        .to_socket_addrs()
        .map_err(failed)?
        .find(SocketAddr::is_ipv4)
        .ok_or_else(|| failed(io::Error::other("no IPv4 address")))?;
    TcpListener::bind(address).map_err(|e| match e.kind() {
        io::ErrorKind::AddrInUse => NotStarted(
            EXIT_REFUSED,
            format!("{bind}:{port} is already in use — not started"),
        ),
        _ => failed(e),
    })
}

/// Logs where a thread panicked, without what it was about.
fn log_panics() {
    panic::set_hook(Box::new(|info| {
        let place = info.location().map_or("-".to_string(), |at| at.to_string());
        log::line(format_args!("panic at {place}"));
    }));
}

/// Sends one request to the running server and prints what came of it.
fn administer(line: &Value) -> ExitCode {
    let asked = environment::state_paths()
        .and_then(|paths| admin_socket::ask(&paths.dir, &line.to_string()));
    let answer = match asked.and_then(|answer| Ok(serde_json::from_str::<Value>(&answer)?)) {
        Ok(answer) => answer,
        Err(e) => {
            eprintln!("failed: no answer from a running tabd: {e}");
            return ExitCode::from(EXIT_FAILED);
        }
    };
    let said = [&answer["msg"], &answer["error"]];
    let said = said.iter().find_map(|text| text.as_str()).unwrap_or("-");
    if answer["ok"] == true {
        println!("{said}");
        return ExitCode::SUCCESS;
    }
    eprintln!("failed: {said}");
    ExitCode::from(match answer["retry"] == AS_IS {
        true => EXIT_TRY_AGAIN,
        false => EXIT_FAILED,
    })
}

fn main() -> ExitCode {
    log_panics();
    let args: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    let options = match options::parse(&args) {
        Ok(options::Asked::Serve(options)) => options,
        Ok(options::Asked::Print(text)) => {
            println!("{text}");
            return ExitCode::SUCCESS;
        }
        Ok(options::Asked::Admin(line)) => return administer(&line),
        Err(problem) => {
            eprintln!("{}\ntabd: error: {problem}", options::USAGE);
            return ExitCode::from(EXIT_REFUSED);
        }
    };
    match run(&options) {
        Ok(()) => ExitCode::SUCCESS,
        Err(NotStarted(code, why)) => {
            log::line(why);
            ExitCode::from(code)
        }
    }
}
