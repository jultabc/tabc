//! What waits to be told in the threads of Codex: its app-server keeps a queue for each of them.

mod diary;
mod frames;
mod owners;
mod server;
mod thread;
mod unread;
mod wanted;

use super::state::State;
use super::{Trouble, LETTERS, RECEIPTS};
use diary::{Diary, Record};
use owners::Owners;
use serde_json::Value;
use server::{Server, LIMITS};
use std::collections::{BTreeSet, HashMap};
use std::fmt;
use std::path::{Path, PathBuf};
use std::time::Instant;
use tabc_core::clock;
use tabc_core::codex_receipts::{now, Phase, Receipts};
use tabc_core::environment;
use tabc_core::kept_ledger::KeptLedger;
use tabc_core::ledger::{codex_nodes, is_uuid, CodexNode};
use tabc_core::ring_ledger::{Mode, RingLedger};
use thread::{Given, Kept, Step, Why, Word, HELD};
use unread::Unread;
use wanted::{Mail, Stop};

const RECEIPTS_NAME: &str = "codex_queue_receipts.db";

/// Why nothing is known of an error that is not one of the server.
const NOT_KNOWN: Why = Why("unknown", None);

/// Writes a line on the threads to the log.
fn tell(text: impl fmt::Display) {
    crate::log::line(format_args!(
        "{} [doorbell-codex] {text}",
        clock::now_iso_seoul()
    ));
}

/// Why nothing is known of a call: whether it had an effect is not known either.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Unavailable {
    /// No answer came in time.
    Timeout,
    /// The socket could not be opened, kept or used.
    ConnectFailed,
    /// An answer was not as it should be.
    BadShape,
    /// A list did not end.
    PageLimit,
}

impl Unavailable {
    /// The word of it in the records.
    pub fn word(self) -> &'static str {
        match self {
            Unavailable::Timeout => "timeout",
            Unavailable::ConnectFailed => "connect_failed",
            Unavailable::BadShape => "bad_shape",
            Unavailable::PageLimit => "page_limit",
        }
    }
}

/// Why a call has no result.
#[derive(Debug, Clone, PartialEq)]
pub enum CallError {
    /// The server answered that it does not do it.
    Refused {
        code: Option<i64>,
        message: String,
    },
    Unavailable(Unavailable),
}

impl From<Unavailable> for CallError {
    fn from(why: Unavailable) -> CallError {
        CallError::Unavailable(why)
    }
}

impl fmt::Display for CallError {
    /// Its kind and its code, without the words of the server.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CallError::Refused { code: None, .. } => write!(f, "refused"),
            CallError::Refused {
                code: Some(code), ..
            } => write!(f, "refused {code}"),
            CallError::Unavailable(why) => write!(f, "{}", why.word()),
        }
    }
}

/// The threads of Codex that nodes are told in, from one round to the next.
pub struct Codex {
    letters: PathBuf,
    receipts: KeptLedger,
    owners: Owners,
    socket: PathBuf,
    resumes: bool,
    diary: Diary,
    rounds: u64,
    /// What the log last had of each thread, and of each node with a target that is no thread.
    told: HashMap<String, String>,
    looked: HashMap<String, Instant>,
    unread: Unread,
}

impl Codex {
    /// Takes the state directory and the ledger of letters.
    pub fn new(dir: &Path, letters: &Path) -> Codex {
        let own = dir.to_string_lossy().into_owned();
        Codex {
            letters: letters.to_path_buf(),
            receipts: Receipts::kept(&dir.join(RECEIPTS_NAME)),
            owners: Owners::new(environment::codex_owners(), own),
            socket: environment::codex_socket(),
            resumes: environment::codex_resumes(),
            diary: Diary::new(dir),
            rounds: 0,
            told: HashMap::new(),
            looked: HashMap::new(),
            unread: Unread::default(),
        }
    }

    /// Has in the queue of each thread what is wanted there. What goes wrong in one thread does
    /// not stop the others; the first trouble with a ledger is returned after them.
    pub fn round(
        &mut self,
        mode: Mode,
        rings: &mut RingLedger,
        state: &mut State,
    ) -> Result<(), Trouble> {
        self.rounds += 1;
        let done = self.all_threads(mode, rings, state);
        if done.is_err() {
            self.receipts.close();
        }
        done
    }

    fn all_threads(
        &mut self,
        mode: Mode,
        rings: &mut RingLedger,
        state: &mut State,
    ) -> Result<(), Trouble> {
        let nodes = codex_nodes(&self.letters).map_err(Trouble::with(LETTERS))?;
        let nodes = self.with_threads(nodes);
        let (letters, round) = (&self.letters, self.rounds);
        self.unread.compare(&nodes, letters, round, &mut self.diary);
        let letters = self.letters.clone();
        let mail = Mail {
            letters: &letters,
            mode,
            nodes,
        };
        let receipts = Receipts::of(&mut self.receipts).map_err(Trouble::with(RECEIPTS))?;
        let targets = self.targets(&mail, &receipts)?;
        let mut first = None;
        for id in &targets {
            let trouble = self.one(id, &mail, &receipts, rings);
            first = first.or(trouble);
            state.beat();
        }
        state.unknown(receipts.unknown().map_err(Trouble::with(RECEIPTS))?);
        self.diary.save_health(&receipts);
        first.map_or(Ok(()), Err)
    }

    /// Leaves out the nodes whose target is no thread.
    fn with_threads(&mut self, nodes: Vec<CodexNode>) -> Vec<CodexNode> {
        let (nodes, others): (Vec<_>, Vec<_>) =
            nodes.into_iter().partition(|one| is_uuid(&one.thread));
        for one in others {
            let why = "codex-queue route has a malformed target; skipped";
            self.tell_once(&one.node, why);
        }
        nodes
    }

    fn tell_once(&mut self, of: &str, text: &str) {
        if self.told.get(of).is_none_or(|told| told != text) {
            tell(format_args!("{of} -> {text}"));
            self.told.insert(of.to_string(), text.to_string());
        }
    }

    /// The threads of the nodes, and those of this state directory where something is not done.
    fn targets(&self, mail: &Mail, receipts: &Receipts) -> Result<BTreeSet<String>, Trouble> {
        let mut targets: BTreeSet<_> = mail.nodes.iter().map(|one| one.thread.clone()).collect();
        let open = receipts.threads_not_in(Phase::Idle);
        let open = open.map_err(Trouble::with(RECEIPTS))?.into_iter();
        targets.extend(open.filter(|id| self.owners.is_own(id).unwrap_or(true)));
        Ok(targets)
    }

    fn one(
        &mut self,
        id: &str,
        mail: &Mail,
        receipts: &Receipts,
        rings: &mut RingLedger,
    ) -> Option<Trouble> {
        let phase = || {
            receipts
                .thread(id)
                .ok()
                .flatten()
                .map(|row| row.phase.word())
        };
        let before = phase();
        let given = Given {
            receipts,
            owners: &self.owners,
            mail,
            open: &|| Server::open(&self.socket, LIMITS),
            resumes: self.resumes,
        };
        let looked = &mut self.looked;
        let mut step = Step::new(&given, Kept { rings, looked }, id);
        let made = step.make();
        let (records, quiet) = (step.records, step.quiet);
        let end = End::of(made);
        self.tell_once(id, &end.text);
        let quiet = end.quiet.or(quiet).map(str::to_string);
        let quiet = quiet.or_else(|| why_quiet(end.word, &records, end.why.as_ref()));
        if let Some(quiet) = quiet {
            self.diary.pass(id, &quiet, self.rounds);
            return end.trouble;
        }
        let first = records.iter().map(|one| one.at).fold(now(), f64::min);
        self.diary.end_quiet(id, self.rounds, first);
        for mut record in records {
            record.fields.push(("round", self.rounds.into()));
            self.diary.write(record);
        }
        let mut fields: Vec<(_, Value)> = vec![
            ("round", self.rounds.into()),
            ("thread", id.into()),
            ("outcome", end.word.into()),
            ("phase_before", before.into()),
            ("phase_after", phase().into()),
        ];
        fields.extend(end.why.iter().flat_map(Why::fields));
        self.diary.write(Record::new("round", fields));
        end.trouble
    }
}

/// How a round of one thread ended.
struct End {
    word: Word,
    /// For the log.
    text: String,
    /// Why nothing was to be told, when that is known from this alone.
    quiet: Option<&'static str>,
    why: Option<Why>,
    trouble: Option<Trouble>,
}

impl End {
    fn of(made: Result<Word, Stop>) -> End {
        let end = |word: Word, text: String| End {
            word,
            text,
            quiet: None,
            why: None,
            trouble: None,
        };
        match made {
            Ok(word) => end(word, word.to_string()),
            Err(Stop::NotOwner) => end("not-owner", "not-owner".to_string()),
            Err(Stop::Paused(text, trouble)) => End {
                quiet: Some("paused"),
                trouble,
                ..end("paused", format!("paused: {text}"))
            },
            Err(Stop::Call(e)) => {
                let why = Why::from(&e);
                let word = match e {
                    CallError::Refused { .. } => "refused",
                    CallError::Unavailable(_) => "unavailable",
                };
                let text = format!("{word}: {why}");
                End {
                    why: Some(why),
                    ..end(word, text)
                }
            }
            Err(Stop::Broken(trouble)) => {
                let text = format!("failed: {trouble}");
                End {
                    why: Some(NOT_KNOWN),
                    trouble: Some(trouble),
                    ..end("failed", text)
                }
            }
        }
    }
}

/// Why the records of a round are not worth lines: our text still waits, or the server is away.
fn why_quiet(word: Word, records: &[Record], why: Option<&Why>) -> Option<String> {
    let is = |one: &Record, call: &str, result: &str| {
        one.text("call") == Some(call) && one.text("result") == Some(result)
    };
    if word == HELD && records.iter().all(|one| is(one, "list", "ok")) {
        return Some("held_waiting".to_string());
    }
    match (records, why) {
        ([one], Some(why)) if is(one, "connect", "error") => Some(format!("unavailable_{}", why.0)),
        _ => None,
    }
}
