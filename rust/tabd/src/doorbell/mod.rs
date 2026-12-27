//! `tabd doorbell`: rings the bell of every node that has unread mail it was not rung for yet. It
//! only reads the ledger of letters, and keeps its own of what it rang.
//!
//! Exit codes: 0 a signal ended it after its round, 1 it could not start, 2 its mode is no mode,
//! 75 another doorbell works for this state directory.

mod state;
mod terminal;

use crate::log;
use crate::signals::{self, Stop};
use crate::EXIT_FAILED;
use state::State;
use std::fmt;
use std::fs::{File, OpenOptions, TryLockError};
use std::io::Read;
use std::os::unix::fs::{FileExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Duration;
use tabc_core::codex_thread;
use tabc_core::config::Config;
use tabc_core::consts::{EXIT_REFUSED, EXIT_TRY_AGAIN};
use tabc_core::environment::{self, StatePaths, DOORBELL_POLL_SEC};
use tabc_core::error::Fault;
use tabc_core::ledger::{bell, is_uuid, waiting, Bell, UnreadSender, Waiting};
use tabc_core::new_file::OWNER_ONLY;
use tabc_core::ring::ring_text;
use tabc_core::ring_ledger::{Mode, Outcome, RingLedger};
use tabc_core::{clock, say, state_home};

const LOCK_NAME: &str = "lock-doorbell";

/// The names of the two ledgers in what is told of them.
const LETTERS: &str = "letters";
const RINGS: &str = "rings";

/// Of rounds that fail one after the other, the first is told and then each so many.
const FAILED_TOLD_EACH: u64 = 60;

/// Why a round could not be made.
#[derive(Debug, Clone, PartialEq)]
pub struct Trouble {
    ledger: &'static str,
    fault: Fault,
}

impl Trouble {
    fn with(ledger: &'static str) -> impl Fn(Fault) -> Trouble {
        move |fault| Trouble { ledger, fault }
    }
}

impl fmt::Display for Trouble {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Trouble { ledger, fault } = self;
        let Fault { code, why } = fault;
        let code = code.map_or("-".to_string(), |code| code.to_string());
        write!(f, "ledger of {ledger}: {why} (code {code})")
    }
}

/// Why the doorbell did not start.
struct NotStarted(u8, String);

fn failed(e: impl fmt::Display) -> NotStarted {
    NotStarted(EXIT_FAILED, e.to_string())
}

/// Writes a line of the doorbell to the log.
fn tell(text: impl fmt::Display) {
    log::line(format_args!("{} [doorbell] {text}", clock::now_iso_seoul()));
}

/// Rings until a signal comes.
pub fn run() -> ExitCode {
    match start() {
        Ok((doorbell, stop)) => {
            doorbell.work(&stop);
            ExitCode::SUCCESS
        }
        Err(NotStarted(code, why)) => {
            tell(format_args!("{why} — not started"));
            ExitCode::from(code)
        }
    }
}

/// Shows what the doorbell of this state directory last wrote of itself.
pub fn show_state() -> ExitCode {
    let read = environment::state_paths()
        .map_err(|e| e.to_string())
        .and_then(|paths| state::read(&paths.dir));
    match read {
        Ok((text, is_working)) => {
            say::result(text);
            ExitCode::from(if is_working { 0 } else { EXIT_FAILED })
        }
        Err(why) => {
            say::problem(format_args!("failed: {why}"));
            ExitCode::from(EXIT_FAILED)
        }
    }
}

struct Doorbell {
    letters: PathBuf,
    rings: RingLedger,
    mode: Mode,
    interval: Duration,
    state: State,
    /// Held as long as the doorbell works.
    _lock: File,
}

fn start() -> Result<(Doorbell, Stop), NotStarted> {
    let stop = signals::hold().map_err(failed)?;
    let paths = environment::state_paths().map_err(failed)?;
    if let Some(changed) = state_home::prepare(&paths.dir).map_err(failed)? {
        tell(changed);
    }
    let interval = interval(&paths).map_err(failed)?;
    let mode = mode()?;
    let lock = hold(&paths.dir)?;
    let mut rings = RingLedger::new(&environment::doorbell_ledger(&paths.dir), mode);
    rings.prepare().map_err(failed)?;
    tell(format_args!(
        "started — mode={} interval={}s reads {} writes {}",
        mode.word(),
        interval.as_secs_f64(),
        paths.ledger.display(),
        rings.path().display()
    ));
    if let Err(e) = rings.started(&environment::doorbell_start()) {
        let trouble = Trouble::with(RINGS)(e);
        tell(format_args!(
            "🔴 the start is not noted, it goes on: {trouble}"
        ));
    }
    let doorbell = Doorbell {
        letters: paths.ledger,
        rings,
        mode,
        interval,
        state: State::new(&paths.dir, mode),
        _lock: lock,
    };
    Ok((doorbell, stop))
}

fn interval(paths: &StatePaths) -> Result<Duration, String> {
    let written = std::env::var_os(DOORBELL_POLL_SEC);
    Config::read(&paths.config)
        .and_then(|config| config.doorbell_poll_sec(DOORBELL_POLL_SEC, written.as_deref()))
        .map(Duration::from_secs_f64)
        .map_err(|e| format!("config error: {e}"))
}

fn mode() -> Result<Mode, NotStarted> {
    let written = environment::doorbell_mode().unwrap_or(Mode::Shadow.word().to_string());
    let written = written.trim().to_uppercase();
    [Mode::Shadow, Mode::Live]
        .into_iter()
        .find(|mode| mode.word() == written)
        .ok_or(NotStarted(
            EXIT_REFUSED,
            format!("unknown mode: {written} (SHADOW or LIVE)"),
        ))
}

/// Takes the state directory; locks its file for the doorbell and writes the number of this
/// process there. The file stays as it is when another process holds it.
fn hold(dir: &Path) -> Result<File, NotStarted> {
    let mut lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(OWNER_ONLY)
        .open(dir.join(LOCK_NAME))
        .map_err(failed)?;
    match lock.try_lock() {
        Ok(()) => {}
        Err(TryLockError::WouldBlock) => {
            let mut holder = String::new();
            let _ = lock.read_to_string(&mut holder);
            let holder = Some(holder.trim()).filter(|holder| !holder.is_empty());
            let dir = dir.display();
            let holder = holder.unwrap_or("unknown");
            return Err(NotStarted(
                EXIT_TRY_AGAIN,
                format!("already running for {dir} (pid {holder})"),
            ));
        }
        Err(TryLockError::Error(e)) => return Err(failed(e)),
    }
    let own = format!("{}\n", std::process::id());
    let written = lock
        .set_len(0)
        .and_then(|()| lock.write_all_at(own.as_bytes(), 0));
    written.map(|()| lock).map_err(failed)
}

impl Doorbell {
    fn work(mut self, stop: &Stop) {
        let why = loop {
            self.round_told();
            match stop.wait(self.interval) {
                Ok(None) => {}
                Ok(Some(signal)) => break format!("by signal {signal}"),
                Err(e) => break format!("waiting failed: {e}"),
            }
        };
        self.state.stop();
        tell(format_args!("stopped: {why}"));
    }

    fn round_told(&mut self) {
        match self.round() {
            Ok(()) => {
                let before = self.state.round_done();
                if before > 0 {
                    tell(format_args!(
                        "rounds work again, after {before} that failed"
                    ));
                }
            }
            Err(trouble) => {
                let why = trouble.to_string();
                // Noted when that ledger can be written.
                let _ = self.rings.round_failed(&why);
                let rounds = self.state.round_failed(trouble);
                if rounds == 1 || rounds.is_multiple_of(FAILED_TOLD_EACH) {
                    tell(format_args!("🔴 round failed, {rounds} in a row: {why}"));
                }
            }
        }
    }

    fn round(&mut self) -> Result<(), Trouble> {
        let waiting = waiting(&self.letters).map_err(Trouble::with(LETTERS))?;
        let to_ring = self.rings.round(waiting).map_err(Trouble::with(RINGS))?;
        for mail in to_ring {
            self.ring(&mail)?;
            self.state.beat();
        }
        Ok(())
    }

    /// Rings for the mail of one node, notes what came of it, and tells it when that is new. A
    /// node whose bell is the queue of a Codex thread is left out.
    fn ring(&mut self, mail: &Waiting) -> Result<(), Trouble> {
        let is_quiet = self.mode == Mode::Shadow && !mail.has_broadcast;
        let found = bell(&self.letters, &mail.node);
        if let Ok((_, Some(bell))) = &found {
            let is_codex = bell.adapter == codex_thread::ADAPTER;
            if is_codex && (is_uuid(&bell.target) || !is_quiet) {
                return Ok(());
            }
        }
        let rung = match (is_quiet, found) {
            (true, _) => Rung::without_route(Outcome::ShadowOnly),
            (false, Ok((senders, bell))) => deliver(&senders, bell),
            (false, Err(fault)) => {
                let trouble = Trouble::with(LETTERS)(fault);
                let node = &mail.node;
                tell(format_args!("the bell of {node} is not known: {trouble}"));
                Rung::without_route(Outcome::Unknown)
            }
        };
        let note = self.rings.rang(mail, rung.outcome);
        if note.map_err(Trouble::with(RINGS))? {
            tell(format_args!(
                "{} {} unread={} -> {} (adapter {}, {} matched)",
                self.mode.word(),
                mail.node,
                mail.letters.len(),
                rung.outcome.word(),
                rung.adapter,
                rung.fit.map_or("-".to_string(), |fit| fit.to_string())
            ));
        }
        Ok(())
    }
}

/// What came of ringing one bell: the outcome, the adapter and how many terminals fit, when that
/// is known.
struct Rung {
    outcome: Outcome,
    adapter: String,
    fit: Option<i64>,
}

impl Rung {
    fn without_route(outcome: Outcome) -> Rung {
        Rung {
            outcome,
            adapter: "-".to_string(),
            fit: None,
        }
    }
}

/// Types the line on these senders where the bell is.
fn deliver(senders: &[UnreadSender], bell: Option<Bell>) -> Rung {
    if senders.is_empty() {
        return Rung::without_route(Outcome::Stale);
    }
    let Some(line) = ring_text(senders) else {
        return Rung::without_route(Outcome::Unknown);
    };
    let Some(bell) = bell else {
        return Rung::without_route(Outcome::NotMine);
    };
    let (outcome, fit) = terminal::ring(&bell, &line);
    Rung {
        outcome,
        adapter: bell.adapter,
        fit,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn without_a_line_or_a_route_nothing_is_typed() {
        let sender = |name: &str| UnreadSender {
            sender: name.to_string(),
            tac_id: None,
            tac_name: None,
            count: 1,
        };
        let bell = || Bell {
            adapter: "beep".to_string(),
            target: "x".to_string(),
            enter: true,
        };
        for (senders, bell, want) in [
            (vec![], Some(bell()), Outcome::Stale),
            (vec![sender("")], Some(bell()), Outcome::Unknown),
            (vec![sender("a")], None, Outcome::NotMine),
            (vec![sender("a")], Some(bell()), Outcome::Unsupported),
        ] {
            assert_eq!(deliver(&senders, bell).outcome, want);
        }
    }
}
