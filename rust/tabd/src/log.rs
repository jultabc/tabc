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

/// Notes a change of a tac in one line: its path, the node that signed it, and what the request
/// `said`, each with its name. Nothing proves the maker a request names.
pub fn tac_change(path: &str, signer: &str, said: &[(&str, Option<&str>)]) {
    let mut noted = format!("{path} signer={signer}");
    for (name, text) in said {
        if let Some(text) = text {
            noted.push_str(&format!(" {name}={}", one_line(text, SAID_MOST)));
        }
    }
    line(format_args!("{noted}"));
}
