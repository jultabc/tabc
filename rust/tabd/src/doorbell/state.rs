//! The file that shows whether the doorbell works: `doorbell.json` in the state directory. The
//! doorbell writes it, and it can be read when the doorbell is gone.

use super::Trouble;
use crate::log;
use serde_json::{json, Value};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};
use tabc_core::ring_ledger::Mode;
use tabc_core::{clock, expiry, new_file};

const NAME: &str = "doorbell.json";
const NEW_NAME: &str = "doorbell.json.new";

/// How long the file stays as it is while nothing changes.
pub const WRITE_AGAIN: Duration = Duration::from_secs(60);

/// How old the file of a doorbell that works can be: a few times `WRITE_AGAIN`.
const FRESH_SEC: f64 = 180.0;

/// The fields that this program also reads.
const AT: &str = "at";
const STOPPED: &str = "stopped_at";
const FAILING: &str = "failing";

pub struct State {
    dir: PathBuf,
    mode: Mode,
    round_at: Option<String>,
    failing: Option<Failing>,
    stopped: bool,
    written: Option<SystemTime>,
    is_told: bool,
    /// The threads of Codex of which it is not known whether our text was put there, and since
    /// when, in seconds since 1970.
    unknown: Vec<(String, f64)>,
}

/// Rounds that failed one after the other.
struct Failing {
    rounds: u64,
    since: String,
    last: Trouble,
}

impl State {
    pub fn new(dir: &Path, mode: Mode) -> State {
        State {
            dir: dir.to_path_buf(),
            mode,
            round_at: None,
            failing: None,
            stopped: false,
            written: None,
            is_told: false,
            unknown: Vec::new(),
        }
    }

    /// Notes that the doorbell is at work, in the middle of a round too.
    pub fn beat(&mut self) {
        // The clock that also goes on while the computer sleeps; it can be set back.
        let age = self.written.and_then(|at| at.elapsed().ok());
        if age.is_none_or(|age| age >= WRITE_AGAIN) {
            self.write();
        }
    }

    /// Notes a round that was made; returns how many failed right before it.
    pub fn round_done(&mut self) -> u64 {
        let is_first = self.round_at.replace(clock::now_iso()).is_none();
        let failed = self.failing.take().map_or(0, |failing| failing.rounds);
        match is_first || failed > 0 {
            true => self.write(),
            false => self.beat(),
        }
        failed
    }

    /// Notes a round that failed; returns how many did, one after the other.
    pub fn round_failed(&mut self, trouble: Trouble) -> u64 {
        let failing = self.failing.get_or_insert_with(|| Failing {
            rounds: 0,
            since: clock::now_iso(),
            last: trouble.clone(),
        });
        failing.rounds += 1;
        let is_new = failing.rounds == 1 || failing.last != trouble;
        failing.last = trouble;
        let rounds = failing.rounds;
        match is_new {
            true => self.write(),
            false => self.beat(),
        }
        rounds
    }

    /// Takes the threads of which it is not known now whether our text was put there.
    pub fn unknown(&mut self, threads: Vec<(String, f64)>) {
        if self.unknown != threads {
            self.unknown = threads;
            self.write();
        }
    }

    pub fn stop(&mut self) {
        self.stopped = true;
        self.write();
    }

    /// Writes the file whole. That it cannot be written is told once and stops nothing.
    fn write(&mut self) {
        let now = clock::now_iso();
        let failing = self.failing.as_ref().map(|failing| {
            json!({
                "rounds": failing.rounds,
                "since": failing.since,
                "ledger": failing.last.ledger,
                "code": failing.last.fault.code,
                "why": failing.last.fault.why,
            })
        });
        let unknown = self.unknown.iter().map(
            |(thread, since)| json!({"thread": thread, "since": clock::iso_utc(*since as i64)}),
        );
        let content = json!({
            "version": env!("CARGO_PKG_VERSION"),
            "pid": std::process::id(),
            "mode": self.mode.word(),
            AT: now,
            "round_at": self.round_at,
            "unknown_threads": unknown.collect::<Vec<_>>(),
            FAILING: failing,
            STOPPED: self.stopped.then_some(&now),
        });
        self.written = Some(SystemTime::now());
        let written = replace(&self.dir, format!("{content:#}\n").as_bytes());
        if let Err(e) = &written {
            if !self.is_told {
                log::line(format_args!("{NAME} cannot be written: {e}"));
            }
        }
        self.is_told = written.is_err();
    }
}

fn replace(dir: &Path, bytes: &[u8]) -> io::Result<()> {
    let new = dir.join(NEW_NAME);
    match fs::remove_file(&new) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
        _ => {}
    }
    new_file::make(&new, bytes)?;
    fs::rename(&new, dir.join(NAME))
}

/// Takes the state directory; returns a sentence on the doorbell and whether it works. The error
/// is a sentence too: there is no file, or it cannot be read.
pub fn read(dir: &Path) -> Result<(String, bool), String> {
    let path = dir.join(NAME);
    let unread = |why: String| format!("{} cannot be read: {why}", path.display());
    let bytes = fs::read(&path).map_err(|e| unread(e.to_string()))?;
    let state: Value = serde_json::from_slice(&bytes).map_err(|e| unread(e.to_string()))?;
    let at = state[AT].as_str().unwrap_or_default();
    let age = expiry::moment(at).map(|at| -clock::seconds_until(at));
    let age = age.ok_or_else(|| unread(format!("{AT} is no time")))?;
    let is_fresh = age.abs() < FRESH_SEC;
    let is_working = state[STOPPED].is_null() && state[FAILING].is_null() && is_fresh;
    let word = match (&state[STOPPED], &state[FAILING]) {
        (Value::String(at), _) => format!("stopped at {at}"),
        _ if age >= FRESH_SEC => format!("not running, last seen {age:.0} seconds ago"),
        _ if !is_fresh => format!("not known: last seen {:.0} seconds from now", -age),
        (_, Value::Null) => "running".to_string(),
        _ => "running, and its rounds fail".to_string(),
    };
    Ok((format!("doorbell {word}\n{state:#}"), is_working))
}
