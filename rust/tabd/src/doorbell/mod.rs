//! `tabd doorbell`: rings the bell of every node that has unread mail it was not rung for yet. It
//! only reads the ledger of letters, and keeps its own of what it rang.
//!
//! Exit codes: 0 a signal ended it after its round, 1 it could not start, 2 its mode is no mode,
//! 75 another doorbell works for this state directory. It also ends with 1 when it can no longer
//! wait for a signal.

pub mod codex;
mod state;
mod terminal;

use crate::log;
use crate::signals::{self, Stop};
use crate::EXIT_FAILED;
use codex::Codex;
use state::State;
use std::collections::HashMap;
use std::fmt;
use std::fs::{File, OpenOptions, TryLockError};
use std::io::{self, Read};
use std::os::unix::fs::{FileExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, Instant};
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

/// The names of the ledgers in what is told of them.
const LETTERS: &str = "letters";
const RINGS: &str = "rings";
const RECEIPTS: &str = "receipts";

/// Of rounds that fail one after the other, the first is told and then each so many.
const FAILED_TOLD_EACH: u64 = 60;

/// How long a bell for which no terminal was found, or several, is not rung again.
const MISSED_WAIT: Duration = Duration::from_secs(30);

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
        Ok((doorbell, stop)) => ExitCode::from(doorbell.work(&stop)),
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
    codex: Codex,
    state: State,
    /// The bells that did not ring, by their node, and since when.
    missed: HashMap<String, (Bell, Instant)>,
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
        codex: Codex::new(&paths.dir, &paths.ledger),
        letters: paths.ledger,
        rings,
        mode,
        interval,
        state: State::new(&paths.dir, mode),
        missed: HashMap::new(),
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
    /// Makes rounds until a signal comes; returns the exit code.
    fn work(mut self, stop: &Stop) -> u8 {
        let (code, why) = loop {
            self.round_told();
            match self.rest(stop) {
                Ok(None) => {}
                Ok(Some(signal)) => break (0, format!("by signal {signal}")),
                Err(e) => break (EXIT_FAILED, format!("waiting failed: {e}")),
            }
        };
        self.state.stop();
        tell(format_args!("stopped: {why}"));
        code
    }

    /// Waits until the next round, and keeps the state fresh; returns the signal that came.
    fn rest(&mut self, stop: &Stop) -> io::Result<Option<i32>> {
        let began = Instant::now();
        loop {
            let left = self.interval.saturating_sub(began.elapsed());
            if left.is_zero() {
                return Ok(None);
            }
            if let Some(signal) = stop.wait(left.min(state::WRITE_AGAIN))? {
                return Ok(Some(signal));
            }
            self.state.beat();
        }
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

    /// Rings for every node that has new mail. A node whose bell cannot be read is not rung and
    /// nothing is noted of it; the others are rung, and the round is one that failed.
    fn round(&mut self) -> Result<(), Trouble> {
        self.rings.check().map_err(Trouble::with(RINGS))?;
        let told = self
            .codex
            .round(self.mode, &mut self.rings, &mut self.state);
        let waiting = waiting(&self.letters).map_err(Trouble::with(LETTERS))?;
        let round = self.rings.look(waiting).map_err(Trouble::with(RINGS))?;
        let mut first = told.err();
        for mail in &round.to_ring {
            match bell(&self.letters, &mail.node) {
                Ok((senders, bell)) => self.ring(mail, &senders, bell)?,
                Err(Fault { code, why }) => {
                    let why = format!("bell of {}: {why}", mail.node);
                    first.get_or_insert(Trouble::with(LETTERS)(Fault { code, why }));
                }
            }
            self.state.beat();
        }
        match first {
            Some(trouble) => Err(trouble),
            None => self.rings.made(&round).map_err(Trouble::with(RINGS)),
        }
    }

    /// Rings for the mail of one node, notes what came of it, and tells it when that is new. A
    /// node whose bell is the queue of a Codex thread is left out, and for `MISSED_WAIT` a bell
    /// that did not ring.
    fn ring(
        &mut self,
        mail: &Waiting,
        senders: &[UnreadSender],
        bell: Option<Bell>,
    ) -> Result<(), Trouble> {
        let is_quiet = self.mode == Mode::Shadow && !mail.has_broadcast;
        if let Some(bell) = &bell {
            let is_codex = bell.adapter == codex_thread::ADAPTER;
            if is_codex && (is_uuid(&bell.target) || !is_quiet) {
                return Ok(());
            }
        }
        let is_waited_for = |(missed, since): &(Bell, Instant)| {
            Some(missed) == bell.as_ref() && since.elapsed() < MISSED_WAIT
        };
        if self.missed.get(&mail.node).is_some_and(is_waited_for) {
            return Ok(());
        }
        let wanted = match is_quiet {
            true => Err(Outcome::ShadowOnly),
            false => to_type(senders, bell),
        };
        let (is_new, rung) = self.typed(mail, wanted).map_err(Trouble::with(RINGS))?;
        if is_new {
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

    /// Types the line where the bell is, or takes the outcome of a bell with none; notes what came
    /// of it, and returns that with whether it is new.
    fn typed(
        &mut self,
        mail: &Waiting,
        wanted: Result<(String, Bell), Outcome>,
    ) -> Result<(bool, Rung), Fault> {
        let (line, bell) = match wanted {
            Ok(wanted) => wanted,
            Err(outcome) => {
                let rung = Rung {
                    outcome,
                    adapter: "-".to_string(),
                    fit: None,
                };
                return Ok((self.rings.left(mail, outcome)?, rung));
            }
        };
        let begun = self.rings.will_ring(mail)?;
        let (outcome, fit) = terminal::ring(&bell, &line);
        let rung = Rung {
            outcome,
            adapter: bell.adapter.clone(),
            fit,
        };
        match outcome {
            Outcome::Gone | Outcome::Failed => {
                let since = Instant::now();
                self.missed.insert(mail.node.clone(), (bell, since))
            }
            _ => self.missed.remove(&mail.node),
        };
        Ok((self.rings.rang(mail, begun, outcome)?, rung))
    }
}

/// What came of ringing one bell: the outcome, the adapter and how many terminals fit, when that
/// is known.
struct Rung {
    outcome: Outcome,
    adapter: String,
    fit: Option<i64>,
}

/// The line on these senders and the bell to type it at, or the outcome when there is none.
fn to_type(senders: &[UnreadSender], bell: Option<Bell>) -> Result<(String, Bell), Outcome> {
    if senders.is_empty() {
        return Err(Outcome::Stale);
    }
    let line = ring_text(senders).ok_or(Outcome::Unknown)?;
    Ok((line, bell.ok_or(Outcome::NotMine)?))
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
            registered_at: "x".to_string(),
        };
        for (senders, bell, want) in [
            (vec![], Some(bell()), Outcome::Stale),
            (vec![sender("")], Some(bell()), Outcome::Unknown),
            (vec![sender("a")], None, Outcome::NotMine),
        ] {
            assert_eq!(to_type(&senders, bell), Err(want));
        }
    }
}
