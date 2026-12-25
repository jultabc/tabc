//! What nodes are doing, read from the terminal and from the session files of an agent product,
//! and written to the ledger before the roster is read.

use crate::log;
use std::collections::HashSet;
use std::fs;
use std::io::{self, ErrorKind, Read};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};
use tabc_core::clock;
use tabc_core::error::CoreError;
use tabc_core::fields::{Field, Fields, NULL};
use tabc_core::ledger::{Activity, Ledger, Place, Seen, Writer};
use tabc_core::text::strip;

/// The AppleScript that lists every terminal tab with whether it is working: one line for each,
/// its name, a tab, `true` or `false`.
const ITERM_PROBE: &str = r#"tell application "iTerm2"
set out to ""
repeat with w in windows
  repeat with t in tabs of w
    repeat with s in sessions of t
      set out to out & (name of s) & "\t" & (is processing of s) & linefeed
    end repeat
  end repeat
end repeat
return out
end tell"#;

/// The program that runs the script, how long it may take, and how often it is looked at.
const PROBE_PROGRAM: &str = "osascript";
const PROBE_LIMIT: Duration = Duration::from_secs(3);
const PROBE_POLL: Duration = Duration::from_millis(10);

/// Most characters of a failed query's error text that are kept.
const REASON_MAX: usize = 120;

/// Where the session files are, below the home directory, and what their names end with.
const SESSIONS_DIR: [&str; 2] = [".claude", "sessions"];
const SESSION_SUFFIX: &[u8] = b".json";

/// The word of a terminal line that means the tab is working.
const BUSY_WORD: &str = "true";

/// What one reading says of a node.
struct Reading {
    node: String,
    activity: Activity,
    at: String,
    instance: Option<String>,
}

/// Takes the ledger path; asks the terminal and reads the session files, then writes the
/// activity of the registered nodes in one transaction. Every reading is taken before the
/// ledger is touched. A reading that cannot be used is skipped and its reason logged; nothing is
/// written when no reading is left.
pub fn refresh(ledger: &Place) -> Result<(), CoreError> {
    let terminal = terminal_readings();
    let sessions = session_readings();
    if terminal.is_empty() && sessions.is_empty() {
        return Ok(());
    }
    let names: Vec<String> = terminal
        .iter()
        .chain(&sessions)
        .map(|r| r.node.clone())
        .collect();
    let registered: HashSet<String> = Ledger::open(ledger)?
        .snapshot()?
        .registered(&names)?
        .into_iter()
        .collect();
    let by_terminal: HashSet<String> = terminal
        .iter()
        .filter(|r| registered.contains(&r.node))
        .map(|r| r.node.clone())
        .collect();
    let seen: Vec<Seen> = terminal
        .into_iter()
        .chain(
            sessions
                .into_iter()
                .filter(|r| !by_terminal.contains(&r.node)),
        )
        .filter(|r| registered.contains(&r.node))
        .map(|r| Seen {
            node: r.node,
            activity: r.activity,
            at: r.at,
            instance: r.instance,
        })
        .collect();
    if seen.is_empty() {
        return Ok(());
    }
    Writer::open(ledger)?.record_activity(&seen)
}

/// Returns what the terminal says of its tabs, or nothing when it cannot be asked.
fn terminal_readings() -> Vec<Reading> {
    let output = match terminal_output() {
        Ok(output) => output,
        Err(why) => {
            log::line(format_args!("presence: {}", why.escape_debug()));
            return Vec::new();
        }
    };
    let at = clock::now_iso();
    let mut found = Vec::new();
    for line in lines_of(&output) {
        let Some((name, working)) = line.split_once('\t') else {
            continue;
        };
        let activity = if strip(working).to_lowercase() == BUSY_WORD {
            Activity::Busy
        } else {
            Activity::Idle
        };
        found.push(Reading {
            node: strip(name).to_string(),
            activity,
            at: at.clone(),
            instance: None,
        });
    }
    found
}

/// Runs the terminal query once; returns what it printed. The error is a sentence for the log:
/// the program did not start, did not end within `PROBE_LIMIT` (and was ended), failed, or printed
/// text that is not UTF-8.
fn terminal_output() -> Result<String, String> {
    let mut child = Command::new(PROBE_PROGRAM)
        .args(["-e", ITERM_PROBE])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("could not run the terminal query: {e}"))?;
    let (stdout, stderr) = (collect(child.stdout.take()), collect(child.stderr.take()));
    let deadline = Instant::now() + PROBE_LIMIT;
    let too_slow = || {
        format!(
            "terminal query took more than {} seconds",
            PROBE_LIMIT.as_secs()
        )
    };
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => thread::sleep(PROBE_POLL),
            Ok(None) => {
                end(&mut child);
                return Err(too_slow());
            }
            Err(e) => {
                end(&mut child);
                return Err(format!("could not wait for the terminal query: {e}"));
            }
        }
    };
    let left = || deadline.saturating_duration_since(Instant::now());
    let (Ok(out), Ok(err)) = (stdout.recv_timeout(left()), stderr.recv_timeout(left())) else {
        return Err(too_slow());
    };
    let unread = |e: io::Error| format!("the answer of the terminal query cannot be read: {e}");
    let (out, err) = (out.map_err(unread)?, err.map_err(unread)?);
    let (Ok(out), Ok(err)) = (String::from_utf8(out), String::from_utf8(err)) else {
        return Err("terminal query printed text that is not UTF-8".to_string());
    };
    if !status.success() {
        let code = status
            .code()
            .map_or("signal".to_string(), |c| c.to_string());
        let reason: String = strip(&err).chars().take(REASON_MAX).collect();
        let reason = if reason.is_empty() {
            "no reason given"
        } else {
            &reason
        };
        return Err(format!("terminal query failed (code {code}): {reason}"));
    }
    Ok(out)
}

/// Takes a pipe; returns what will be read from it to its end, or why it could not be, in
/// another thread.
fn collect(pipe: Option<impl Read + Send + 'static>) -> Receiver<io::Result<Vec<u8>>> {
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let read = match pipe {
            Some(mut pipe) => pipe.read_to_end(&mut bytes).map(|_| bytes),
            None => Err(io::Error::other("no pipe")),
        };
        // Dropped when nothing waits for it any more.
        let _ = send.send(read);
    });
    receive
}

/// Ends a process and collects it.
fn end(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

/// Takes text; returns its lines the way Python's `str.splitlines` cuts them.
fn lines_of(text: &str) -> Vec<&str> {
    const CUTS: &str = "\n\r\u{b}\u{c}\u{1c}\u{1d}\u{1e}\u{85}\u{2028}\u{2029}";
    let mut lines = Vec::new();
    let (mut start, mut chars) = (0, text.char_indices().peekable());
    while let Some((i, c)) = chars.next() {
        if !CUTS.contains(c) {
            continue;
        }
        lines.push(&text[start..i]);
        start = i + c.len_utf8();
        if c == '\r' && chars.peek().is_some_and(|(_, next)| *next == '\n') {
            chars.next();
            start += 1;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Returns what the session files say of their nodes. A file that cannot be used is skipped and
/// its reason logged; a missing directory is not a reason.
fn session_readings() -> Vec<Reading> {
    let Some(home) = std::env::home_dir() else {
        log::line(format_args!(
            "presence: no home directory for session files"
        ));
        return Vec::new();
    };
    let dir = SESSIONS_DIR.iter().fold(home, |path, part| path.join(part));
    let entries = match fs::read_dir(&dir) {
        Ok(entries) => entries,
        Err(e) => {
            if e.kind() != ErrorKind::NotFound {
                log::line(format_args!(
                    "presence: session files cannot be listed: {e}"
                ));
            }
            return Vec::new();
        }
    };
    let mut found = Vec::new();
    for entry in entries {
        let entry = match entry {
            Ok(entry) => entry,
            Err(e) => {
                log::line(format_args!(
                    "presence: a session file cannot be listed: {e}"
                ));
                continue;
            }
        };
        let name = entry.file_name();
        if !std::os::unix::ffi::OsStrExt::as_bytes(name.as_os_str()).ends_with(SESSION_SUFFIX) {
            continue;
        }
        match session_reading(&entry.path()) {
            Ok(Some(reading)) => found.push(reading),
            Ok(None) => {}
            Err(why) => log::line(format_args!("presence: session file {why}")),
        }
    }
    found
}

/// Takes a session file; returns what it says, `None` when it is not about a working or idle
/// node, or why the file cannot be used. Only the fields that are used are decoded.
fn session_reading(path: &Path) -> Result<Option<Reading>, String> {
    let bytes = fs::read(path).map_err(|e| format!("cannot be read: {}", e.kind()))?;
    let fields = Fields::read(&bytes).map_err(|why| format!("is {why}"))?;
    let node = match fields.get("name") {
        Field::Absent | Field::Other(NULL) => return Ok(None),
        Field::Text(name) if name.is_empty() => return Ok(None),
        Field::Text(name) => name,
        _ => return Err("has a name that is not text".to_string()),
    };
    let activity = match fields.get("status") {
        Field::Text(status) if status == "busy" => Activity::Busy,
        Field::Text(status) if status == "idle" => Activity::Idle,
        _ => return Ok(None),
    };
    let modified = fs::metadata(path)
        .and_then(|m| m.modified())
        .map_err(|e| format!("has no time: {}", e.kind()))?;
    Ok(Some(Reading {
        node,
        activity,
        at: clock::iso_utc(clock::seconds(modified)),
        instance: Some(process_text(&fields)?),
    }))
}

/// Takes the fields of a session file; returns its `pid`: a text decoded, a whole number but zero
/// as it is written, "" for any other value.
fn process_text(fields: &Fields) -> Result<String, String> {
    let written = match fields.get("pid") {
        Field::Text(text) => return Ok(text),
        Field::BrokenText => return Err("has a pid that is not text".to_string()),
        _ => fields.written("pid"),
    };
    let digits = written.strip_prefix('-').unwrap_or(written);
    let whole = digits != "0" && digits.bytes().all(|b| b.is_ascii_digit());
    Ok(if whole { written } else { "" }.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lines_are_cut_where_python_cuts_them() {
        assert_eq!(lines_of("a\nb\r\nc\rd\u{2028}e"), ["a", "b", "c", "d", "e"]);
        assert_eq!(lines_of("a\n\nb\n"), ["a", "", "b"]);
        assert!(lines_of("").is_empty());
    }

    #[test]
    fn a_pid_is_text_or_a_whole_number() {
        for (pid, want) in [
            ("123", "123"),
            ("-5", "-5"),
            ("99999999999999999999", "99999999999999999999"),
            ("0", ""),
            ("-0", ""),
            ("null", ""),
            (r#""x1""#, "x1"),
            ("true", ""),
            ("1.5", ""),
            ("1e3", ""),
            ("[1]", ""),
        ] {
            let fields = Fields::read(format!(r#"{{"pid": {pid}}}"#).as_bytes()).unwrap();
            assert_eq!(process_text(&fields).unwrap(), want, "{pid}");
        }
        assert_eq!(process_text(&Fields::default()).unwrap(), "");
        let broken = Fields::read(br#"{"pid": "\ud83d"}"#).unwrap();
        assert!(process_text(&broken).is_err());
    }
}
