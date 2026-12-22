//! The log: lines on standard output.

use std::fmt::Display;
use std::io::{self, Write};

/// Writes one line. A log nobody can write to does not stop the server.
pub fn line(text: impl Display) {
    let _ = writeln!(io::stdout().lock(), "[tabd] {text}");
}
