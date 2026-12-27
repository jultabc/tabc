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
            match path.and_then(|path| watch(&path, &start, &mut base, &PACE)) {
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

/// Reads the marker until there is more unopened mail or tabd is to be asked. `start` is the count
/// tabd says it wrote; `None` when the file does not hold that one or a later one.
fn watch(path: &Path, start: &Marker, base: &mut Base, pace: &Pace) -> Option<Read> {
    let (now, _) = read_marker(path)?;
    if now.boot != start.boot || now.seq < start.seq {
        return None;
    }
    let (mut last, mut moved, mut still) = (start.seq, Instant::now(), 0);
    for _ in 0..pace.readings {
        thread::sleep(pace.every);
        match read_marker(path) {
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
    use std::path::PathBuf;

    const FAST: Pace = Pace {
        every: Duration::from_millis(20),
        still: 5,
        readings: 15,
    };

    fn count_of(boot: &str, seq: u64, unread: u64) -> Marker {
        let boot = boot.to_string();
        Marker { boot, seq, unread }
    }

    /// Reads a file that holds each of these lines for a while, the last one to the end; returns
    /// what came of it, the base after it, and how long the last line stood.
    fn read(name: &str, base: u64, lines: Vec<String>) -> (Option<Read>, Option<u64>, Duration) {
        let path: PathBuf =
            env::temp_dir().join(format!("tabc-wait-{}-{name}", std::process::id()));
        let new = path.with_extension("tmp");
        let put = move |line: &str, path: &Path| {
            fs::write(&new, line).unwrap();
            fs::rename(&new, path).unwrap();
        };
        put(&lines[0], &path);
        let target = path.clone();
        let writer = thread::spawn(move || {
            for line in &lines[1..] {
                thread::sleep(FAST.every * 2);
                put(line, &target);
            }
            Instant::now()
        });
        let mut base = Base(Some(base));
        let read = watch(&path, &count_of("b", 5, 1), &mut base, &FAST);
        let ended = Instant::now();
        let stood = ended.saturating_duration_since(writer.join().unwrap());
        fs::remove_file(&path).unwrap();
        (read, base.0, stood)
    }

    #[test]
    fn a_rise_is_told_and_a_fall_is_followed() {
        let line = |seq, unread, ring: &str| count_of("b", seq, unread).line(ring);
        let rose = |ring: &str| Some(Read::Rose(ring.to_string()));
        let (found, _, _) = read("rise", 1, vec![line(5, 1, "x"), line(6, 2, "y z")]);
        assert_eq!(found, rose("y z"));
        let lines = vec![line(5, 1, "x"), line(6, 0, "x"), line(7, 1, "again")];
        assert_eq!(read("fall", 1, lines).0, rose("again"));
        let (found, _, _) = read("hidden", 1, vec![line(5, 1, "x"), line(6, 2, "a\u{202e}")]);
        assert_eq!(found, rose("[dm/tac] 2 unread"));
        let (found, base, _) = read("old", 1, vec![line(6, 1, "x"), line(6, 9, "x")]);
        assert!(matches!(found, Some(Read::Ask { .. })));
        assert_eq!(base, Some(1));
    }

    #[test]
    fn tabd_is_asked_when_the_file_stands_still_or_is_of_another_start() {
        let line = |boot: &str, seq| count_of(boot, seq, 1).line("x");
        let still = FAST.every * (FAST.still - 1);
        for last in [line("b", 6), "no line".to_string()] {
            let (found, _, stood) = read("still", 1, vec![line("b", 5), last]);
            assert!(matches!(found, Some(Read::Ask { .. })) && stood >= still / 2);
        }
        let (found, _, stood) = read("start", 1, vec![line("b", 5), line("c", 1)]);
        assert!(matches!(found, Some(Read::Ask { .. })) && stood < still);
        let many = (5..5 + 40).map(|seq| line("b", seq)).collect();
        let began = Instant::now();
        assert!(matches!(read("many", 1, many).0, Some(Read::Ask { .. })));
        assert!(began.elapsed() >= FAST.every * FAST.readings);
    }

    #[test]
    fn a_file_without_the_count_of_the_answer_is_not_read() {
        for text in [
            count_of("c", 5, 1).line("x"),
            count_of("b", 4, 1).line("x"),
            "v4".to_string(),
        ] {
            assert_eq!(read("none", 1, vec![text]).0, None);
        }
        let none = env::temp_dir().join("tabc-wait-no-such-file");
        let start = count_of("b", 5, 1);
        assert_eq!(watch(&none, &start, &mut Base(None), &FAST), None);
    }
}
