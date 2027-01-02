//! What nodes are doing, read from the terminal and from the session files of an agent product,
//! and written to the ledger before the roster is read.

use crate::log;
use crate::shown;
use std::collections::HashSet;
use std::fs;
use std::io::ErrorKind;
use std::path::Path;
use std::time::Duration;
use tabc_core::clock;
use tabc_core::error::CoreError;
use tabc_core::fields::{Field, Fields, NULL};
use tabc_core::ledger::{Activity, Ledger, Place, Seen};
use tabc_core::program::{run, Failure, SCRIPT_RUNNER};
use tabc_core::text::{lines, strip};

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

/// How long the script may take.
const PROBE_LIMIT: Duration = Duration::from_secs(3);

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
/// written when no reading is left, or while another process holds the ledger.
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
    let what = format_args!("activity, nodes: {}", seen.len());
    shown::note(ledger, what, |ledger| ledger.record_activity(&seen))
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
    for line in lines(&output) {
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
/// the program did not start, did not end within `PROBE_LIMIT` (and was ended), could not be
/// awaited or read, failed, or printed text that is not UTF-8.
fn terminal_output() -> Result<String, String> {
    let ended = run(SCRIPT_RUNNER, &["-e", ITERM_PROBE], PROBE_LIMIT).map_err(|e| match e {
        Failure::NotStarted(e) => format!("could not run the terminal query: {e}"),
        Failure::TooSlow => format!(
            "terminal query took more than {} seconds",
            PROBE_LIMIT.as_secs()
        ),
        Failure::NotAwaited(e) => format!("could not wait for the terminal query: {e}"),
        Failure::Unread(e) => {
            format!("the answer of the terminal query cannot be read: {e}")
        }
    })?;
    let (Ok(out), Ok(err)) = (String::from_utf8(ended.out), String::from_utf8(ended.err)) else {
        return Err("terminal query printed text that is not UTF-8".to_string());
    };
    if !ended.status.success() {
        let code = ended
            .status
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
