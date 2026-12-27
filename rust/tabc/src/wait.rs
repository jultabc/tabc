//! `wait`: stays until a node has new unopened mail, and says so in one line.
//!
//! It asks tabd again and again. With the usual options it asks once and then reads the wake marker,
//! a file that tabd rewrites for a node that waits. It asks again to stay one, and when the file is
//! that of another start of tabd or stands still. Nothing is opened or marked.

use crate::bus::{acting_node, Bus};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::options::Given;
use crate::print::Printed;
use crate::status::{count, marker, marker_path, NoCount, LEAN, NOT_CLEAR};
use serde_json::Value;
use std::fs;
use std::ops::RangeInclusive;
use std::path::Path;
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};
use tabc_core::ring;
use tabc_core::wake_marker::Marker;

pub const EVERY: &str = "--every";
pub const EVERY_USUAL: &str = "10";
pub const EVERY_SEC: RangeInclusive<f64> = 2.0..=600.0;

pub const MAX_FAILURES: &str = "--max-failures";
pub const MAX_FAILURES_USUAL: &str = "5";
pub const FAILURES: RangeInclusive<u32> = 1..=100;

/// How long after the last new line of the marker tabd has to answer.
const ANSWER_WITHIN: Duration = Duration::from_secs(60);

/// How the marker is read. `still`: the readings in a row without a new line, and `readings`: all
/// readings, after which tabd is asked again.
struct Pace {
    every: Duration,
    still: u32,
    readings: u32,
}

const PACE: Pace = Pace {
    every: Duration::from_secs(2),
    still: 5,
    readings: 150,
};

/// Why the marker is read no longer.
#[derive(Debug, PartialEq)]
enum Read {
    /// There is more unopened mail than before: the doorbell line.
    Rose(String),
    /// tabd is to be asked. `moved`: when the last new line was read.
    Ask { moved: Instant },
}

/// How many letters were not opened when it was last looked; `None` before the first look.
struct Base(Option<u64>);

impl Base {
    /// Takes the number of now; returns whether it is more than before.
    fn rises_to(&mut self, unopened: u64) -> bool {
        let before = self.0.replace(unopened);
        before.is_some_and(|before| unopened > before)
    }
}

pub fn wait(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = acting_node(given.get("--node"), out)?;
    let every = given.number(EVERY).filter(|sec| EVERY_SEC.contains(sec));
    let Some(every) = every.map(Duration::from_secs_f64) else {
        let (least, most) = EVERY_SEC.into_inner();
        out.line(format!("{EVERY} must be {least} to {most} seconds"));
        return Err(Ending::said(REFUSED));
    };
    let max_failures = given.number(MAX_FAILURES);
    let Some(max_failures) = max_failures.filter(|count| FAILURES.contains(count)) else {
        let (least, most) = FAILURES.into_inner();
        out.line(format!("{MAX_FAILURES} must be {least} to {most}"));
        return Err(Ending::said(REFUSED));
    };
    let bus = Bus::of(Some(&node), out)?;
    let follow = given.has("--follow");
    let is_usual = |name: &str, usual: &str| given.text(name) == usual;
    let mut by_marker =
        !follow && is_usual(EVERY, EVERY_USUAL) && is_usual(MAX_FAILURES, MAX_FAILURES_USUAL);
    let mut base = Base(given.has("--wake-on-existing").then_some(0));
    let mut failures = 0;
    let mut answered = None;
    loop {
        let found = match answered.take() {
            Some(found) => Ok(found),
            None => count(&bus, if by_marker { LEAN } else { "" })?,
        };
        let (answer, unopened) = match found {
            Ok(found) => found,
            Err(no) if !no.again => return Err(refused(&no, out)),
            Err(no) => {
                failures += 1;
                if failures >= max_failures {
                    let why = format!("/status failed {failures} times in a row ({})", no.why);
                    return Err(stopped(&why, out));
                }
                thread::sleep(every);
                continue;
            }
        };
        failures = 0;
        let start = by_marker.then(|| marker(&answer)).flatten();
        by_marker = start.is_some();
        let unopened = start.as_ref().map_or(unopened, |start| start.unread);
        if base.rises_to(unopened) {
            out.line(ring::in_one_line(answer["ring"].as_str(), unopened));
            if !follow {
                return Ok(());
            }
            out.write()?;
        } else if let Some(start) = start {
            let path = marker_path(&bus).ok();
            match path.and_then(|path| watch(|| read_marker(&path), &start, &mut base, &PACE)) {
                Some(Read::Rose(ring)) => {
                    out.line(ring);
                    return Ok(());
                }
                Some(Read::Ask { moved }) => {
                    answered = Some(answer_until(&bus, moved + ANSWER_WITHIN, every, out)?);
                    continue;
                }
                None => by_marker = false,
            }
        }
        thread::sleep(every);
    }
}

fn refused(no: &NoCount, out: &mut Printed) -> Ending {
    out.line(format!("wait refused: {}", no.why));
    Ending::said(REFUSED)
}

fn stopped(why: &str, out: &mut Printed) -> Ending {
    out.line(format!("wait stopped: {why} — {NOT_CLEAR}"));
    Ending::said(FAILED)
}

/// The count in the marker, and the doorbell line; `None` when it is no plain file with one line.
fn read_marker(path: &Path) -> Option<(Marker, String)> {
    if !fs::symlink_metadata(path).ok()?.is_file() {
        return None;
    }
    let text = fs::read_to_string(path).ok()?;
    let (marker, ring) = Marker::read(&text)?;
    Some((marker, ring.to_string()))
}

/// Looks at the marker until there is more unopened mail or tabd is to be asked. `start` is the
/// count tabd says it wrote; `None` when the marker does not hold that one or a later one.
fn watch(
    mut look: impl FnMut() -> Option<(Marker, String)>,
    start: &Marker,
    base: &mut Base,
    pace: &Pace,
) -> Option<Read> {
    let (now, _) = look()?;
    if now.boot != start.boot || now.seq < start.seq {
        return None;
    }
    let (mut last, mut moved, mut still) = (start.seq, Instant::now(), 0);
    for _ in 0..pace.readings {
        thread::sleep(pace.every);
        match look() {
            Some((now, _)) if now.boot != start.boot => break,
            Some((now, ring)) if now.seq > last => {
                if base.rises_to(now.unread) {
                    return Some(Read::Rose(ring::in_one_line(Some(&ring), now.unread)));
                }
                (last, moved, still) = (now.seq, Instant::now(), 0);
            }
            _ => still += 1,
        }
        if still >= pace.still {
            break;
        }
    }
    Some(Read::Ask { moved })
}

/// Asks tabd for the count until it answers; the command ends when it has not by `end`.
fn answer_until(
    bus: &Bus,
    end: Instant,
    every: Duration,
    out: &mut Printed,
) -> Result<(Value, u64), Ending> {
    loop {
        let (answers, answer) = mpsc::channel();
        let asking = bus.clone();
        thread::spawn(move || answers.send(count(&asking, LEAN)));
        match answer.recv_timeout(end.saturating_duration_since(Instant::now())) {
            Ok(Ok(Ok(found))) => return Ok(found),
            Ok(Ok(Err(no))) if !no.again => return Err(refused(&no, out)),
            Ok(Ok(Err(_))) => {}
            Ok(Err(ending)) => return Err(ending),
            Err(_) => {
                let within = ANSWER_WITHIN.as_secs();
                let why = format!("tabd gave no full answer within {within} s");
                return Err(stopped(&why, out));
            }
        }
        thread::sleep(every.min(end.saturating_duration_since(Instant::now())));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;

    const AT_ONCE: Pace = Pace {
        every: Duration::ZERO,
        still: 5,
        readings: 15,
    };

    fn count_of(boot: &str, seq: u64, unread: u64) -> Marker {
        let boot = boot.to_string();
        Marker { boot, seq, unread }
    }

    /// Finds these at the first readings, and the last one at all that follow. Returns what came of
    /// it, the base after it, which was 1, and how often it was read.
    fn read(found: Vec<Option<(Marker, &str)>>) -> (Option<Read>, Option<u64>, usize) {
        let (mut base, mut times) = (Base(Some(1)), 0);
        let look = || {
            times += 1;
            let now = found.get(times - 1).or(found.last())?.as_ref();
            now.map(|(marker, ring)| {
                let Marker { boot, seq, unread } = marker;
                (count_of(boot, *seq, *unread), ring.to_string())
            })
        };
        let read = watch(look, &count_of("b", 5, 1), &mut base, &AT_ONCE);
        (read, base.0, times)
    }

    /// A line of the start of tabd that is asked first.
    fn line(seq: u64, unread: u64, ring: &str) -> Option<(Marker, &str)> {
        Some((count_of("b", seq, unread), ring))
    }

    #[test]
    fn a_rise_is_told_and_a_fall_is_followed() {
        let rose = |ring: &str| Some(Read::Rose(ring.to_string()));
        let (found, base, times) = read(vec![line(5, 1, "x"), line(6, 2, "y z")]);
        assert_eq!((found, base, times), (rose("y z"), Some(2), 2));
        let fell = vec![line(5, 1, "x"), line(6, 0, "x"), line(7, 1, "again")];
        assert_eq!(read(fell).0, rose("again"));
        let hidden = vec![line(5, 1, "x"), line(6, 2, "a\u{202e}")];
        assert_eq!(read(hidden).0, rose("[dm/tac] 2 unread"));
        let (found, base, _) = read(vec![line(6, 1, "x"), line(5, 9, "x")]);
        assert!(matches!(found, Some(Read::Ask { .. })));
        assert_eq!(base, Some(1));
    }

    #[test]
    fn tabd_is_asked_when_the_file_stands_still_or_is_of_another_start() {
        // The first reading does not count as one that stands still.
        let still = 1 + AT_ONCE.still as usize;
        let another = Some((count_of("c", 1, 1), "x"));
        let new_lines = (5..5 + 40).map(|seq| line(seq, 1, "x")).collect();
        for (n, (found, times)) in [
            (vec![line(5, 1, "x")], still),
            (vec![line(5, 1, "x"), None], still),
            (
                vec![line(5, 1, "x"), line(5, 1, "x"), line(6, 1, "x")],
                2 + still,
            ),
            (vec![line(5, 1, "x"), line(6, 1, "x"), another], 3),
            (new_lines, 1 + AT_ONCE.readings as usize),
        ]
        .into_iter()
        .enumerate()
        {
            let (read, _, read_times) = read(found);
            assert!(matches!(read, Some(Read::Ask { .. })), "{n}");
            assert_eq!(read_times, times, "{n}");
        }
    }

    #[test]
    fn what_tabd_has_to_answer_after_is_the_last_new_line() {
        let slow = Pace {
            every: Duration::from_millis(5),
            ..AT_ONCE
        };
        let mut new_line = None;
        let mut seq = 5;
        let look = || {
            if seq == 6 && new_line.is_none() {
                new_line = Some(Instant::now());
            }
            let now = Some((count_of("b", seq, 1), "x".to_string()));
            seq = 6;
            now
        };
        let read = watch(look, &count_of("b", 5, 1), &mut Base(Some(1)), &slow);
        let Some(Read::Ask { moved }) = read else {
            panic!("{read:?}");
        };
        assert!(moved >= new_line.unwrap());
    }

    #[test]
    fn a_marker_without_the_count_of_the_answer_is_not_read() {
        for found in [Some((count_of("c", 5, 1), "x")), line(4, 1, "x"), None] {
            assert_eq!(read(vec![found]), (None, Some(1), 1));
        }
    }

    #[test]
    fn a_marker_is_a_plain_file_with_one_line() {
        let path = env::temp_dir().join(format!("tabc-wait-{}", std::process::id()));
        assert_eq!(read_marker(&path), None);
        fs::write(&path, count_of("b", 5, 1).line("x y")).unwrap();
        assert_eq!(
            read_marker(&path),
            Some((count_of("b", 5, 1), "x y".into()))
        );
        fs::write(&path, "v4").unwrap();
        assert_eq!(read_marker(&path), None);
        fs::remove_file(&path).unwrap();
        assert_eq!(read_marker(&env::temp_dir()), None);
    }
}
