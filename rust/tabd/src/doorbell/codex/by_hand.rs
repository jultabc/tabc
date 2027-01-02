//! What a person may look at and change of the threads of Codex: `tabd admin codex-…`. Each
//! opens the ledger of receipts itself, whether a server or a doorbell runs or not. None of them
//! makes a ledger.

use super::diary::{Diary, Record};
use super::owners::Owners;
use super::server::{Server, LIMITS};
use super::thread::no_intent;
use super::RECEIPTS_NAME;
use crate::EXIT_FAILED;
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::io;
use std::path::PathBuf;
use std::process::ExitCode;
use tabc_core::clock::{self, iso_millis};
use tabc_core::codex_receipts::{Phase, Receipts, Thread};
use tabc_core::error::Fault;
use tabc_core::ledger::is_uuid;
use tabc_core::{environment, say};

/// The names of the options.
const THREAD: &str = "thread";
const EVENTS: &str = "events";
const SINCE: &str = "since";
const LIMIT: &str = "limit";

const YES: &str = "yes";
const CONFIRM_IDLE: &str = "confirm-idle";

/// What stands for nothing in the lines that are shown.
const NOTHING: &str = "-";

/// The parts of a record that stand before the others when it is shown.
const FIRST: [&str; 3] = ["at", "event", THREAD];

/// A moment to its second, and what stands in it for the parts that are left out.
const MOMENT: &str = "0000-00-00T00:00:00";
const MOMENT_ENDS: [usize; 4] = [10, 13, 16, 19];
const FRACTION_MOST: usize = 6;

/// An option that takes a value.
#[derive(Debug)]
pub struct Field {
    pub name: &'static str,
    pub is_needed: bool,
    /// The value, as the order uses it; or what is wrong with it.
    pub read: fn(&str) -> Result<String, String>,
}

#[derive(Debug)]
pub struct Order {
    pub name: &'static str,
    pub fields: &'static [Field],
    /// The option that confirms what is hard to undo.
    pub confirms: Option<&'static str>,
    run: fn(&Place, &Said) -> Result<(), No>,
}

impl PartialEq for Order {
    fn eq(&self, other: &Order) -> bool {
        self.name == other.name
    }
}

/// The values of the options that were given, and whether the one that confirms was.
#[derive(Debug, Default, PartialEq)]
pub struct Said {
    pub values: BTreeMap<&'static str, String>,
    pub is_confirmed: bool,
}

const NEEDS_THREAD: &[Field] = &[Field {
    name: THREAD,
    is_needed: true,
    read: any,
}];

pub const ORDERS: &[Order] = &[
    Order {
        name: "codex-status",
        fields: &[Field {
            name: EVENTS,
            is_needed: false,
            read: count,
        }],
        confirms: None,
        run: Place::status,
    },
    Order {
        name: "codex-diag",
        fields: &[
            Field {
                name: THREAD,
                is_needed: false,
                read: any,
            },
            Field {
                name: SINCE,
                is_needed: false,
                read: moment,
            },
            Field {
                name: LIMIT,
                is_needed: false,
                read: count,
            },
        ],
        confirms: None,
        run: Place::diary,
    },
    Order {
        name: "codex-resolve",
        fields: NEEDS_THREAD,
        confirms: Some(CONFIRM_IDLE),
        run: Place::resolve,
    },
    Order {
        name: "codex-retry",
        fields: NEEDS_THREAD,
        confirms: None,
        run: Place::retry,
    },
    Order {
        name: "codex-release",
        fields: NEEDS_THREAD,
        confirms: None,
        run: Place::release,
    },
    Order {
        name: "codex-take",
        fields: NEEDS_THREAD,
        confirms: Some(YES),
        run: Place::take,
    },
];

/// How many events of a thread, and how many records, are shown when that is not said.
const EVENTS_USUAL: usize = 5;
pub const LIMIT_USUAL: usize = 50;

fn any(text: &str) -> Result<String, String> {
    Ok(text.to_string())
}

fn count(text: &str) -> Result<String, String> {
    let number = text.parse::<usize>().map(|n| n.to_string());
    number.map_err(|_| format!("must be a whole number 0 or more, got {text:?}"))
}

/// Takes a moment in UTC, to the day or more exactly; returns it as the records have it.
fn moment(text: &str) -> Result<String, String> {
    moment_of(text).ok_or(format!(
        "must look like 2026-12-03T01:00 or 2026-12-03T01:00:05.250Z, got {text:?}"
    ))
}

fn moment_of(text: &str) -> Option<String> {
    let text = text.strip_suffix('Z').unwrap_or(text);
    let (whole, fraction) = match text.split_once('.') {
        None => (text, ""),
        Some((whole, fraction)) => {
            let is_fraction = (1..=FRACTION_MOST).contains(&fraction.len())
                && fraction.bytes().all(|b| b.is_ascii_digit())
                && whole.len() == MOMENT.len();
            is_fraction.then_some((whole, fraction))?
        }
    };
    let is_like = |(is, as_in): (u8, u8)| match as_in {
        b'0' => is.is_ascii_digit(),
        _ => is == as_in,
    };
    if !MOMENT_ENDS.contains(&whole.len()) || !whole.bytes().zip(MOMENT.bytes()).all(is_like) {
        return None;
    }
    let whole = format!("{whole}{}", &MOMENT[whole.len()..]);
    let numbers: Vec<i64> = whole
        .split(['-', 'T', ':'])
        .filter_map(|part| part.parse().ok())
        .collect();
    let &[year, month, day, hour, minute, second] = numbers.as_slice() else {
        return None;
    };
    clock::days_of(year, month, day)?;
    let is_time = year > 0 && hour < 24 && minute < 60 && second < 60;
    is_time.then(|| format!("{whole}.{fraction:0<3.3}Z"))
}

/// Why an order was not carried out.
enum No {
    /// It is not to be done as things stand.
    Refused(String),
    /// Something it needs could not be read, asked or written.
    Failed(String),
}

fn refused<T>(why: impl Into<String>) -> Result<T, No> {
    Err(No::Refused(why.into()))
}

impl From<Fault> for No {
    fn from(fault: Fault) -> No {
        No::Failed(format!("{RECEIPTS_NAME}: {}", fault.why))
    }
}

/// What could not be done with the record of an owner.
fn owner_failed(e: io::Error) -> No {
    No::Failed(format!("the record of the owner: {e}"))
}

/// Carries out an order for the state directory of this process.
pub fn carry_out(order: &Order, said: &Said) -> ExitCode {
    let done = environment::state_paths()
        .map_err(|e| No::Failed(e.to_string()))
        .and_then(|paths| (order.run)(&Place::new(paths.dir, order.name), said));
    let why = match done {
        Ok(()) => return ExitCode::SUCCESS,
        Err(No::Refused(why)) => format!("refused: {why}"),
        Err(No::Failed(why)) => format!("failed: {why}"),
    };
    say::problem(why);
    ExitCode::from(EXIT_FAILED)
}

/// The state directory an order is for.
struct Place {
    receipts: PathBuf,
    owners: Owners,
    diary: Diary,
    own: String,
    order: &'static str,
}

impl Place {
    fn new(dir: PathBuf, order: &'static str) -> Place {
        let own = dir.to_string_lossy().into_owned();
        Place {
            receipts: dir.join(RECEIPTS_NAME),
            owners: Owners::new(environment::codex_owners(), own.clone()),
            diary: Diary::new(&dir),
            own,
            order,
        }
    }

    /// The ledger of receipts, or `None` when there is none.
    fn receipts(&self) -> Result<Option<Receipts>, No> {
        let failed = |e| No::Failed(format!("{RECEIPTS_NAME}: {e}"));
        match self.receipts.try_exists().map_err(failed)? {
            true => Ok(Some(Receipts::of(&mut Receipts::kept(&self.receipts))?)),
            false => Ok(None),
        }
    }

    fn receipts_needed(&self) -> Result<Receipts, No> {
        let missing = || format!("there is no {}", self.receipts.display());
        self.receipts()?.ok_or_else(|| No::Failed(missing()))
    }

    /// The thread that was said, when this state directory owns it.
    fn own_thread<'a>(&self, said: &'a Said) -> Result<&'a str, No> {
        let id = thread(said)?;
        self.check_own(id)?;
        Ok(id)
    }

    fn check_own(&self, id: &str) -> Result<(), No> {
        match self.owners.is_own(id).map_err(owner_failed)? {
            true => Ok(()),
            false => refused("this home does not own the thread"),
        }
    }

    /// Changes the ledger for a thread that this state directory still owns by then: no other
    /// `release` is under way meanwhile.
    fn change_own<T>(
        &self,
        receipts: &Receipts,
        id: &str,
        work: impl FnOnce() -> Result<T, No>,
    ) -> Result<T, No> {
        receipts.change(|| {
            self.check_own(id)?;
            work()
        })
    }

    /// Notes in the diary that the order was carried out.
    fn note(&self, id: &str, more: Vec<(&'static str, Value)>) {
        let mut fields = vec![("command", self.order.into()), (THREAD, id.into())];
        fields.extend(more);
        if let Err(e) = self.diary.append(Record::new("operator", fields)) {
            say::problem(format_args!("this could not be noted in the diary: {e}"));
        }
    }

    fn status(&self, said: &Said) -> Result<(), No> {
        let Some(receipts) = self.receipts()? else {
            say::result(format_args!("no {}", self.receipts.display()));
            return Ok(());
        };
        let health = receipts.health().ok();
        let failures = health.map_or("?".to_string(), |(failures, _)| failures.to_string());
        let last = health.and_then(|(_, last)| last);
        say::result(format_args!(
            "diag={}  failures={failures}  last_failure={}",
            self.diary.path().display(),
            shown(last.map(iso_millis))
        ));
        let threads = receipts.threads()?;
        if threads.is_empty() {
            say::result("no codex-queue threads");
        }
        for row in threads {
            let owner = self.owners.of(&row.id).map_err(owner_failed)?;
            say::result(format_args!(
                "{}  {:<13} item={}  owner={}  note={}  refused={}",
                row.id,
                row.phase.word(),
                shown(row.held_item.filter(|item| *item != 0)),
                shown(owner),
                shown(row.noted.filter(|noted| !noted.is_empty())),
                shown(row.refused_at.map(iso_millis))
            ));
            for event in receipts.events(&row.id, said.number(EVENTS, EVENTS_USUAL))? {
                let line = format!(
                    "    {}  {}  {}",
                    iso_millis(event.at),
                    event.kind,
                    event.detail
                );
                say::result(line.trim_end());
            }
        }
        Ok(())
    }

    fn diary(&self, said: &Said) -> Result<(), No> {
        let only = said.values.get(THREAD).map(|_| thread(said)).transpose()?;
        let failed = |e| No::Failed(format!("{}: {e}", self.diary.path().display()));
        let Some(found) = self.diary.read().map_err(failed)? else {
            say::result(format_args!("no {}", self.diary.path().display()));
            return Ok(());
        };
        let mut records = found.all;
        let text = |record: &Map<String, Value>, name: &str| {
            let text = record.get(name).and_then(Value::as_str);
            text.map(str::to_string)
        };
        if let Some(id) = only {
            records.retain(|record| text(record, THREAD).as_deref() == Some(id));
        }
        if let Some(since) = said.values.get(SINCE) {
            records.retain(|record| text(record, FIRST[0]).is_some_and(|at| at >= *since));
        }
        let first = match said.number(LIMIT, LIMIT_USUAL) {
            0 => 0,
            most => records.len().saturating_sub(most),
        };
        for record in &records[first..] {
            let mut parts: Vec<String> = FIRST.map(|name| shown(text(record, name))).into();
            let more: BTreeMap<_, _> = record
                .iter()
                .filter(|(name, _)| !FIRST.contains(&name.as_str()))
                .collect();
            parts.extend(more.into_iter().map(|(name, value)| match value {
                Value::String(value) => format!("{name}={value}"),
                _ => format!("{name}={value}"),
            }));
            say::result(parts.join("  "));
        }
        if found.unreadable > 0 {
            say::problem(format_args!("{} lines could not be read", found.unreadable));
        }
        Ok(())
    }

    fn resolve(&self, said: &Said) -> Result<(), No> {
        let id = self.own_thread(said)?;
        let receipts = self.receipts_needed()?;
        let is_unknown = |row: &Thread| row.phase == Phase::Unknown;
        let Some(row) = receipts.thread(id)?.filter(is_unknown) else {
            return refused("thread is not UNKNOWN");
        };
        let waits = Server::open(&environment::codex_socket(), LIMITS)
            .and_then(|mut server| server.queue(id))
            .map_err(|e| No::Failed(format!("the app-server of Codex: {e}")))?;
        let is_ours = |id: &str| Some(id) == row.intent_client_id.as_deref();
        let is_there = waits.iter().any(|item| is_ours(&item.client_id));
        let after = match said.is_confirmed && !is_there {
            true => self.let_go(&receipts, &row)?,
            false => Phase::Unknown,
        };
        self.note(
            id,
            vec![
                ("phase_after", after.word().into()),
                ("confirm_idle", said.is_confirmed.into()),
            ],
        );
        say::result(match (is_there, after) {
            (true, _) => format!(
                "{id}: the text waits in the queue, and nothing was changed. A doorbell of tabd \
                 that runs finds it within a minute. For a doorbell in Python use \
                 `tabm codex-resolve`."
            ),
            (false, Phase::Unknown) => format!(
                "{id}: the text is not in the queue, and nothing was changed. A doorbell of tabd \
                 that runs looks for it again each minute, also in the turns. To give it up now \
                 repeat with --{CONFIRM_IDLE}; the same mail may then be told twice."
            ),
            (false, after) => {
                format!("{id} -> {}. The same mail may be told twice.", after.word())
            }
        });
        Ok(())
    }

    /// Gives up the text of which it is not known whether it was put there; returns where the
    /// thread stands then. Refused when the thread is no longer as in this row, or not owned.
    fn let_go(&self, receipts: &Receipts, seen: &Thread) -> Result<Phase, No> {
        self.change_own(receipts, &seen.id, || {
            let is_same = |row: &Thread| {
                row.phase == Phase::Unknown && row.intent_client_id == seen.intent_client_id
            };
            let Some(mut row) = receipts.thread(&seen.id)?.filter(is_same) else {
                return refused("thread changed while resolving");
            };
            if let Some(item) = row.intent_item.filter(|item| Some(*item) != row.held_item) {
                receipts.drop_item(&row.id, item)?;
            }
            row.phase = match row.held_item {
                Some(_) => Phase::Gone,
                None => Phase::Idle,
            };
            no_intent(&mut row);
            receipts.save(&row)?;
            receipts.event(&row.id, "RESOLVED", "operator confirmed no queued item")?;
            Ok(row.phase)
        })
    }

    fn retry(&self, said: &Said) -> Result<(), No> {
        let id = self.own_thread(said)?;
        let receipts = self.receipts_needed()?;
        let at = self.change_own(&receipts, id, || {
            let is_refused = |row: &Thread| row.refused.is_some();
            let Some(mut row) = receipts.thread(id)?.filter(is_refused) else {
                return refused("no refusal recorded for the thread");
            };
            let at = row.refused_at;
            (row.refused, row.refused_at, row.noted) = (None, None, None);
            receipts.save(&row)?;
            receipts.event(id, "REFUSAL_CLEARED", "operator")?;
            Ok(at)
        })?;
        self.note(id, vec![]);
        say::result(format_args!(
            "{id}: refusal from {} cleared; the next round sends again",
            shown(at.map(iso_millis))
        ));
        Ok(())
    }

    fn release(&self, said: &Said) -> Result<(), No> {
        let id = thread(said)?;
        let receipts = self.receipts_needed()?;
        receipts.change(|| {
            let phase = receipts.thread(id)?.map_or(Phase::Idle, |row| row.phase);
            if phase != Phase::Idle {
                return refused(format!("thread is {}, not IDLE", phase.word()));
            }
            let owner = self.owners.of(id).map_err(owner_failed)?;
            if owner.as_ref() != Some(&self.own) {
                let owner = owner.unwrap_or("nobody".into());
                return refused(format!("owner is {owner}, not this home"));
            }
            self.owners.give_up(id).map_err(owner_failed)
        })?;
        self.note(id, vec![]);
        say::result(format_args!(
            "{id} released. A doorbell of this home takes it again when a node still has its \
             bell there."
        ));
        Ok(())
    }

    fn take(&self, said: &Said) -> Result<(), No> {
        let id = thread(said)?;
        let owner = self.owners.of(id).map_err(owner_failed)?;
        let is_taken = match owner.as_ref().filter(|owner| **owner != self.own) {
            None => self.owners.claim(id),
            Some(other) => {
                let failed = |e| No::Failed(format!("whether {other} is gone: {e}"));
                if PathBuf::from(other).try_exists().map_err(failed)? {
                    return refused(format!(
                        "owner home {other} exists; release the thread from that home"
                    ));
                }
                if !said.is_confirmed {
                    return refused(format!(
                        "owner home {other} is gone; items it queued cannot be seen from here. \
                         Repeat with --{YES}"
                    ));
                }
                self.owners.take_from(id, other)
            }
        };
        if !is_taken.map_err(owner_failed)? {
            return refused("another home took the thread meanwhile");
        }
        self.note(id, vec![]);
        say::result(format_args!("{id} owner: {} -> {}", shown(owner), self.own));
        Ok(())
    }
}

/// The thread that was said, which has to be written as a UUID is.
fn thread(said: &Said) -> Result<&str, No> {
    match said.values.get(THREAD).filter(|id| is_uuid(id)) {
        Some(id) => Ok(id),
        None => refused("Codex thread must be a canonical UUID"),
    }
}

impl Said {
    fn number(&self, name: &str, usual: usize) -> usize {
        let said = self.values.get(name).and_then(|text| text.parse().ok());
        said.unwrap_or(usual)
    }
}

fn shown(value: Option<impl ToString>) -> String {
    value.map_or(NOTHING.to_string(), |value| value.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_moment_is_filled_up_to_the_thousandth() {
        for (said, meant) in [
            ("2026-12-03", "2026-12-03T00:00:00.000Z"),
            ("2026-12-03Z", "2026-12-03T00:00:00.000Z"),
            ("2026-12-03T01", "2026-12-03T01:00:00.000Z"),
            ("2026-12-03T01:02", "2026-12-03T01:02:00.000Z"),
            ("2028-02-29T01:02:03Z", "2028-02-29T01:02:03.000Z"),
            ("2026-12-03T01:02:03.5", "2026-12-03T01:02:03.500Z"),
            ("2026-12-03T01:02:03.123456Z", "2026-12-03T01:02:03.123Z"),
        ] {
            assert_eq!(moment(said).as_deref(), Ok(meant), "{said}");
        }
        for bad in [
            "",
            "Z",
            "2026",
            "2026-12",
            "2026-13-01",
            "2026-02-29",
            "0000-01-01",
            "2026-12-03T",
            "2026-12-03T24",
            "2026-12-03T01:60",
            "2026-12-03T01:02:60",
            "2026-12-03 01:02",
            "2026-12-03T01:02.5",
            "2026-12-03T01:02:03.",
            "2026-12-03T01:02:03.1234567",
            "2026-12-03T01:02:03+09:00",
            "２026-12-03",
            "2026-12-0é",
        ] {
            assert!(moment(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_count_is_a_whole_number() {
        assert_eq!(count("007").as_deref(), Ok("7"));
        for bad in ["", "-1", "1.5", "x", " 1"] {
            assert!(count(bad).is_err(), "{bad}");
        }
    }
}
