//! The log: lines on standard output, each with its time.

use std::fmt::Display;
use std::io::{self, Write};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Condvar, LazyLock, Mutex, MutexGuard, PoisonError};
use std::thread;
use std::time::Duration;
use tabc_core::clock;
use tabc_core::refusal::Refusal;
use tabc_core::text::one_line;

/// How many characters of what a client says of itself a line holds.
const SAID_MOST: usize = 200;

/// How long a line may take to be written before the server goes on without it.
const WRITE_WAIT: Duration = Duration::from_secs(1);

static STANDARD: LazyLock<Log> = LazyLock::new(|| Log::to(io::stdout(), WRITE_WAIT));

/// Writes one line, and returns when it is written. A log that nobody reads or can write to does
/// not stop the server: see `Log::line`.
pub fn line(text: impl Display) {
    STANDARD.line(&text.to_string());
}

/// Lines written by a thread of its own, in the order they came.
struct Log {
    lines: Sender<String>,
    count: Arc<(Mutex<Count>, Condvar)>,
    wait: Duration,
}

#[derive(Default)]
struct Count {
    given: u64,
    written: u64,
    /// A line took too long and is not written yet.
    is_stuck: bool,
    /// The lines that were left out since.
    left_out: u64,
}

impl Count {
    /// Counts a line as written; returns the line that says how many were left out, when that is
    /// over. Its time is not after that of any line given later.
    fn one_written(&mut self) -> Option<String> {
        self.written += 1;
        self.is_stuck &= self.written < self.given;
        if self.is_stuck || self.left_out == 0 {
            return None;
        }
        let left_out = std::mem::take(&mut self.left_out);
        Some(timed(&format!("lines left out: {left_out}")))
    }
}

impl Log {
    fn to(out: impl Write + Send + 'static, wait: Duration) -> Log {
        let (lines, waiting) = mpsc::channel();
        let count = Arc::default();
        let counted = Arc::clone(&count);
        // Without the thread no line is written, and the first one waits in vain.
        let _ = thread::Builder::new().spawn(move || write_all(out, &waiting, &counted));
        Log { lines, count, wait }
    }

    /// Waits until the line is written, at most `wait`. After a line that took longer, lines are
    /// left out at once until it is written; then their number is written.
    fn line(&self, text: &str) {
        let (count, changed) = &*self.count;
        let mut now = held(count);
        if now.is_stuck {
            now.left_out += 1;
            return;
        }
        now.given += 1;
        let own = now.given;
        let _ = self.lines.send(timed(text));
        let mut now = changed
            .wait_timeout_while(now, self.wait, |now| now.written < own)
            .unwrap_or_else(PoisonError::into_inner)
            .0;
        now.is_stuck |= now.written < own;
    }
}

/// The text as a line of the log, with the time now in UTC.
fn timed(text: &str) -> String {
    format!("[tabd] {} {text}\n", clock::now_iso())
}

fn held(count: &Mutex<Count>) -> MutexGuard<'_, Count> {
    count.lock().unwrap_or_else(PoisonError::into_inner)
}

fn write_all(mut out: impl Write, lines: &Receiver<String>, counted: &(Mutex<Count>, Condvar)) {
    let (count, changed) = counted;
    for line in lines {
        let _ = out.write_all(line.as_bytes()).and_then(|()| out.flush());
        let left_out = held(count).one_written();
        changed.notify_all();
        if let Some(line) = left_out {
            let _ = out.write_all(line.as_bytes());
        }
    }
}

/// Notes whether the reply target that was refused to `node` exists, which the answer does not say.
pub fn unavailable_target(node: &str, refusal: &Refusal) {
    if let Some(reason) = refusal.internal {
        let target = refusal.details["target"].as_str().unwrap_or_default();
        line(format_args!(
            "reply target unavailable node={node} target='{target}' reason={reason}"
        ));
    }
}

/// What a client says of itself, as a line of the log or a column of the ledger holds it.
pub fn said(text: &str) -> String {
    one_line(text, SAID_MOST)
}

/// Notes how many tac memberships of a name were ended, when there were any: those of the node that
/// is purged, or those that an earlier node left to the one that registers.
pub fn memberships_dropped(what: &str, node: &str, count: usize) {
    if count > 0 {
        line(format_args!(
            "{what} node={node}: ended {count} tac memberships of this name"
        ));
    }
}

/// Notes a change in one line: its path or action, who made it, and what the request `said`, each
/// with its name. Nothing proves the maker a request names.
pub fn change(what: &str, signer: &str, said: &[(&str, Option<&str>)]) {
    let mut noted = format!("{what} signer={signer}");
    for (name, text) in said {
        if let Some(text) = text {
            noted.push_str(&format!(" {name}={}", self::said(text)));
        }
    }
    line(format_args!("{noted}"));
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Read};
    use std::os::unix::net::UnixStream;
    use std::time::Instant;
    use tabc_core::expiry;

    /// Takes a line; returns its text, after a time that is within a minute of now.
    fn text_of(line: &str) -> &str {
        let (time, text) = line
            .strip_prefix("[tabd] ")
            .unwrap()
            .split_once(' ')
            .unwrap();
        let left = clock::seconds_until(expiry::moment(time).unwrap());
        assert!(time.ends_with("+00:00") && left.abs() < 60.0, "{time}");
        text
    }

    #[test]
    fn the_lines_left_out_are_told_once_when_no_line_waits() {
        let mut count = Count {
            given: 2,
            written: 0,
            is_stuck: true,
            left_out: 3,
        };
        assert_eq!(count.one_written(), None);
        let told = count.one_written().unwrap();
        assert_eq!(text_of(&told), "lines left out: 3\n");
        count.given += 1;
        assert_eq!(count.one_written(), None);
    }

    #[test]
    fn a_log_that_nobody_reads_holds_up_one_line_and_no_more() {
        const WAIT: Duration = Duration::from_millis(200);
        const LIMIT: Duration = Duration::from_secs(10);
        let (mut reader, writer) = UnixStream::pair().unwrap();
        reader.set_read_timeout(Some(LIMIT)).unwrap();
        let log = Log::to(writer, WAIT);
        log.line("first");
        let mut first = [0; "[tabd] 2026-03-01T00:00:00+00:00 first\n".len()];
        reader.read_exact(&mut first).unwrap();
        assert_eq!(text_of(str::from_utf8(&first).unwrap()), "first\n");

        let began = Instant::now();
        let long = "x".repeat(1 << 20);
        log.line(&long);
        assert!(began.elapsed() >= WAIT);
        let began = Instant::now();
        (0..100).for_each(|_| log.line("left out"));
        assert!(began.elapsed() < WAIT);

        let mut read = BufReader::new(reader).lines().map(Result::unwrap);
        assert_eq!(text_of(&read.next().unwrap()), long);
        assert_eq!(text_of(&read.next().unwrap()), "lines left out: 100");
        log.line("again");
        assert_eq!(text_of(&read.next().unwrap()), "again");
    }
}
