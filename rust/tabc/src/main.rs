//! tabc: the commands a node gives to tabd.
//!
//! Exit codes: 0 done, 1 the request failed or was refused, 2 it was not made because something
//! given is missing or wrong, or would be refused again.

mod attach;
mod bus;
mod commands;
mod ending;
mod fetch;
mod fields;
mod file;
mod folder;
mod help;
mod http;
mod letter;
mod listing;
mod options;
mod outlet;
mod presence;
mod print;
mod python;
mod reading;
mod refusal;
mod register;
mod sending;
mod status;
mod system;
mod tac;
mod tac_lookup;
mod thread;
mod wait;

use commands::{Command, COMMANDS};
use ending::{Ending, Said, FAILED, REFUSED};
use options::Asked;
use print::Printed;
use std::env;
use std::process::ExitCode;
use tabc_core::consts::PROTOCOL_VERSION;
use tabc_core::say;

fn main() -> ExitCode {
    let mut out = Printed::default();
    let ended = arguments().and_then(|args| run(&args, &mut out));
    if matches!(&ended, Err(ending) if ending.said != Said::Nothing) {
        out = Printed::default();
    }
    let ending = match (ended, out.write()) {
        (Ok(()), Ok(())) => return ExitCode::SUCCESS,
        (Err(ending), _) | (Ok(()), Err(ending)) => ending,
    };
    match ending.said {
        Said::Nothing => {}
        Said::OfCommand(line) | Said::AsIs(line) => say::problem(line),
    }
    ExitCode::from(ending.code)
}

/// The arguments after the program name.
fn arguments() -> Result<Vec<String>, Ending> {
    let text = |arg: std::ffi::OsString| {
        arg.into_string()
            .map_err(|arg| Ending::line(FAILED, format!("tabc: an argument is not UTF-8: {arg:?}")))
    };
    env::args_os().skip(1).map(text).collect()
}

/// Does what the arguments ask for.
fn run(args: &[String], out: &mut Printed) -> Result<(), Ending> {
    let wrong = |command: Option<&Command>, why: &str| {
        Ending::line(
            REFUSED,
            format!("{}\ntabc: error: {why}", help::usage(command)),
        )
    };
    let Some((first, rest)) = args.split_first() else {
        return Err(wrong(None, "a command is required"));
    };
    let is = |short: &str, long: &str, least: usize| {
        first == short || (first.len() >= least && long.starts_with(first.as_str()))
    };
    if is("-h", "--help", 3) {
        out.line(help::help(None));
        return Ok(());
    }
    if is("-v", "--version", 3) {
        out.line(format!("tabc (tabus) {}", env!("CARGO_PKG_VERSION")));
        out.line(format!("protocol {PROTOCOL_VERSION}"));
        return Ok(());
    }
    let Some(command) = COMMANDS.iter().find(|c| c.name == first) else {
        return Err(wrong(None, &format!("no such command: {first}")));
    };
    let named = |ending: Ending| match ending.said {
        Said::OfCommand(why) => Ending::line(ending.code, format!("tabc {}: {why}", command.name)),
        _ => ending,
    };
    match options::read(command.slots, rest) {
        Err(why) => Err(wrong(Some(command), &why)),
        Ok(Asked::Help) => {
            out.line(help::help(Some(command)));
            Ok(())
        }
        Ok(Asked::Run(given)) => (command.run)(&given, out).map_err(named),
    }
}
