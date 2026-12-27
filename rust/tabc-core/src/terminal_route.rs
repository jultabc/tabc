//! The terminal tab or pane this command runs in, proved, and not only named by the environment.
//!
//! A route is taken only when the terminal it leads to is the controlling terminal of this
//! process or of an ancestor in the same session; or when the ancestor that starts the session is
//! left by a program that itself owns the foreground of that terminal and reads from it.

use crate::paths::{absolute, without_links};
use crate::process::{self, terminal, Processes, Row, Way};
use crate::program::{run, SCRIPT_RUNNER};
use crate::text::lines;
use std::env;
use std::ffi::OsString;
use std::io::{self, IsTerminal};
use std::path::{Path, PathBuf};
use std::time::Duration;

pub const TMUX: &str = "tmux";
pub const ITERM: &str = "iterm2";

/// Between the socket and the pane of a tmux target.
pub const PANE: char = '\t';

const TMUX_LIMIT: Duration = Duration::from_secs(2);
const ITERM_LIMIT: Duration = Duration::from_secs(5);

/// What was found of a route.
#[derive(Debug, PartialEq)]
pub enum Route {
    /// The environment names no terminal.
    Unnamed,
    /// It names one, and this process could not be shown to run in it.
    Unproved,
    Proved {
        adapter: &'static str,
        target: String,
    },
}

/// The route of this process.
pub fn find(processes: &impl Processes) -> Route {
    let Some((adapter, target)) = named() else {
        return Route::Unnamed;
    };
    let streams = [
        io::stdin().is_terminal(),
        io::stdout().is_terminal(),
        io::stderr().is_terminal(),
    ];
    let own = || {
        terminal_of(
            processes,
            std::process::id() as i32,
            streams.contains(&true),
        )
    };
    match leads_here(own, || terminal_behind(adapter, &target)) {
        true => Route::Proved { adapter, target },
        false => Route::Unproved,
    }
}

/// Whether the terminal of this process is the one behind the target, and still is afterwards.
fn leads_here(own: impl Fn() -> Option<String>, behind: impl FnOnce() -> Option<String>) -> bool {
    own().is_some_and(|before| behind().as_ref() == Some(&before) && own() == Some(before))
}

/// The adapter and the target the environment names.
fn named() -> Option<(&'static str, String)> {
    let text = |name: &str| {
        let value = env::var_os(name).filter(|value| !value.is_empty())?;
        Some(value.to_string_lossy().into_owned())
    };
    if let (Some(pane), Some(tmux)) = (text("TMUX_PANE"), text("TMUX")) {
        let socket = OsString::from(tmux.split(',').next().unwrap_or_default());
        let socket = absolute(&socket, env::current_dir).unwrap_or(PathBuf::from(&socket));
        let socket = without_links(&socket);
        return Some((TMUX, format!("{}{PANE}{pane}", socket.display())));
    }
    text("ITERM_SESSION_ID").map(|session| (ITERM, session))
}

/// The controlling terminal of a process or of its nearest ancestor that has one, by the rules at
/// the top. `streams` says whether one of the standard streams of the process is a terminal: then a
/// process without a controlling terminal has left it.
pub fn terminal_of(processes: &impl Processes, pid: i32, streams: bool) -> Option<String> {
    let own = processes.row(pid)?;
    if own.terminal.is_some() || streams {
        return own.terminal;
    }
    let session = processes.session(pid)?;
    let (mut way, mut pid) = (Way::default(), own.parent);
    while way.goes_to(pid) {
        let row = processes.row(pid)?;
        if processes.session(pid)? != session {
            return row.terminal.filter(|t| owns(processes, pid, t));
        }
        if row.terminal.is_some() {
            return row.terminal;
        }
        pid = row.parent;
    }
    None
}

/// Whether a process of this user is the foreground of a terminal and reads from it. What it is
/// called does not count. What two looks, one after the other, do not both see is not so.
fn owns(processes: &impl Processes, pid: i32, terminal: &str) -> bool {
    let look = || {
        let row: Row = processes.row(pid)?;
        let input = processes.input(pid)?;
        Some((
            row,
            processes.arguments(pid)?,
            processes.executable(pid)?,
            input,
        ))
    };
    let Some(before) = look() else {
        return false;
    };
    let (row, _, _, input) = &before;
    row.user == process::user()
        && [row.group, row.foreground] == [pid, pid]
        && row.terminal.as_deref() == Some(terminal)
        && input == &Path::new("/dev").join(terminal)
        && look().as_ref() == Some(&before)
}

/// The terminal a target leads to now.
pub fn terminal_behind(adapter: &str, target: &str) -> Option<String> {
    let ended = match adapter {
        TMUX => {
            let (socket, pane) = tmux_pane(target)?;
            let args = [
                "-S",
                socket,
                "display-message",
                "-p",
                "-t",
                pane,
                "#{pane_tty}",
            ];
            run(TMUX, &args, TMUX_LIMIT)
        }
        ITERM => {
            let session = iterm_session(target)?;
            run(SCRIPT_RUNNER, &["-e", &iterm_script(session)], ITERM_LIMIT)
        }
        _ => return None,
    };
    let ended = ended.ok().filter(|ended| ended.status.success())?;
    let printed = String::from_utf8(ended.out).ok()?;
    let mut printed = lines(&printed).into_iter().filter(|l| !l.trim().is_empty());
    match (printed.next(), printed.next()) {
        (Some(name), None) => terminal(name),
        _ => None,
    }
}

/// The AppleScript that returns the terminal of the one session with this identifier.
fn iterm_script(session: &str) -> String {
    let one = r#"    if (count of matches) is 1 then
        return tty of item 1 of matches
    end if
    return """#;
    with_iterm_sessions(session, one)
}

/// Text as it stands between quotes in AppleScript.
pub fn script_text(text: &str) -> String {
    text.replace('\\', "\\\\").replace('"', "\\\"")
}

/// The identifier of the session a target of iTerm names; `None` when it names none.
pub fn iterm_session(target: &str) -> Option<&str> {
    target.rsplit(':').next().filter(|id| !id.is_empty())
}

/// The socket and the pane a target of tmux names; `None` when it does not name both.
pub fn tmux_pane(target: &str) -> Option<(&str, &str)> {
    let (socket, pane) = target.split_once(PANE)?;
    (!socket.is_empty() && !pane.is_empty()).then_some((socket, pane))
}

/// The AppleScript that finds the sessions of iTerm with this identifier, `matches`, and does
/// `then`.
pub fn with_iterm_sessions(session: &str, then: &str) -> String {
    let session = script_text(session);
    format!(
        r#"
tell application "iTerm2"
    set matches to {{}}
    repeat with w in windows
        repeat with t in tabs of w
            repeat with s in sessions of t
                if (id of s) is "{session}" then
                    copy s to end of matches
                end if
            end repeat
        end repeat
    end repeat
{then}
end tell
"#
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process::made_up::MadeUp;
    use std::cell::RefCell;

    const TTY: &str = "ttys001";
    const FRONT: i32 = 10;
    const SHELL: i32 = 20;
    const OWN: i32 = 21;

    /// A command below a shell of its own session, left by a program in a terminal.
    fn left() -> MadeUp {
        let mut all = MadeUp::default();
        let front = all.add(FRONT, 9, FRONT, &["/bin/front"]);
        (front.row.foreground, front.row.terminal) = (FRONT, Some(TTY.into()));
        front.input = format!("/dev/{TTY}").into();
        all.add(SHELL, FRONT, SHELL, &["/bin/zsh"]);
        all.add(OWN, SHELL, SHELL, &["/bin/tabc"]);
        all
    }

    #[test]
    fn the_nearest_terminal_counts() {
        let of = |change: fn(&mut MadeUp), streams| {
            let mut all = left();
            change(&mut all);
            terminal_of(&all, OWN, streams)
        };
        let in_it: fn(&mut MadeUp) = |all| all.one(OWN).row.terminal = Some("ttys002".into());
        assert_eq!(of(in_it, false).as_deref(), Some("ttys002"));
        assert_eq!(of(in_it, true).as_deref(), Some("ttys002"));
        let above: fn(&mut MadeUp) = |all| all.one(SHELL).row.terminal = Some("ttys003".into());
        assert_eq!(of(above, false).as_deref(), Some("ttys003"));
        assert_eq!(of(above, true), None);
        assert_eq!(of(|_| {}, false).as_deref(), Some(TTY));
        assert_eq!(of(|_| {}, true), None);
        let changes: &[fn(&mut MadeUp)] = &[
            |all| all.one(FRONT).row.user += 1,
            |all| all.one(FRONT).row.group = 5,
            |all| all.one(FRONT).row.foreground = 5,
            |all| all.one(FRONT).row.terminal = None,
            |all| all.one(FRONT).input = "/dev/null".into(),
            |all| all.one(FRONT).executable = None,
            |all| all.one(SHELL).row.parent = 1,
            |all| all.one(SHELL).row.parent = SHELL,
            |all| all.one(OWN).row.parent = 99,
        ];
        for (n, change) in changes.iter().enumerate() {
            assert_eq!(of(*change, false), None, "change {n}");
        }
    }

    #[test]
    fn a_terminal_that_changes_meanwhile_is_not_proved() {
        let leads = |answers: [Option<&'static str>; 2], behind: Option<&str>| {
            let answers = RefCell::new(answers.into_iter());
            let own = || answers.borrow_mut().next()?.map(String::from);
            leads_here(own, || behind.map(String::from))
        };
        let (here, other) = (Some(TTY), Some("ttys002"));
        assert!(leads([here, here], here));
        assert!(!leads([here, other], here));
        assert!(!leads([here, None], here));
        assert!(!leads([here, here], other));
        assert!(!leads([None, None], None));
    }

    #[test]
    fn a_target_that_names_nothing_is_not_asked_for() {
        for (adapter, target) in [
            (TMUX, "x"),
            (TMUX, "\t%1"),
            (TMUX, "x\t"),
            (ITERM, "a:"),
            ("", "x"),
        ] {
            assert_eq!(
                terminal_behind(adapter, target),
                None,
                "{adapter} {target:?}"
            );
        }
    }
}
