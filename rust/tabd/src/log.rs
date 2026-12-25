//! The log: lines on standard output.

use std::fmt::Display;
use std::io::{self, Write};
use tabc_core::refusal::Refusal;
use tabc_core::text::one_line;

/// How many characters of what a client says of itself a line holds.
const SAID_MOST: usize = 200;

/// Writes one line. A log nobody can write to does not stop the server.
pub fn line(text: impl Display) {
    let _ = writeln!(io::stdout().lock(), "[tabd] {text}");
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
