//! The ledger of the doorbell (`doorbell_ring.db`): which letters it has seen, which bells it rang
//! with what outcome, which rounds it made and when it was started.

use crate::clock;
use crate::error::Fault;
use crate::kept_ledger::KeptLedger;
use crate::ledger::Waiting;
use rusqlite::{params, params_from_iter, Connection, Transaction, TransactionBehavior};
use std::collections::HashMap;
use std::fs;
use std::io;
use std::path::Path;
use std::time::{Duration, Instant};

const TABLES: &str = include_str!("ring_ledger.sql");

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
    /// The line was put into the queue of a Codex thread. The next two: what waits there was
    /// changed, and taken away.
    Queued,
    Updated,
    Deleted,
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
            Outcome::Queued => "QUEUED",
            Outcome::Updated => "UPDATED",
            Outcome::Deleted => "DELETED",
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
    Outcome::Queued.word(),
    Outcome::Updated.word(),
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

/// A round that began.
pub struct Round {
    /// The mail whose bell is to ring.
    pub to_ring: Vec<Waiting>,
    counts: Counts,
}

/// The row of a bell that is being rung.
pub struct Begun(i64);

pub struct RingLedger {
    ledger: KeptLedger,
    mode: Mode,
    noted: Option<(Counts, Instant)>,
    unknown_since: HashMap<String, Instant>,
}

impl RingLedger {
    pub fn new(path: &Path, mode: Mode) -> RingLedger {
        RingLedger {
            ledger: KeptLedger::new(path, TABLES),
            mode,
            noted: None,
            unknown_since: HashMap::new(),
        }
    }

    pub fn path(&self) -> &Path {
        self.ledger.path()
    }

    /// Makes the directory of the ledger when it is missing.
    pub fn prepare(&self) -> io::Result<()> {
        self.ledger
            .path()
            .parent()
            .map_or(Ok(()), fs::create_dir_all)
    }

    /// Notes that the doorbell was started, by this process.
    pub fn started(&mut self, start: &Start) -> Result<(), Fault> {
        let parent = std::os::unix::process::parent_id();
        self.ledger.open()?.execute(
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

    /// Reads what the bell rang for; when that fails, nobody may be told in this round.
    pub fn check(&mut self) -> Result<(), Fault> {
        let con = self.ledger.open()?;
        con.prepare_cached("SELECT 1 FROM rings LIMIT 1")?
            .exists([])?;
        Ok(())
    }

    /// Takes the unread mail of all nodes; notes the letters, and returns the round with the mail
    /// whose bell is to ring: some of it is newer than what the bell last rang for.
    pub fn look(&mut self, waiting: Vec<Waiting>) -> Result<Round, Fault> {
        let con = self.ledger.open()?;
        let tx = con.unchecked_transaction()?;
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
        tx.commit()?;
        let counts = [nodes, letters, to_ring.len()];
        Ok(Round { to_ring, counts })
    }

    /// Notes a round that was made to its end, unless one like it was noted within `ROUND_WAIT`.
    pub fn made(&mut self, round: &Round) -> Result<(), Fault> {
        let counts = round.counts;
        let is_noted = self
            .noted
            .is_some_and(|(before, at)| before == counts && at.elapsed() < ROUND_WAIT);
        if is_noted {
            return Ok(());
        }
        self.ledger.open()?.execute(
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
        self.noted = Some((counts, Instant::now()));
        Ok(())
    }

    /// Notes a round that failed. The ledger is opened anew, and a table that is missing is made.
    pub fn round_failed(&mut self, why: &str) -> Result<(), Fault> {
        self.noted = None;
        self.ledger.close();
        self.ledger.open()?.execute(
            "INSERT INTO rounds (at, mode, status, err) VALUES (?1, ?2, ?3, ?4)",
            [&clock::now_iso_seoul(), self.mode.word(), ROUND_FAILED, why],
        )?;
        Ok(())
    }

    /// Notes, before a terminal is written to, that it is not known what comes of it. When this
    /// fails, nothing may be written.
    pub fn will_ring(&mut self, mail: &Waiting) -> Result<Begun, Fault> {
        let con = self.ledger.open()?;
        self.note(&con, mail.until(), mail.letters.len(), Outcome::Unknown)?;
        Ok(Begun(con.last_insert_rowid()))
    }

    /// Notes what came of ringing the bell for this mail, in the place of what `will_ring` noted
    /// or anew when that is gone; false when it is known from before. The bell is waited for from
    /// now on when the outcome is unknown or cannot be noted.
    pub fn rang(&mut self, mail: &Waiting, begun: Begun, outcome: Outcome) -> Result<bool, Fault> {
        let noted = self.replace(mail, begun, outcome);
        if noted.is_err() || outcome == Outcome::Unknown {
            self.wait_for(mail);
        } else {
            self.unknown_since.remove(&mail.node);
        }
        noted
    }

    fn replace(&mut self, mail: &Waiting, begun: Begun, outcome: Outcome) -> Result<bool, Fault> {
        let con = self.ledger.open()?;
        // Waits here for another program that writes.
        let tx = Transaction::new_unchecked(&con, TransactionBehavior::Immediate)?;
        let is_known = self.is_known(&tx, mail.until(), outcome, Some(begun.0))?;
        if is_known {
            tx.execute("DELETE FROM rings WHERE id = ?1", [begun.0])?;
        } else {
            let changed = tx.execute(
                "UPDATE rings SET outcome = ?2, at = ?3 WHERE id = ?1",
                params![begun.0, outcome.word(), clock::now_iso_seoul()],
            )?;
            if changed == 0 {
                self.note(&tx, mail.until(), mail.letters.len(), outcome)?;
            }
        }
        tx.commit()?;
        Ok(!is_known)
    }

    /// Notes why no terminal is written to for this mail; false when that is known from before.
    pub fn left(&mut self, mail: &Waiting, outcome: Outcome) -> Result<bool, Fault> {
        let con = self.ledger.open()?;
        let is_known = self.is_known(&con, mail.until(), outcome, None)?;
        if !is_known {
            self.note(&con, mail.until(), mail.letters.len(), outcome)?;
        }
        if outcome == Outcome::Unknown {
            self.wait_for(mail);
        }
        Ok(!is_known)
    }

    /// Notes what came of the queue of a Codex thread for the mail of a node up to this delivery,
    /// unless that is known from before.
    pub fn queue_told(
        &mut self,
        (node, highest): (&str, i64),
        unread: usize,
        outcome: Outcome,
    ) -> Result<(), Fault> {
        let con = self.ledger.open()?;
        let is_known = self.is_known(&con, (node, highest), outcome, None)?;
        if !is_known {
            self.note(&con, (node, highest), unread, outcome)?;
        }
        Ok(())
    }

    /// The highest number of a delivery that the bell of a node rang for in this mode, or 0.
    pub fn rang_until(&mut self, node: &str) -> Result<i64, Fault> {
        let con = self.ledger.open()?;
        Ok(rang_until(&con, node, self.mode)?)
    }

    /// From now on this doorbell does not ring the bell of this node for `UNKNOWN_WAIT`. One that
    /// is started anew does.
    fn wait_for(&mut self, mail: &Waiting) {
        self.unknown_since.insert(mail.node.clone(), Instant::now());
    }

    /// Whether the outcome for this mail is noted in another row than `own`.
    fn is_known(
        &self,
        con: &Connection,
        (node, highest): (&str, i64),
        outcome: Outcome,
        own: Option<i64>,
    ) -> rusqlite::Result<bool> {
        con.query_row(
            "SELECT EXISTS (SELECT 1 FROM rings \
              WHERE recipient = ?1 AND high_id = ?2 AND mode = ?3 AND outcome = ?4 \
                AND id IS NOT ?5)",
            params![node, highest, self.mode.word(), outcome.word(), own],
            |r| r.get(0),
        )
    }

    fn note(
        &self,
        con: &Connection,
        (node, highest): (&str, i64),
        unread: usize,
        outcome: Outcome,
    ) -> rusqlite::Result<()> {
        con.execute(
            "INSERT INTO rings (recipient, high_id, unread, mode, outcome, at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![
                node,
                highest,
                unread as i64,
                self.mode.word(),
                outcome.word(),
                clock::now_iso_seoul()
            ],
        )?;
        Ok(())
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
fn rang_until(con: &Connection, node: &str, mode: Mode) -> rusqlite::Result<i64> {
    let places = vec!["?"; RANG.len()].join(", ");
    con.query_row(
        &format!(
            "SELECT coalesce(max(high_id), 0) FROM rings \
              WHERE recipient = ? AND mode = ? AND outcome IN ({places})"
        ),
        params_from_iter([node, mode.word()].into_iter().chain(RANG)),
        |r| r.get(0),
    )
}
