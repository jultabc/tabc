//! What a command says to the one who started it. The exit code tells the outcome, also when
//! nobody reads the words: a reader that takes nothing is not waited for longer than `Outlet` does.

use crate::outlet::Outlet;
use std::fmt::Display;
use std::io;
use std::os::fd::AsFd;

/// Writes a line to standard output.
pub fn result(line: impl Display) {
    say(io::stdout(), line);
}

/// Writes a line to standard error.
pub fn problem(line: impl Display) {
    say(io::stderr(), line);
}

fn say(stream: impl AsFd, line: impl Display) {
    if let Ok(outlet) = Outlet::new(stream) {
        let _ = outlet.write(&format!("{line}\n"));
    }
}
