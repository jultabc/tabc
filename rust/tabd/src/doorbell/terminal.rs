//! Typing the doorbell line into the one terminal of a node.

use std::time::Duration;
use tabc_core::ledger::Bell;
use tabc_core::program::{run, Ended, SCRIPT_RUNNER};
use tabc_core::ring_ledger::Outcome;
use tabc_core::terminal_route::{
    iterm_session, script_text, tmux_pane, with_iterm_sessions, ITERM, PANE, TMUX,
};
use tabc_core::text::strip;

/// How long the program that types may take.
const LIMIT: Duration = Duration::from_secs(15);

/// What the script for iTerm prints when the line was typed and Enter failed.
const ENTER_FAILED: i64 = -2;

/// What tmux says when the pane or its server is not there.
const NO_PANE: [&str; 3] = ["can't find pane", "error connecting", "no server running"];

/// What came of it, and how many terminals fit; `None` when that is not known.
pub type Typed = (Outcome, Option<i64>);

const NOT_KNOWN: Typed = (Outcome::Unknown, None);

/// Types the line where the bell is, without the characters that would do something there.
pub fn ring(bell: &Bell, line: &str) -> Typed {
    let line: String = line.chars().filter(|c| !c.is_control()).collect();
    match bell.adapter.as_str() {
        ITERM => in_iterm(bell, &line),
        TMUX => in_tmux(bell, &line),
        _ => (Outcome::Unsupported, None),
    }
}

fn in_iterm(bell: &Bell, line: &str) -> Typed {
    let Some(session) = iterm_session(&bell.target) else {
        return (Outcome::Gone, Some(0));
    };
    let script = with_iterm_sessions(session, &typing(line, bell.enter));
    let Ok(ended) = run(SCRIPT_RUNNER, &["-e", &script], LIMIT) else {
        return NOT_KNOWN;
    };
    let printed = String::from_utf8(ended.out).unwrap_or_default();
    match strip(&printed).parse::<i64>() {
        _ if !ended.status.success() => NOT_KNOWN,
        Ok(1) => (Outcome::Success, Some(1)),
        Ok(ENTER_FAILED) => (Outcome::TextOnly, Some(1)),
        Ok(0) => (Outcome::Gone, Some(0)),
        Ok(several) => (Outcome::Failed, Some(several)),
        Err(_) => NOT_KNOWN,
    }
}

/// The part of the script that types into the session when only one fits, and returns how many do.
fn typing(line: &str, enter: bool) -> String {
    let line = script_text(line);
    let enter = match enter {
        true => format!(
            r#"
        delay 0.3
        try
            tell item 1 of matches to write text (ASCII character 13) newline NO
        on error
            return {ENTER_FAILED}
        end try"#
        ),
        false => String::new(),
    };
    format!(
        r#"    set n to (count of matches)
    if n = 1 then
        tell item 1 of matches to write text "{line}" newline NO{enter}
    end if
    return n"#
    )
}

fn in_tmux(bell: &Bell, line: &str) -> Typed {
    let whole = tmux_pane(&bell.target).filter(|(_, pane)| !pane.contains(PANE));
    let Some((socket, pane)) = whole else {
        return NOT_KNOWN;
    };
    let send = |keys: &[&str]| {
        let args = [&["-S", socket, "send-keys", "-t", pane], keys].concat();
        run(TMUX, &args, LIMIT)
    };
    // `-l`: no word of the line is the name of a key.
    let Ok(typed) = send(&["-l", line]) else {
        return NOT_KNOWN;
    };
    if !typed.status.success() {
        return not_typed(&typed);
    }
    let entered = !bell.enter || send(&["Enter"]).is_ok_and(|ended| ended.status.success());
    match entered {
        true => (Outcome::Success, Some(1)),
        false => (Outcome::TextOnly, Some(1)),
    }
}

fn not_typed(ended: &Ended) -> Typed {
    let said = String::from_utf8_lossy(&ended.err);
    match NO_PANE.iter().any(|words| said.contains(words)) {
        true => (Outcome::Gone, Some(0)),
        false => NOT_KNOWN,
    }
}
