//! The ledger of what was put into the queues of Codex threads (`codex_queue_receipts.db`): for
//! each thread the one text that waits there, its versions, and how far each node was told.

use crate::error::Fault;
use crate::kept_ledger::KeptLedger;
use rusqlite::types::{FromSql, FromSqlError, FromSqlResult, ValueRef};
use rusqlite::{
    named_params, params, Connection, OptionalExtension, Row, Transaction, TransactionBehavior,
};
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::Path;
use std::rc::Rc;
use std::time::{SystemTime, UNIX_EPOCH};

const TABLES: &str = include_str!("codex_receipts.sql");

const HEALTH: &str = "CREATE TABLE IF NOT EXISTS codex_diag_health (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    failures INTEGER NOT NULL,
    last_failure_at REAL
);";

/// The highest delivery of each node that a text tells of.
pub type Highs = BTreeMap<String, i64>;

/// Where a thread stands.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Phase {
    /// Seen for the first time.
    New,
    /// Nothing of ours waits.
    Idle,
    /// A text was to be put there, and what came of it is not known yet. The next two likewise.
    AddIntent,
    UpdateIntent,
    DeleteIntent,
    /// Our text waits.
    Held,
    /// Our text left the queue, and is in no turn.
    Gone,
    /// Several texts of an earlier version wait.
    Legacy,
    /// Whether our text was put there cannot be told.
    Unknown,
}

const PHASES: [(Phase, &str); 9] = [
    (Phase::New, "NEW"),
    (Phase::Idle, "IDLE"),
    (Phase::AddIntent, "ADD_INTENT"),
    (Phase::UpdateIntent, "UPDATE_INTENT"),
    (Phase::DeleteIntent, "DELETE_INTENT"),
    (Phase::Held, "HELD"),
    (Phase::Gone, "GONE"),
    (Phase::Legacy, "LEGACY"),
    (Phase::Unknown, "UNKNOWN"),
];

impl Phase {
    pub fn word(self) -> &'static str {
        let known = PHASES.iter().find(|(phase, _)| *phase == self);
        known.map_or("", |(_, word)| word)
    }
}

impl FromSql for Phase {
    fn column_result(value: ValueRef<'_>) -> FromSqlResult<Phase> {
        let written = value.as_str()?;
        let known = PHASES.iter().find(|(_, word)| *word == written);
        known
            .map(|(phase, _)| *phase)
            .ok_or_else(|| FromSqlError::Other(format!("no phase: {written}").into()))
    }
}

/// Something that was noted of a thread.
pub struct Event {
    pub kind: String,
    pub detail: String,
    /// In seconds since 1970.
    pub at: f64,
}

/// The row of a thread. Times are in seconds since 1970.
#[derive(Debug, Clone, PartialEq)]
pub struct Thread {
    pub id: String,
    pub phase: Phase,
    /// The number the next text gets.
    pub next_item: i64,
    /// The text that waits, or that waited last.
    pub held_item: Option<i64>,
    pub held_client_id: Option<String>,
    pub held_added_at: Option<f64>,
    /// The id the queue gave it.
    pub submission: Option<String>,
    pub body_hash: Option<String>,
    /// What is being done with it.
    pub intent_item: Option<i64>,
    pub intent_version: Option<i64>,
    pub intent_client_id: Option<String>,
    pub intent_added_at: Option<f64>,
    pub intent_reason: Option<String>,
    /// The kind of the last event that is noted once in a phase.
    pub noted: Option<String>,
    /// What the server refused last.
    pub refused: Option<String>,
    pub refused_at: Option<f64>,
}

impl Thread {
    fn of(row: &Row) -> rusqlite::Result<Thread> {
        Ok(Thread {
            id: row.get("thread_id")?,
            phase: row.get("phase")?,
            next_item: row.get("next_item_seq")?,
            held_item: row.get("held_item_seq")?,
            held_client_id: row.get("held_client_msg_id")?,
            held_added_at: row.get("held_added_at")?,
            submission: row.get("submission_id")?,
            body_hash: row.get("body_hash")?,
            intent_item: row.get("intent_item_seq")?,
            intent_version: row.get("intent_version")?,
            intent_client_id: row.get("intent_client_msg_id")?,
            intent_added_at: row.get("intent_added_at")?,
            intent_reason: row.get("intent_reason")?,
            noted: row.get("noted")?,
            refused: row.get("refused_hash")?,
            refused_at: row.get("refused_at")?,
        })
    }
}

/// How far one node was told in a thread.
#[derive(Debug, Clone, PartialEq)]
pub struct Told {
    pub node: String,
    pub until: i64,
    /// Before the text that waits.
    pub before: i64,
    /// The text that waits tells of its mail.
    pub in_item: bool,
    /// Its bell may ring in this thread.
    pub eligible: bool,
    /// The versions of a text up to this one do not count for the node: its bell was off since.
    pub fence: Option<(i64, i64)>,
    /// How far it may have been told by a text that is gone.
    pub gone_floor: Option<i64>,
}

impl Told {
    fn of(row: &Row) -> rusqlite::Result<Told> {
        let (item, version) = (row.get("fence_item_seq")?, row.get("fence_version")?);
        Ok(Told {
            node: row.get("node_id")?,
            until: row.get("notified")?,
            before: row.get("prev_notified")?,
            in_item: row.get("in_item")?,
            eligible: row.get("eligible")?,
            fence: Option::zip(item, version),
            gone_floor: row.get("gone_floor")?,
        })
    }

    /// Whether this version of a text counts for the node.
    pub fn counts(&self, item: i64, version: i64) -> bool {
        self.fence
            .is_none_or(|(fenced, until)| fenced != item || version > until)
    }
}

/// One version of a text that was to be put into a queue.
#[derive(Debug, Clone, PartialEq)]
pub struct Version {
    pub item: i64,
    pub version: i64,
    pub client_id: String,
    pub submission: Option<String>,
    pub text: String,
    pub highs: Highs,
    /// The server said that it did it.
    pub is_confirmed: bool,
}

impl Version {
    fn of(row: &Row) -> rusqlite::Result<Version> {
        let Written(highs) = row.get("highs")?;
        Ok(Version {
            item: row.get("item_seq")?,
            version: row.get("version")?,
            client_id: row.get("client_msg_id")?,
            submission: row.get("submission_id")?,
            text: row.get("text")?,
            highs,
            is_confirmed: row.get::<_, String>("state")? == CONFIRMED,
        })
    }
}

const INTENT: &str = "intent";
const CONFIRMED: &str = "confirmed";

/// The highs of a text as the ledger has them: JSON, spaced as Python writes it.
pub fn written(highs: &Highs) -> String {
    let pairs = highs
        .iter()
        .map(|(node, high)| format!("{}: {high}", Value::from(&**node)));
    format!("{{{}}}", pairs.collect::<Vec<_>>().join(", "))
}

/// The highs of a text in the ledger.
struct Written(Highs);

impl FromSql for Written {
    fn column_result(value: ValueRef<'_>) -> FromSqlResult<Written> {
        serde_json::from_str(value.as_str()?)
            .map(Written)
            .map_err(|e| FromSqlError::Other(e.into()))
    }
}

/// Seconds since 1970.
pub fn now() -> f64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.unwrap_or_default().as_secs_f64()
}

/// The ledger of receipts, open.
pub struct Receipts(Rc<Connection>);

impl Receipts {
    /// The ledger at this path, for `of`.
    pub fn kept(path: &Path) -> KeptLedger {
        KeptLedger::new(path, TABLES)
    }

    pub fn of(ledger: &mut KeptLedger) -> Result<Receipts, Fault> {
        Ok(Receipts(ledger.open()?))
    }

    /// Does all of this work or, when it fails, none. Other programs do not write meanwhile.
    pub fn change<T, E: From<Fault>>(&self, work: impl FnOnce() -> Result<T, E>) -> Result<T, E> {
        let begun = Transaction::new_unchecked(&self.0, TransactionBehavior::Immediate);
        let tx = begun.map_err(Fault::from)?;
        let done = work()?;
        tx.commit().map_err(Fault::from)?;
        Ok(done)
    }

    pub fn thread(&self, id: &str) -> Result<Option<Thread>, Fault> {
        Ok(self
            .0
            .prepare_cached("SELECT * FROM codex_threads WHERE thread_id = ?1")?
            .query_row([id], Thread::of)
            .optional()?)
    }

    /// The rows of all threads, in order of their ids.
    pub fn threads(&self) -> Result<Vec<Thread>, Fault> {
        Ok(self
            .0
            .prepare_cached("SELECT * FROM codex_threads ORDER BY thread_id")?
            .query_map([], Thread::of)?
            .collect::<rusqlite::Result<_>>()?)
    }

    /// The threads that are in another phase than this one.
    pub fn threads_not_in(&self, phase: Phase) -> Result<Vec<String>, Fault> {
        Ok(self
            .0
            .prepare_cached("SELECT thread_id FROM codex_threads WHERE phase != ?1")?
            .query_map([phase.word()], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?)
    }

    pub fn new_thread(&self, id: &str, phase: Phase) -> Result<(), Fault> {
        self.0.execute(
            "INSERT INTO codex_threads (thread_id, phase, updated_at) VALUES (?1, ?2, ?3)",
            params![id, phase.word(), now()],
        )?;
        Ok(())
    }

    pub fn save(&self, thread: &Thread) -> Result<(), Fault> {
        self.0
            .prepare_cached(
                "UPDATE codex_threads SET phase = :phase, next_item_seq = :next_item, \
            held_item_seq = :held_item, held_client_msg_id = :held_client_id, \
            held_added_at = :held_added_at, submission_id = :submission, body_hash = :body_hash, \
            intent_item_seq = :intent_item, intent_version = :intent_version, \
            intent_client_msg_id = :intent_client_id, intent_added_at = :intent_added_at, \
            intent_reason = :intent_reason, noted = :noted, refused_hash = :refused, \
            refused_at = :refused_at, updated_at = :now WHERE thread_id = :id",
            )?
            .execute(named_params! {
                ":id": thread.id,
                ":phase": thread.phase.word(),
                ":next_item": thread.next_item,
                ":held_item": thread.held_item,
                ":held_client_id": thread.held_client_id,
                ":held_added_at": thread.held_added_at,
                ":submission": thread.submission,
                ":body_hash": thread.body_hash,
                ":intent_item": thread.intent_item,
                ":intent_version": thread.intent_version,
                ":intent_client_id": thread.intent_client_id,
                ":intent_added_at": thread.intent_added_at,
                ":intent_reason": thread.intent_reason,
                ":noted": thread.noted,
                ":refused": thread.refused,
                ":refused_at": thread.refused_at,
                ":now": now(),
            })?;
        Ok(())
    }

    /// How far each node of a thread was told, ordered by node.
    pub fn told(&self, thread: &str) -> Result<Vec<Told>, Fault> {
        Ok(self
            .0
            .prepare_cached(
                "SELECT * FROM codex_thread_nodes WHERE thread_id = ?1 ORDER BY node_id",
            )?
            .query_map([thread], Told::of)?
            .collect::<rusqlite::Result<_>>()?)
    }

    /// Has a row for a node in a thread; one that is there stays as it is.
    pub fn has_node(&self, thread: &str, node: &str, eligible: bool) -> Result<(), Fault> {
        self.0
            .prepare_cached(
                "INSERT OR IGNORE INTO codex_thread_nodes (thread_id, node_id, eligible) \
         VALUES (?1, ?2, ?3)",
            )?
            .execute(params![thread, node, eligible])?;
        Ok(())
    }

    pub fn save_told(&self, thread: &str, told: &Told) -> Result<(), Fault> {
        self.0
            .prepare_cached(
                "UPDATE codex_thread_nodes SET notified = ?3, prev_notified = ?4, in_item = ?5, \
            eligible = ?6, fence_item_seq = ?7, fence_version = ?8, gone_floor = ?9 \
          WHERE thread_id = ?1 AND node_id = ?2",
            )?
            .execute(params![
                thread,
                told.node,
                told.until,
                told.before,
                told.in_item,
                told.eligible,
                told.fence.map(|(item, _)| item),
                told.fence.map(|(_, version)| version),
                told.gone_floor
            ])?;
        Ok(())
    }

    /// The versions of a text, oldest first.
    pub fn versions(&self, thread: &str, item: i64) -> Result<Vec<Version>, Fault> {
        Ok(self
            .0
            .prepare_cached(
                "SELECT * FROM codex_item_versions WHERE thread_id = ?1 AND item_seq = ?2 \
          ORDER BY version",
            )?
            .query_map(params![thread, item], Version::of)?
            .collect::<rusqlite::Result<_>>()?)
    }

    pub fn add_version(&self, thread: &str, one: &Version) -> Result<(), Fault> {
        let state = if one.is_confirmed { CONFIRMED } else { INTENT };
        self.0.execute(
            "INSERT INTO codex_item_versions (thread_id, item_seq, version, client_msg_id, \
            submission_id, text, highs, state, created_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params![
                thread,
                one.item,
                one.version,
                one.client_id,
                one.submission,
                one.text,
                written(&one.highs),
                state,
                now()
            ],
        )?;
        Ok(())
    }

    /// Notes that the server did what a version is for, and the id it gave, when it gave one.
    pub fn confirm_version(
        &self,
        thread: &str,
        (item, version): (i64, i64),
        submission: Option<&str>,
    ) -> Result<(), Fault> {
        self.0.execute(
            "UPDATE codex_item_versions \
            SET state = ?4, submission_id = coalesce(?5, submission_id) \
          WHERE thread_id = ?1 AND item_seq = ?2 AND version = ?3",
            params![thread, item, version, CONFIRMED, submission],
        )?;
        Ok(())
    }

    pub fn drop_version(&self, thread: &str, item: i64, version: i64) -> Result<(), Fault> {
        self.0.execute(
            "DELETE FROM codex_item_versions \
              WHERE thread_id = ?1 AND item_seq = ?2 AND version = ?3",
            params![thread, item, version],
        )?;
        Ok(())
    }

    /// Forgets all versions of a text.
    pub fn drop_item(&self, thread: &str, item: i64) -> Result<(), Fault> {
        self.0.execute(
            "DELETE FROM codex_item_versions WHERE thread_id = ?1 AND item_seq = ?2",
            params![thread, item],
        )?;
        Ok(())
    }

    /// Removes the versions of every text of a thread but this one.
    pub fn drop_versions_but(&self, thread: &str, item: Option<i64>) -> Result<(), Fault> {
        self.0.execute(
            "DELETE FROM codex_item_versions WHERE thread_id = ?1 AND item_seq IS NOT ?2",
            params![thread, item],
        )?;
        Ok(())
    }

    pub fn event(&self, thread: &str, kind: &str, detail: &str) -> Result<(), Fault> {
        self.0.execute(
            "INSERT INTO codex_thread_events (thread_id, kind, detail, at) VALUES (?1, ?2, ?3, ?4)",
            params![thread, kind, detail, now()],
        )?;
        Ok(())
    }

    /// The latest events of a thread, the newest first.
    pub fn events(&self, thread: &str, most: usize) -> Result<Vec<Event>, Fault> {
        let most = i64::try_from(most).unwrap_or(i64::MAX);
        Ok(self
            .0
            .prepare_cached(
                "SELECT kind, detail, at FROM codex_thread_events WHERE thread_id = ?1 \
          ORDER BY id DESC LIMIT ?2",
            )?
            .query_map(params![thread, most], |row| {
                Ok(Event {
                    kind: row.get("kind")?,
                    detail: row.get::<_, Option<String>>("detail")?.unwrap_or_default(),
                    at: row.get("at")?,
                })
            })?
            .collect::<rusqlite::Result<_>>()?)
    }

    pub fn has_event(&self, thread: &str, kind: &str, detail: &str) -> Result<bool, Fault> {
        Ok(self.0.query_row(
            "SELECT EXISTS (SELECT 1 FROM codex_thread_events \
          WHERE thread_id = ?1 AND kind = ?2 AND detail = ?3)",
            [thread, kind, detail],
            |row| row.get(0),
        )?)
    }

    /// The threads of which it is not known whether our text was put there, and since when.
    pub fn unknown(&self) -> Result<Vec<(String, f64)>, Fault> {
        Ok(self
            .0
            .prepare_cached(
                "SELECT thread_id, coalesce(intent_added_at, updated_at) FROM codex_threads \
          WHERE phase = ?1 ORDER BY thread_id",
            )?
            .query_map([Phase::Unknown.word()], |row| {
                Ok((row.get(0)?, row.get(1)?))
            })?
            .collect::<rusqlite::Result<_>>()?)
    }

    /// How often the diary could not be written, and when that last was, as `save_health` notes it.
    pub fn health(&self) -> Result<(i64, Option<f64>), Fault> {
        if !self.0.table_exists(None, "codex_diag_health")? {
            return Ok((0, None));
        }
        let read = "SELECT failures, last_failure_at FROM codex_diag_health WHERE id = 1";
        let row = self
            .0
            .query_row(read, [], |row| Ok((row.get(0)?, row.get(1)?)));
        Ok(row.optional()?.unwrap_or((0, None)))
    }

    /// Notes how often the diary could not be written, and when that last was.
    pub fn save_health(&self, failures: i64, last_at: Option<f64>) -> Result<(), Fault> {
        self.0.execute_batch(HEALTH)?;
        self.0.execute(
            "INSERT OR REPLACE INTO codex_diag_health (id, failures, last_failure_at) \
         VALUES (1, ?1, ?2)",
            params![failures, last_at],
        )?;
        Ok(())
    }

    /// The ids in the queue of a thread that version 0.2.10 noted for its texts.
    pub fn old_submissions(&self, thread: &str) -> Result<Vec<String>, Fault> {
        if !self.0.table_exists(None, "codex_queue_receipts")? {
            return Ok(Vec::new());
        }
        Ok(self
            .0
            .prepare_cached(
                "SELECT submission_id FROM codex_queue_receipts \
          WHERE thread_id = ?1 AND state = 'QUEUED' AND submission_id IS NOT NULL",
            )?
            .query_map([thread], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ledger() -> Receipts {
        Receipts::of(&mut Receipts::kept(Path::new(":memory:"))).unwrap()
    }

    #[test]
    fn a_thread_and_its_nodes_come_back_as_they_were_saved() {
        let con = ledger();
        assert_eq!(con.thread("t").unwrap(), None);
        for (phase, word) in PHASES {
            con.0.execute("DELETE FROM codex_threads", []).unwrap();
            con.new_thread("t", phase).unwrap();
            let written: String = con
                .0
                .query_row("SELECT phase FROM codex_threads", [], |row| row.get(0))
                .unwrap();
            assert_eq!((phase.word(), &*written), (word, word));
            assert_eq!(con.threads_not_in(phase).unwrap(), [""; 0]);
        }
        let mut one = con.thread("t").unwrap().unwrap();
        one.phase = Phase::Held;
        one.next_item = 3;
        one.held_item = Some(2);
        one.held_client_id = Some("c".into());
        one.held_added_at = Some(1.5);
        one.submission = Some("s".into());
        one.body_hash = Some("b".into());
        one.intent_item = Some(4);
        one.intent_version = Some(5);
        one.intent_client_id = Some("d".into());
        one.intent_added_at = Some(2.5);
        one.intent_reason = Some("r".into());
        one.noted = Some("n".into());
        one.refused = Some("f".into());
        one.refused_at = Some(3.5);
        con.save(&one).unwrap();
        assert_eq!(con.thread("t").unwrap(), Some(one));
        assert_eq!(con.threads_not_in(Phase::Idle).unwrap(), ["t"]);

        con.has_node("t", "b", true).unwrap();
        con.has_node("t", "a", false).unwrap();
        con.has_node("t", "a", true).unwrap();
        let mut both = con.told("t").unwrap();
        let seen: Vec<_> = both.iter().map(|one| (&*one.node, one.eligible)).collect();
        assert_eq!(seen, [("a", false), ("b", true)]);
        let first = &mut both[0];
        (first.until, first.before, first.in_item) = (7, 6, true);
        (first.fence, first.gone_floor) = (Some((2, 3)), Some(0));
        con.save_told("t", first).unwrap();
        assert_eq!(con.told("t").unwrap(), both);
        let counted = [(2, 3), (2, 4), (3, 1)].map(|(item, version)| both[0].counts(item, version));
        assert_eq!(counted, [false, true, true]);
    }

    #[test]
    fn a_phase_that_is_not_known_is_no_phase() {
        let con = ledger();
        con.new_thread("t", Phase::New).unwrap();
        con.0
            .execute("UPDATE codex_threads SET phase = 'LATER'", [])
            .unwrap();
        let why = con.thread("t").unwrap_err().why;
        assert!(why.contains("LATER"), "{why}");
    }

    #[test]
    fn versions_are_kept_confirmed_and_dropped() {
        let con = ledger();
        let version = |item, version| Version {
            item,
            version,
            client_id: "c".into(),
            submission: None,
            text: "x".into(),
            highs: Highs::from([("b".into(), 2), ("a".into(), 1)]),
            is_confirmed: false,
        };
        for (item, n) in [(1, 1), (2, 2), (2, 1), (2, 3)] {
            con.add_version("t", &version(item, n)).unwrap();
        }
        let highs: String = con
            .0
            .query_row("SELECT highs FROM codex_item_versions", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(highs, r#"{"a": 1, "b": 2}"#);
        con.confirm_version("t", (2, 1), Some("s")).unwrap();
        con.confirm_version("t", (2, 1), None).unwrap();
        con.drop_version("t", 2, 3).unwrap();
        con.drop_versions_but("t", Some(2)).unwrap();
        assert_eq!(con.versions("t", 1).unwrap(), []);
        let mut first = version(2, 1);
        (first.is_confirmed, first.submission) = (true, Some("s".into()));
        assert_eq!(con.versions("t", 2).unwrap(), [first, version(2, 2)]);
        con.drop_versions_but("t", None).unwrap();
        assert_eq!(con.versions("t", 2).unwrap(), []);
    }

    #[test]
    fn events_and_the_receipts_of_an_earlier_version_are_found() {
        let con = ledger();
        con.event("t", "K", "d").unwrap();
        let found = [("t", "K", "d"), ("t", "K", "e"), ("u", "K", "d")]
            .map(|(thread, kind, detail)| con.has_event(thread, kind, detail).unwrap());
        assert_eq!(found, [true, false, false]);
        assert_eq!(con.old_submissions("t").unwrap(), [""; 0]);
        con.0.execute_batch(
            "CREATE TABLE codex_queue_receipts (thread_id, state, submission_id); \
             INSERT INTO codex_queue_receipts VALUES \
                ('t', 'QUEUED', 'a'), ('t', 'QUEUED', NULL), ('t', 'DONE', 'b'), ('u', 'QUEUED', 'c')",
        )
        .unwrap();
        assert_eq!(con.old_submissions("t").unwrap(), ["a"]);
    }

    #[test]
    fn a_change_that_fails_leaves_nothing() {
        let con = ledger();
        let failed: Result<(), Fault> = con.change(|| {
            con.new_thread("t", Phase::New)?;
            con.event("t", "K", "")?;
            con.new_thread("t", Phase::New)
        });
        assert!(failed.is_err());
        assert_eq!(con.thread("t").unwrap(), None);
        con.change(|| con.new_thread("t", Phase::New)).unwrap();
        assert!(!con.has_event("t", "K", "").unwrap());
        assert!(con.thread("t").unwrap().is_some());
    }
}
