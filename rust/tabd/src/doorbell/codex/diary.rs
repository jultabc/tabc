//! The diary of what was done with the queues of Codex (`logs/codex-diag.jsonl`): one JSON object
//! on a line. It holds no text of a letter, and of the errors of the server only the codes.

use super::tell;
use serde_json::{Map, Value};
use std::collections::{BTreeMap, HashMap};
use std::fs::{self, OpenOptions};
use std::io::{self, ErrorKind, Write};
use std::path::{Path, PathBuf};
use tabc_core::clock;
use tabc_core::codex_receipts::{now, Receipts};

const PLACE: [&str; 2] = ["logs", "codex-diag.jsonl"];

/// How long the file gets, and how many full ones are kept.
const BYTES_MOST: u64 = 5 * 1024 * 1024;
const KEPT: u32 = 3;

/// One line of it, with when that was in seconds since 1970. A field that is null is left out.
pub struct Record {
    pub at: f64,
    pub event: &'static str,
    pub fields: Vec<(&'static str, Value)>,
}

impl Record {
    pub fn new(event: &'static str, fields: Vec<(&'static str, Value)>) -> Record {
        let at = now();
        Record { at, event, fields }
    }

    /// The value of a field that is text.
    pub fn text(&self, name: &str) -> Option<&str> {
        let field = self.fields.iter().find(|(field, _)| *field == name)?;
        field.1.as_str()
    }

    /// The line, with its fields in order of their names.
    fn line(self) -> String {
        let mut fields: BTreeMap<&str, Value> = self.fields.into_iter().collect();
        fields.insert("at", clock::iso_millis(self.at).into());
        fields.insert("event", self.event.into());
        fields.retain(|_, value| !value.is_null());
        let fields = fields
            .iter()
            .map(|(name, value)| format!("\"{name}\": {value}"));
        format!("{{{}}}\n", fields.collect::<Vec<_>>().join(", "))
    }
}

/// What is read back of it.
#[derive(Default)]
pub struct Records {
    /// Oldest first.
    pub all: Vec<Map<String, Value>>,
    /// The number of lines that are no record.
    pub unreadable: usize,
}

/// Rounds of one thread, one after the other, in which nothing was to be told.
struct Quiet {
    why: String,
    rounds: u64,
    since: f64,
}

pub struct Diary {
    path: PathBuf,
    quiet: HashMap<String, Quiet>,
    failures: i64,
    failed_at: Option<f64>,
    is_failing: bool,
    /// The number of failures in the ledger of receipts.
    saved: i64,
}

impl Diary {
    /// Takes the state directory.
    pub fn new(dir: &Path) -> Diary {
        Diary {
            path: PLACE.iter().fold(dir.into(), |path, part| path.join(part)),
            quiet: HashMap::new(),
            failures: 0,
            failed_at: None,
            is_failing: false,
            saved: 0,
        }
    }

    /// Writes a line. That it cannot be written is counted, and stops nothing.
    pub fn write(&mut self, record: Record) {
        let written = self.append(record);
        let was_failing = std::mem::replace(&mut self.is_failing, written.is_err());
        match written {
            Ok(()) if was_failing => tell(format_args!(
                "codex diag log writing again after {} failed writes",
                self.failures
            )),
            Ok(()) => {}
            Err(e) => {
                self.failures += 1;
                self.failed_at = Some(now());
                if !was_failing {
                    tell(format_args!("codex diag log write failed: {e}"));
                }
            }
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// The file that was full `n` times ago.
    fn full(&self, n: u32) -> PathBuf {
        PathBuf::from(format!("{}.{n}", self.path.display()))
    }

    /// What the files have; `None` when there is none.
    pub fn read(&self) -> io::Result<Option<Records>> {
        let (mut found, mut is_there) = (Records::default(), false);
        let full = (1..=KEPT).rev().map(|n| self.full(n));
        for path in full.chain([self.path.clone()]) {
            let bytes = match fs::read(path) {
                Err(e) if e.kind() == ErrorKind::NotFound => continue,
                read => read?,
            };
            is_there = true;
            for line in bytes.split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
                match serde_json::from_slice(line) {
                    Ok(record) => found.all.push(record),
                    Err(_) => found.unreadable += 1,
                }
            }
        }
        Ok(is_there.then_some(found))
    }

    /// Writes a line, or returns why it cannot be written.
    pub fn append(&self, record: Record) -> io::Result<()> {
        let line = record.line();
        self.path.parent().map_or(Ok(()), fs::create_dir_all)?;
        let bytes = match fs::metadata(&self.path) {
            Err(e) if e.kind() == ErrorKind::NotFound => 0,
            found => found?.len(),
        };
        if bytes > 0 && bytes + line.len() as u64 > BYTES_MOST {
            self.turn_over()?;
        }
        let mut file = OpenOptions::new()
            .append(true)
            .create(true)
            .open(&self.path)?;
        file.write_all(line.as_bytes())
    }

    fn turn_over(&self) -> io::Result<()> {
        for n in (1..KEPT).rev() {
            match fs::rename(self.full(n), self.full(n + 1)) {
                Err(e) if e.kind() != ErrorKind::NotFound => return Err(e),
                _ => {}
            }
        }
        fs::rename(&self.path, self.full(1))
    }

    /// Notes a round of a thread in which nothing was to be told: the first of a run is written,
    /// and the others are counted.
    pub fn pass(&mut self, thread: &str, why: &str, round: u64) {
        if let Some(quiet) = self.quiet.get_mut(thread).filter(|quiet| quiet.why == why) {
            quiet.rounds += 1;
            return;
        }
        self.end_quiet(thread, round, now());
        let quiet = Quiet {
            why: why.to_string(),
            rounds: 1,
            since: now(),
        };
        self.quiet.insert(thread.to_string(), quiet);
        self.write(Record::new(
            "suppressed",
            vec![
                ("thread", thread.into()),
                ("round", round.into()),
                ("reason", why.into()),
            ],
        ));
    }

    /// Ends the run of such rounds of a thread, if there is one.
    pub fn end_quiet(&mut self, thread: &str, round: u64, at: f64) {
        if let Some(quiet) = self.quiet.remove(thread) {
            self.write(Record {
                at,
                event: "suppressed_end",
                fields: vec![
                    ("thread", thread.into()),
                    ("round", round.into()),
                    ("reason", quiet.why.into()),
                    ("count", quiet.rounds.into()),
                    ("since", clock::iso_millis(quiet.since).into()),
                ],
            });
        }
    }

    /// Has the number of failures in the ledger of receipts.
    pub fn save_health(&mut self, receipts: &Receipts) {
        if self.saved == self.failures {
            return;
        }
        if receipts.save_health(self.failures, self.failed_at).is_ok() {
            self.saved = self.failures;
        }
    }
}
