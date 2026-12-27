//! The log: lines on standard output.

use std::fmt::Display;
use std::io::{self, Write};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Condvar, LazyLock, Mutex, MutexGuard, PoisonError};
use std::thread;
use std::time::Duration;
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
        let _ = self.lines.send(format!("[tabd] {text}\n"));
        let mut now = changed
            .wait_timeout_while(now, self.wait, |now| now.written < own)
            .unwrap_or_else(PoisonError::into_inner)
            .0;
        now.is_stuck |= now.written < own;
    }
}

fn held(count: &Mutex<Count>) -> MutexGuard<'_, Count> {
    count.lock().unwrap_or_else(PoisonError::into_inner)
}

fn write_all(mut out: impl Write, lines: &Receiver<String>, counted: &(Mutex<Count>, Condvar)) {
    let (count, changed) = counted;
    for line in lines {
        let _ = out.write_all(line.as_bytes()).and_then(|()| out.flush());
        let left_out = {
            let mut now = held(count);
            now.written += 1;
            now.is_stuck &= now.written < now.given;
            changed.notify_all();
            match now.is_stuck {
                true => 0,
                false => std::mem::take(&mut now.left_out),
            }
        };
        if left_out > 0 {
            let _ = writeln!(out, "[tabd] lines left out: {left_out}");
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

    #[test]
    fn a_log_that_nobody_reads_holds_up_one_line_and_no_more() {
        const WAIT: Duration = Duration::from_millis(200);
        const LIMIT: Duration = Duration::from_secs(10);
        let (mut reader, writer) = UnixStream::pair().unwrap();
        reader.set_read_timeout(Some(LIMIT)).unwrap();
        let log = Log::to(writer, WAIT);
        log.line("first");
        let mut first = [0; 13];
        reader.read_exact(&mut first).unwrap();
        assert_eq!(&first, b"[tabd] first\n");

        let began = Instant::now();
        let long = "x".repeat(1 << 20);
        log.line(&long);
        assert!(began.elapsed() >= WAIT);
        let began = Instant::now();
        (0..100).for_each(|_| log.line("left out"));
        assert!(began.elapsed() < WAIT);

        let mut read = BufReader::new(reader).lines().map(Result::unwrap);
        assert_eq!(read.next(), Some(format!("[tabd] {long}")));
        assert_eq!(read.next().unwrap(), "[tabd] lines left out: 100");
        log.line("again");
        assert_eq!(read.next().unwrap(), "[tabd] again");
    }
}
