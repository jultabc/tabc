//! The log: lines on standard output.

use std::fmt::Display;
use std::io::{self, Write};
use tabc_core::refusal::Refusal;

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
