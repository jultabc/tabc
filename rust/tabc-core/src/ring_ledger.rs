//! The ledger of the doorbell (`doorbell_ring.db`): which letters it has seen, which bells it rang
//! with what outcome, which rounds it made and when it was started.

use crate::clock;
use crate::error::Fault;
use crate::ledger::Waiting;
use rusqlite::config::DbConfig;
use rusqlite::{params, params_from_iter, Connection, OptionalExtension, Transaction};
use std::collections::HashMap;
use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const TABLES: &str = include_str!("ring_ledger.sql");

/// How long a use of the ledger waits for another program that holds it.
const BUSY_WAIT: Duration = Duration::from_secs(5);

/// How long a bell with an unknown outcome is not rung again.
const UNKNOWN_WAIT: Duration = Duration::from_secs(30);

/// How long a round like the one before it is not noted.
const ROUND_WAIT: Duration = Duration::from_secs(60);

const ROUND_OK: &str = "OK";
const ROUND_FAILED: &str = "ERROR";

/// What came of ringing one bell.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Outcome {
    /// One terminal was found and written to.
    Success,
    /// The line was typed and Enter failed.
    TextOnly,
    /// Only noted, as the mode wants.
    ShadowOnly,
    /// Several terminals fit, and none was written to.
    Failed,
    /// It is not known whether something was written.
    Unknown,
    /// Nothing is unread any more.
    Stale,
    /// The node has no route here.
    NotMine,
    /// The terminal of the route is not there.
    Gone,
    /// The route has an adapter this program does not know.
    Unsupported,
}

impl Outcome {
    /// The word for it in the ledger.
    pub const fn word(self) -> &'static str {
        match self {
            Outcome::Success => "SUCCESS",
            Outcome::TextOnly => "TEXT_ONLY",
            Outcome::ShadowOnly => "SHADOW_ONLY",
            Outcome::Failed => "FAILED",
            Outcome::Unknown => "UNKNOWN",
            Outcome::Stale => "STALE",
            Outcome::NotMine => "NOT_MINE",
            Outcome::Gone => "GONE",
            Outcome::Unsupported => "UNSUPPORTED",
        }
    }
}

/// The words of the outcomes after which a node is not rung for the same letters again. The words
/// that are written here are in ledgers of earlier versions.
const RANG: [&str; 6] = [
    Outcome::Success.word(),
    Outcome::TextOnly.word(),
    Outcome::ShadowOnly.word(),
    "SUCCESS_LEGACY",
    "QUEUED",
    "UPDATED",
];

/// The doorbell only notes what it would ring, or rings.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Mode {
    Shadow,
    Live,
}

impl Mode {
    pub fn word(self) -> &'static str {
        match self {
            Mode::Shadow => "SHADOW",
            Mode::Live => "LIVE",
        }
    }
}

/// Who started the doorbell, as far as it is known.
#[derive(Debug, Default)]
pub struct Start {
    pub user: Option<String>,
    pub by: Option<String>,
    pub why: Option<String>,
}

/// The number of nodes with unread mail, of their letters, and of the bells to ring.
type Counts = [usize; 3];

/// The file is opened for each use, so that it can be replaced while the doorbell runs.
pub struct RingLedger {
    path: PathBuf,
    mode: Mode,
    /// The device and number of the file that has the tables.
    made: Option<(u64, u64)>,
    noted: Option<(Counts, Instant)>,
    unknown_since: HashMap<String, Instant>,
}

impl RingLedger {
    pub fn new(path: &Path, mode: Mode) -> RingLedger {
        RingLedger {
            path: path.to_path_buf(),
            mode,
            made: None,
            noted: None,
            unknown_since: HashMap::new(),
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    fn open(&mut self) -> rusqlite::Result<Connection> {
        let file = |path: &Path| fs::metadata(path).map(|file| (file.dev(), file.ino()));
        let con = Connection::open(&self.path)?;
        con.busy_timeout(BUSY_WAIT)?;
        // The files beside the ledger stay, and other programs can open it read-only.
        con.set_db_config(DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, true)?;
        let now = file(&self.path).ok();
        if now.is_none() || self.made != now {
            con.query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))?;
            con.execute_batch(TABLES)?;
            self.made = now;
        }
        Ok(con)
    }

    /// Makes the directory of the ledger when it is missing.
    pub fn prepare(&self) -> io::Result<()> {
        self.path.parent().map_or(Ok(()), fs::create_dir_all)
    }

    /// Notes that the doorbell was started, by this process.
    pub fn started(&mut self, start: &Start) -> Result<(), Fault> {
        let parent = std::os::unix::process::parent_id();
        self.open()?.execute(
            "INSERT INTO starts (at, mode, pid, ppid, os_user, by_who, why) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                clock::now_iso_seoul(),
                self.mode.word(),
                std::process::id(),
                parent,
                start.user,
                start.by,
                start.why
            ],
        )?;
        Ok(())
    }

    /// Takes the unread mail of all nodes; notes the letters and the round, and returns the mail
    /// whose bell is to ring: some of it is newer than what the bell last rang for.
    pub fn round(&mut self, waiting: Vec<Waiting>) -> Result<Vec<Waiting>, Fault> {
        let mut con = self.open()?;
        let tx = con.transaction()?;
        note_letters(&tx, &waiting)?;
        let nodes = waiting.len();
        let letters = waiting.iter().map(|one| one.letters.len()).sum();
        let mut to_ring = Vec::new();
        for one in waiting {
            let since = self.unknown_since.get(&one.node);
            let is_waited_for = since.is_some_and(|since| since.elapsed() < UNKNOWN_WAIT);
            if !is_waited_for && one.highest > rang_until(&tx, &one.node, self.mode)? {
                to_ring.push(one);
            }
        }
        let counts = [nodes, letters, to_ring.len()];
        let is_noted = self
            .noted
            .is_some_and(|(before, at)| before == counts && at.elapsed() < ROUND_WAIT);
        if !is_noted {
            tx.execute(
                "INSERT INTO rounds (at, mode, status, recipients, unread, would_ring) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![
                    clock::now_iso_seoul(),
                    self.mode.word(),
                    ROUND_OK,
                    counts[0] as i64,
                    counts[1] as i64,
                    counts[2] as i64
                ],
            )?;
        }
        tx.commit()?;
        if !is_noted {
            self.noted = Some((counts, Instant::now()));
        }
        Ok(to_ring)
    }

    /// Notes a round that failed.
    pub fn round_failed(&mut self, why: &str) -> Result<(), Fault> {
        self.noted = None;
        self.open()?.execute(
            "INSERT INTO rounds (at, mode, status, err) VALUES (?1, ?2, ?3, ?4)",
            [&clock::now_iso_seoul(), self.mode.word(), ROUND_FAILED, why],
        )?;
        Ok(())
    }

    /// Notes what came of ringing the bell for this mail; false when that is noted already.
    pub fn rang(&mut self, mail: &Waiting, outcome: Outcome) -> Result<bool, Fault> {
        match outcome {
            Outcome::Unknown => self.unknown_since.insert(mail.node.clone(), Instant::now()),
            _ => self.unknown_since.remove(&mail.node),
        };
        let mode = self.mode.word();
        let con = self.open()?;
        let known = con
            .query_row(
                "SELECT 1 FROM rings \
                  WHERE recipient = ?1 AND high_id = ?2 AND mode = ?3 AND outcome = ?4 LIMIT 1",
                params![mail.node, mail.highest, mode, outcome.word()],
                |_| Ok(()),
            )
            .optional()?;
        if known.is_some() {
            return Ok(false);
        }
        con.execute(
            "INSERT INTO rings (recipient, high_id, unread, mode, outcome, at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![
                mail.node,
                mail.highest,
                mail.letters.len() as i64,
                mode,
                outcome.word(),
                clock::now_iso_seoul()
            ],
        )?;
        Ok(true)
    }
}

fn note_letters(tx: &Transaction, waiting: &[Waiting]) -> rusqlite::Result<()> {
    let now = clock::now_iso_seoul();
    let mut note = tx.prepare(
        "INSERT OR IGNORE INTO observations (recipient, message_id, first_seen_at) \
         VALUES (?1, ?2, ?3)",
    )?;
    for one in waiting {
        for letter in &one.letters {
            note.execute([&one.node, letter, &now])?;
        }
    }
    Ok(())
}

/// The highest number of a delivery that the bell of a node rang for in this mode, or 0.
fn rang_until(tx: &Transaction, node: &str, mode: Mode) -> rusqlite::Result<i64> {
    let places = vec!["?"; RANG.len()].join(", ");
    tx.query_row(
        &format!(
            "SELECT coalesce(max(high_id), 0) FROM rings \
              WHERE recipient = ? AND mode = ? AND outcome IN ({places})"
        ),
        params_from_iter([node, mode.word()].into_iter().chain(RANG)),
        |r| r.get(0),
    )
}
