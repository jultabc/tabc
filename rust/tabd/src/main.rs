//! tabd: the server that keeps the ledger and answers signed requests.
//!
//! Exit codes: 1 the address could not be taken or a setting is wrong, 2 wrong arguments, the
//! port is in use or the ledger cannot be served, 75 another tabd holds the ledger. Otherwise
//! it runs until a signal ends it.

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
mod wake;

use doorbell::Doorbell;
use lock::NotHeld;
use options::Options;
use std::io;
use std::net::{SocketAddr, TcpListener, ToSocketAddrs};
use std::panic;
use std::process::ExitCode;
use std::sync::Arc;
use tabc_core::config::Config;
use tabc_core::consts::{EXIT_REFUSED, EXIT_TRY_AGAIN};
use tabc_core::environment;
use tabc_core::error::CoreError;
use tabc_core::ledger::{self, Ledger};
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

/// Takes the port, then the ledger, makes a new one when there is none, checks its shape, and
/// only then serves.
fn run(options: &Options) -> Result<(), NotStarted> {
    let failed = |e: io::Error| NotStarted(EXIT_FAILED, e.to_string());
    let paths = environment::state_paths().map_err(failed)?;
    let port = match options.port {
        Some(port) => port,
        None => Config::read(&paths.config)?.bus_port(),
    };
    let listener = listen(&options.bind, port)?;
    let address = listener.local_addr().map_err(failed)?;
    home::prepare(&paths.dir).map_err(failed)?;
    let held = lock::hold(&paths.ledger)?;
    if ledger::create(&held.ledger)? {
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
    let wake = Arc::new(Wake::new(&paths.dir, address.port(), &held.ledger).map_err(failed)?);
    wake.start().map_err(failed)?;
    log::line(format_args!(
        "http://{}:{} listening. \
         Every request except GET /health is authenticated by node-key signature.",
        options.bind,
        address.port()
    ));
    let server = routes::Server {
        ledger: held.ledger.clone(),
        loopback: address.ip().is_loopback(),
        doorbell: Doorbell {
            spool: environment::doorbell_spool(&paths.dir),
        },
        wake,
    };
    serve::forever(&listener, server)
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
