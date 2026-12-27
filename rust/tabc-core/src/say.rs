//! What a command says to the one who started it. The exit code tells the outcome, also when
//! nobody can read the words.

use std::fmt::Display;
use std::io::{self, Write};

/// Writes a line to standard output.
pub fn result(line: impl Display) {
    let _ = writeln!(io::stdout().lock(), "{line}");
}

/// Writes a line to standard error.
pub fn problem(line: impl Display) {
    let _ = writeln!(io::stderr().lock(), "{line}");
}
