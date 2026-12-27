//! One round of one thread: what waits in its queue is made to be what is wanted there.
//!
//! What is asked of the server is noted in the ledger of receipts before, and what came of it
//! after. When no answer came, the queue and the turns are looked through for our text, and it is
//! not put there again.

mod ask;
mod change;
mod old;
mod recover;

use super::diary::Record;
use super::owners::Owners;
use super::server::{Item, Server};
use super::wanted::{Mail, Stop, Wanted, DELETION};
use super::CallError;
use crate::doorbell::{Trouble, RECEIPTS, RINGS};
pub use change::no_intent;
use change::*;
use serde_json::Value;
use std::collections::HashMap;
use std::fmt;
use std::ops::ControlFlow::{Break, Continue};
use std::time::{Duration, Instant};
use tabc_core::canonical::hex_sha256;
use tabc_core::clock::iso_millis;
use tabc_core::codex_receipts::{now, Highs, Phase, Receipts, Thread, Told, Version};
use tabc_core::error::Fault;
use tabc_core::random;
use tabc_core::ring_ledger::{Outcome, RingLedger};

/// What the ids of our texts begin with.
const OURS: &str = "tabc-";

/// The last line of a text: `[tabc <item>.<version>]`.
const TAG: [&str; 2] = ["[tabc ", "]"];

/// How long what the server refused is not asked of it again, in seconds.
const REFUSED_WAIT: f64 = 600.0;

/// How long a text waits before its thread is loaded, in seconds.
const RESUMED_AFTER: f64 = 180.0;

/// How long a text of which it is not known whether it was put there is not looked for again.
const UNKNOWN_WAIT: Duration = Duration::from_secs(60);

/// By how much the clock of the server may be behind, in seconds.
const CLOCK_APART: f64 = 1.0;

/// What the server answers for a thread that another program writes to.
const OTHER_WRITER: (i64, &str) = (-32600, "active writer");

/// Kinds of events in the ledger of receipts.
const RESUME_TRY: &str = "RESUME_TRY";
const RESUME_OK: &str = "RESUME_OK";
const RESUME_REFUSED: &str = "RESUME_REFUSED";
const RESUME_ERROR: &str = "RESUME_ERROR";
const ADD_REFUSED: &str = "ADD_REFUSED";
const UPDATE_REFUSED: &str = "UPDATE_REFUSED";
const DELETE_REFUSED: &str = "DELETE_REFUSED";

/// How a round of a thread ended, in a word.
pub type Word = &'static str;
pub const HELD: Word = "held";
const REFUSED: Word = "refused";
const UNKNOWN: Word = "unknown";
const IDLE: Word = "idle";
const GONE: Word = "gone";

/// Why the server did not do something: its kind, and the code it gave.
#[derive(Clone)]
pub struct Why(pub &'static str, pub Option<i64>);

const NOT_DELETED: Why = Why("deleted_false", None);

impl From<&CallError> for Why {
    fn from(e: &CallError) -> Why {
        match e {
            CallError::Refused { code, .. } => Why(REFUSED, Some(*code)),
            CallError::Unavailable(why) => Why(why.word(), None),
        }
    }
}

impl Why {
    pub fn fields(&self) -> [(&'static str, Value); 2] {
        [
            ("reason_class", self.0.into()),
            ("error_code", self.1.into()),
        ]
    }
}

impl fmt::Display for Why {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.1 {
            None => write!(f, "{}", self.0),
            Some(code) => write!(f, "{} {code}", self.0),
        }
    }
}

impl From<Fault> for Stop {
    fn from(fault: Fault) -> Stop {
        Stop::Broken(Trouble::with(RECEIPTS)(fault))
    }
}

/// What every thread of a round is given.
pub struct Given<'a> {
    pub receipts: &'a Receipts,
    pub owners: &'a Owners,
    pub mail: &'a Mail<'a>,
    pub open: &'a dyn Fn() -> Result<Server, CallError>,
    /// Whether a thread is loaded when a text waits there for long.
    pub resumes: bool,
}

/// What stays from one round to the next.
pub struct Kept<'a> {
    pub rings: &'a mut RingLedger,
    /// When the threads that are unknown were last looked through.
    pub looked: &'a mut HashMap<String, Instant>,
}

pub struct Step<'a> {
    given: &'a Given<'a>,
    kept: Kept<'a>,
    id: &'a str,
    /// What was done, for the diary.
    pub records: Vec<Record>,
    /// Why nothing was to be told in this round.
    pub quiet: Option<&'static str>,
}

impl<'a> Step<'a> {
    pub fn new(given: &'a Given<'a>, kept: Kept<'a>, id: &'a str) -> Step<'a> {
        Step {
            given,
            kept,
            id,
            records: Vec::new(),
            quiet: None,
        }
    }

    pub fn make(&mut self) -> Result<Word, Stop> {
        if !self.given.owners.claim(self.id).map_err(no_owner)? {
            return self.not_owner();
        }
        let wanted = self.given.mail.wanted(self.id)?;
        let phase = self.given.receipts.thread(self.id)?.map(|row| row.phase);
        match phase {
            Some(Phase::Idle) if self.is_told(&wanted)? => return Ok(IDLE),
            Some(Phase::Unknown) if !self.is_to_look() => {
                self.quiet = Some("unknown_wait");
                return Ok(UNKNOWN);
            }
            _ => {}
        }
        let began = Instant::now();
        let mut server = (self.given.open)().inspect_err(|e| {
            if matches!(e, CallError::Unavailable(_)) {
                self.note_call("connect", began, Err(e), None);
            }
        })?;
        self.reconcile(&wanted, &mut server)
    }

    fn not_owner(&mut self) -> Result<Word, Stop> {
        let owner = self.given.owners.of(self.id).map_err(no_owner)?;
        if self.given.receipts.thread(self.id)?.is_none() {
            self.begin(Phase::Idle)?;
        }
        self.change(|to, row| to.note_once(row, "NOT_OWNER", owner.as_deref().unwrap_or("")))?;
        self.quiet = Some("not_owner");
        Ok("not-owner")
    }

    fn is_to_look(&mut self) -> bool {
        let last = self.kept.looked.get(self.id);
        let is_due = last.is_none_or(|last| last.elapsed() >= UNKNOWN_WAIT);
        if is_due {
            let id = self.id.to_string();
            self.kept.looked.insert(id, Instant::now());
        }
        is_due
    }

    /// Whether nothing is to be asked of the server for a thread where nothing of ours waits.
    fn is_told(&mut self, wanted: &Wanted) -> Result<bool, Stop> {
        self.has_nodes()?;
        self.fence()?;
        self.quiet = if wanted.body.is_none() {
            Some(self.given.mail.why_silent(self.id))
        } else if !self.is_new(wanted, |told| told.until)? {
            Some("already_notified")
        } else if self.is_held_back(&wanted.key())? {
            Some("refusal_hold")
        } else {
            None
        };
        Ok(self.quiet.is_some())
    }

    fn reconcile(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        if self.given.receipts.thread(self.id)?.is_none() {
            self.begin(Phase::New)?;
        }
        self.has_nodes()?;
        let first = match self.row()?.phase {
            Phase::New => Some(self.adopt(server)?),
            Phase::Legacy => Some(self.clear_old(server)?),
            _ => None,
        };
        let phase = self.row()?.phase;
        if let Some(word) = first.filter(|_| phase != Phase::Idle) {
            return Ok(word);
        }
        if matches!(
            phase,
            Phase::AddIntent | Phase::UpdateIntent | Phase::DeleteIntent | Phase::Unknown
        ) {
            let word = self.recover(wanted, server)?;
            self.fence()?;
            return Ok(word);
        }
        self.fence()?;
        self.act(wanted, server)
    }

    // The ledger of receipts.

    fn row(&self) -> Result<Thread, Stop> {
        Ok(row_of(self.given.receipts, self.id)?)
    }

    fn begin(&mut self, phase: Phase) -> Result<(), Stop> {
        self.given.receipts.new_thread(self.id, phase)?;
        let fields = vec![("phase_after", phase.word().into())];
        self.records.push(self.record("phase", fields));
        Ok(())
    }

    /// Changes the row of the thread and what belongs to it, all or nothing. The records of a
    /// change that was made go to the diary.
    fn change<T>(
        &mut self,
        work: impl FnOnce(&mut Change, &mut Thread) -> Result<T, Stop>,
    ) -> Result<T, Stop> {
        let receipts = self.given.receipts;
        let mut change = Change {
            receipts,
            owners: self.given.owners,
            id: self.id,
            refused: None,
        };
        let (done, before, row) = receipts.change(|| {
            let mut row = row_of(receipts, self.id)?;
            let before = row.clone();
            let done = work(&mut change, &mut row)?;
            if row != before {
                receipts.save(&row)?;
            }
            Ok::<_, Stop>((done, before, row))
        })?;
        if row.phase != before.phase {
            let mut fields = vec![
                ("phase_before", before.phase.word().into()),
                ("phase_after", row.phase.word().into()),
            ];
            fields.extend(item_fields(&row));
            self.records.push(self.record("phase", fields));
        }
        if let Some((kind, relist, retry_at, why)) = change.refused {
            self.note_refusal(kind, relist, Some(retry_at), &why);
        }
        Ok(done)
    }

    /// Has a row for each node that is told here.
    fn has_nodes(&self) -> Result<(), Stop> {
        let (receipts, mail) = (self.given.receipts, self.given.mail);
        let told = receipts.told(self.id)?;
        for one in mail.nodes_of(self.id) {
            if !told.iter().any(|told| told.node == one.node) {
                receipts.has_node(self.id, &one.node, mail.is_eligible(&one.node, self.id))?;
            }
        }
        Ok(())
    }

    /// Follows the bells that were turned on or off. For a node whose bell is on again, what our
    /// text told before does not count, unless it still tells of it.
    fn fence(&mut self) -> Result<(), Stop> {
        let (id, mail) = (self.id, self.given.mail);
        let phase = self.row()?.phase;
        if !matches!(phase, Phase::Idle | Phase::Held | Phase::Gone) {
            return Ok(());
        }
        let told = self.given.receipts.told(id)?;
        if (told.iter()).all(|told| told.eligible == mail.is_eligible(&told.node, id)) {
            return Ok(());
        }
        self.change(|to, row| {
            let versions = to.versions(row.held_item)?;
            let last = versions.last().map(|one| (one.item, one.version));
            for mut told in to.receipts.told(id)? {
                let is_eligible = mail.is_eligible(&told.node, id);
                if is_eligible == told.eligible {
                    continue;
                }
                told.eligible = is_eligible;
                if is_eligible && !may_tell(&told.node, &versions) {
                    told.until = 0;
                    told.fence = last;
                    if row.phase == Phase::Gone {
                        told.gone_floor = Some(0);
                    }
                }
                to.receipts.save_told(id, &told)?;
            }
            Ok(())
        })
    }

    /// Whether some mail is newer than what its node was told, as `floor` has that.
    fn is_new(&self, wanted: &Wanted, floor: impl Fn(&Told) -> i64) -> Result<bool, Stop> {
        let told = self.given.receipts.told(self.id)?;
        Ok(wanted.highs.iter().any(|(node, high)| {
            let told = told.iter().find(|told| told.node == *node);
            *high > told.map_or(0, &floor)
        }))
    }

    fn is_held_back(&self, key: &str) -> Result<bool, Stop> {
        let row = self.row()?;
        let is_recent = now() - row.refused_at.unwrap_or(0.0) < REFUSED_WAIT;
        Ok(is_recent && row.refused.as_deref() == Some(key))
    }

    /// The word of a round in which nothing is asked because the server refused it lately.
    fn hold(&mut self) -> Word {
        self.quiet = Some("refusal_hold");
        REFUSED
    }

    /// Notes for each node in the ledger of rings what came of the queue.
    fn ring(&mut self, highs: &Highs, outcome: Outcome) -> Result<(), Stop> {
        for (node, high) in highs {
            let unread = self.given.mail.unread(node);
            let noted = self.kept.rings.queue_told((node, *high), unread, outcome);
            noted.map_err(|e| Stop::Broken(Trouble::with(RINGS)(e)))?;
        }
        Ok(())
    }

    // The diary.

    fn record(&self, event: &'static str, mut fields: Vec<(&'static str, Value)>) -> Record {
        fields.push(("thread", self.id.into()));
        Record::new(event, fields)
    }

    fn note_refusal(&mut self, kind: &str, relist: &str, retry_at: Option<f64>, why: &Why) {
        let retry_at = retry_at.map(iso_millis);
        let relist = Some(relist).filter(|relist| !relist.is_empty());
        let mut fields = vec![
            ("kind", kind.into()),
            ("relist", relist.into()),
            ("retry_at", retry_at.into()),
        ];
        fields.extend(why.fields());
        self.records.push(self.record("refusal", fields));
    }

    fn note_call(
        &mut self,
        call: &str,
        began: Instant,
        result: Result<&str, &CallError>,
        more: Option<(&'static str, Value)>,
    ) {
        let ms = (began.elapsed().as_secs_f64() * 10_000.0).round() / 10.0;
        let mut fields = Vec::new();
        if let Ok(Some(row)) = self.given.receipts.thread(self.id) {
            fields.extend(item_fields(&row));
            fields.push(("phase", row.phase.word().into()));
        }
        fields.extend([
            ("call", call.into()),
            ("ms", ms.into()),
            ("result", result.unwrap_or("error").into()),
        ]);
        if let Err(e) = result {
            fields.extend(Why::from(e).fields());
        }
        fields.extend(more);
        self.records.push(self.record("call", fields));
    }

    // The server.

    fn queue(&mut self, server: &mut Server) -> Result<Vec<Item>, CallError> {
        let began = Instant::now();
        let items = server.queue(self.id);
        self.note_call("list", began, items.as_ref().map(|_| "ok"), None);
        items
    }

    fn delete_item(&mut self, server: &mut Server, item: &str) -> Result<Result<(), Why>, Stop> {
        let began = Instant::now();
        let deleted = server.delete(self.id, item);
        let word = |deleted: &bool| if *deleted { "ok" } else { NOT_DELETED.0 };
        self.note_call("delete", began, deleted.as_ref().map(word), None);
        Ok(match deleted {
            Ok(true) => Ok(()),
            Ok(false) => Err(NOT_DELETED),
            Err(e) => Err(refused(e)?),
        })
    }

    /// The text of ours that a turn has under this id, `""` when it is no text. Only turns that
    /// began after `since` are looked through.
    fn find_turn(
        &mut self,
        server: &mut Server,
        client_id: Option<&str>,
        since: Option<f64>,
    ) -> Result<Option<String>, Stop> {
        let since = since.unwrap_or(0.0) - CLOCK_APART;
        let (began, mut read) = (Instant::now(), 0);
        let found = server.turns(self.id, |turn| {
            read += 1;
            if turn.started_at.is_some_and(|at| at < since) {
                return Break(None);
            }
            let mut messages = turn.messages.into_iter();
            match messages.find(|one| Some(&*one.client_id) == client_id) {
                Some(one) => Break(Some((one.text.unwrap_or_default(), turn.started_at))),
                None => Continue(()),
            }
        });
        let found = found.map(Option::flatten);
        if let Ok(Some((_, started_at))) = &found {
            let row = self.row()?;
            let fields = vec![
                ("client_msg_id", client_id.into()),
                ("item_seq", row.held_item.or(row.intent_item).into()),
                ("server_started_at", (*started_at).into()),
                ("first_seen_at", iso_millis(now()).into()),
            ];
            self.records.push(self.record("turn_started", fields));
        }
        let read = Some(("turns_read", read.into()));
        self.note_call("turns", began, found.as_ref().map(|_| "ok"), read);
        Ok(found?.map(|(text, _)| text))
    }

    // What is done in each phase.

    fn act(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        let row = self.row()?;
        match row.phase {
            Phase::Idle => {
                if wanted.body.is_none() || !self.is_new(wanted, |told| told.until)? {
                    return Ok(IDLE);
                }
                if self.is_held_back(&wanted.key())? {
                    return Ok(self.hold());
                }
                self.add(wanted, server)
            }
            Phase::Held => {
                let items = self.queue(server)?;
                if !is_in(&items, &row) {
                    return self.look_in_turns(wanted, server);
                }
                let hash = wanted.body.as_deref().map(hex_sha256);
                let is_as_wanted =
                    hash == row.body_hash && !self.is_new(wanted, |told| told.until)?;
                if hash.is_some() && is_as_wanted {
                    self.resume_once(server)?;
                    return Ok(HELD);
                }
                if self.is_held_back(&wanted.key())? {
                    return Ok(self.hold());
                }
                match hash {
                    None => self.delete(server),
                    Some(_) => self.update(wanted, server),
                }
            }
            Phase::Gone => self.gone(wanted, server),
            phase => Err(Fault {
                code: None,
                why: format!("nothing is done in phase {}", phase.word()),
            }
            .into()),
        }
    }
}

/// Why the server refused something; any other error goes on.
fn refused(e: CallError) -> Result<Why, CallError> {
    match e {
        CallError::Refused { .. } => Ok(Why::from(&e)),
        e => Err(e),
    }
}

fn is_other_writer(e: &CallError) -> bool {
    let (its_code, words) = OTHER_WRITER;
    matches!(e, CallError::Refused { code, message }
        if *code == its_code && message.contains(words))
}

fn is_in(items: &[Item], row: &Thread) -> bool {
    items
        .iter()
        .any(|item| Some(&item.id) == row.submission.as_ref())
}

fn item_fields(row: &Thread) -> [(&'static str, Value); 4] {
    let client_id = row
        .intent_client_id
        .as_ref()
        .or(row.held_client_id.as_ref());
    [
        ("item_seq", row.intent_item.or(row.held_item).into()),
        ("version", row.intent_version.into()),
        ("client_msg_id", client_id.cloned().into()),
        ("submission_id", row.submission.clone().into()),
    ]
}
