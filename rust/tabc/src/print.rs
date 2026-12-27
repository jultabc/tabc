//! What a command prints, kept until it ends or asks to write it.

use crate::ending::{Ending, FAILED};
use std::fmt::Display;
use std::io::{self, Write};
use std::mem;

/// Lines for standard output.
#[derive(Debug, Default)]
pub struct Printed(String);

impl Printed {
    pub fn line(&mut self, line: impl Display) {
        self.0 += &format!("{line}\n");
    }

    /// Writes what is kept, and keeps it no longer.
    pub fn write(&mut self) -> Result<(), Ending> {
        let text = mem::take(&mut self.0);
        let mut out = io::stdout().lock();
        let written = out.write_all(text.as_bytes()).and_then(|()| out.flush());
        written
            .map_err(|e| Ending::line(FAILED, format!("tabc: standard output took no more: {e}")))
    }
}
