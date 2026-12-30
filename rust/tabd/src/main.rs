//! tabd: the server that keeps the ledger and answers signed requests.
//!
//! Exit codes: 1 the address could not be taken or a setting is wrong, 2 wrong arguments, the
//! port is in use or the ledger cannot be served, 75 another tabd holds the ledger, or the ledger
//! or its lock file was moved while it ran. Otherwise it runs until a signal ends it.
//!
//! `tabd doorbell` is another process of this program: see `doorbell`.

mod admin;
mod admin_socket;
mod answer;
mod changes;
mod doorbell;
mod gate;
mod length;
mod limits;
mod lock;
mod log;
mod options;
mod presence;
mod query;
mod reading;
mod reads;
mod receive;
mod registering;
mod request;
mod routes;
mod send;
mod serve;
mod shown;
mod signals;
mod spool;
mod tac_changes;
mod tacs;
mod user;
mod wake;

use admin_socket::NoAnswer;
use answer::AS_IS;
use lock::{Held, NotHeld};
use options::Options;
use serde_json::Value;
use spool::Spool;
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
use tabc_core::say;
use tabc_core::state_home;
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
    if let Some(changed) = state_home::prepare(&paths.dir).map_err(failed)? {
        say::problem(format_args!("tabd: {changed}"));
    }
    let held = lock::hold(&paths.ledger)?;
    let (_open, place) = checked(&held)?;
    let wake = Arc::new(Wake::new(&paths.dir, address.port(), place.clone()).map_err(failed)?);
    wake.start().map_err(failed)?;
    let server = Arc::new(routes::Server {
        ledger: place,
        loopback: address.ip().is_loopback(),
        spool: Spool {
            dir: environment::doorbell_spool(&paths.dir),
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
        let same = held.is_same().unwrap_or(false);
        ledger::find_again(&held.ledger, same).map_err(|e| no_ledger(e, held.path()))?;
    } else if ledger::create(&held.ledger).map_err(|e| no_ledger(e, held.path()))? {
        log::line(format_args!("new ledger {}", held.ledger.display()));
    }
    let opened = Ledger::open_file(&held.ledger)?;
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

/// Takes why there is no ledger to serve, and the path of its lock file; adds what may be done.
fn no_ledger(e: CoreError, lock: &Path) -> NotStarted {
    let lock = lock.display();
    let ways = match &e {
        CoreError::LedgerGone(_) => {
            format!("; put it back, or remove {lock} to start with a new one")
        }
        CoreError::LedgerLeft { beside, .. } => format!(
            ". Nothing was made. Put the ledger back. Or, to start with a new one, move {beside} \
             to the old ledger, named as that one is with the same end, and remove {lock}."
        ),
        CoreError::LedgerMixed { beside, .. } => format!(
            ". Nothing was opened. Put that file back, or move {beside} away to start with this \
             one. Only when the two belong together, because they were copied together or another \
             program served this ledger since, remove {lock}. Opening mismatched files can \
             corrupt the ledger."
        ),
        _ => String::new(),
    };
    let NotStarted(code, why) = e.into();
    NotStarted(code, why + &ways)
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

fn not_answered(why: &str) -> ExitCode {
    say::problem(format_args!("failed: {why}"));
    ExitCode::from(EXIT_FAILED)
}

/// Sends one request to the running server and prints what came of it.
fn administer(line: &Value) -> ExitCode {
    let paths = match environment::state_paths() {
        Ok(paths) => paths,
        Err(e) => return not_answered(&e.to_string()),
    };
    let answer = match admin_socket::ask(&paths.dir, line) {
        Ok(answer) => answer,
        Err(NoAnswer::NotSent(e)) => {
            return not_answered(&format!(
                "no tabd could be asked in {}: {e}. Nothing was done.",
                paths.dir.display()
            ))
        }
        Err(NoAnswer::Unknown(e)) => {
            return not_answered(&format!(
                "asked, but no answer came: {e}. The outcome is unknown; check the log of tabd \
                 before asking again."
            ))
        }
    };
    let said = [&answer["msg"], &answer["error"]];
    let said = said.iter().find_map(|text| text.as_str()).unwrap_or("-");
    if answer["ok"] == true {
        say::result(said);
        return ExitCode::SUCCESS;
    }
    say::problem(format_args!("failed: {said}"));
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
            say::result(text);
            return ExitCode::SUCCESS;
        }
        Ok(options::Asked::Admin(line)) => return administer(&line),
        Ok(options::Asked::ByHand(order, said)) => {
            return doorbell::codex::by_hand::carry_out(order, &said)
        }
        Ok(options::Asked::Doorbell) => return doorbell::run(),
        Ok(options::Asked::DoorbellState) => return doorbell::show_state(),
        Err(problem) => {
            say::problem(format_args!("{}\ntabd: error: {problem}", options::USAGE));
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
