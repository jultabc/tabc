//! tabc-probe: thin command line shell over tabc-core for comparison runs.
//!
//! Exit 0 = ok, 2 = refused or unreadable, 64 = bad usage, 75 = in use, try again.

mod dump;
mod names;
mod processes;
mod settings;

use std::collections::HashMap;
use std::ffi::OsString;
use std::path::Path;
use std::process::ExitCode;
use tabc_core::consts::{EXIT_REFUSED, EXIT_TRY_AGAIN};
use tabc_core::error::CoreError;
use tabc_core::{canonical, key, sign, verify};

const EXIT_USAGE: u8 = 64;
const FLAG_NO_BODY: &str = "--no-body";

type Opts = HashMap<String, OsString>;

fn parse_opts(args: &[OsString]) -> Option<Opts> {
    let mut out = Opts::new();
    let mut i = 0;
    while i < args.len() {
        let name = args[i].to_str()?.to_string();
        if name == FLAG_NO_BODY {
            out.insert(name, OsString::new());
            i += 1;
        } else if name.starts_with("--") && i + 1 < args.len() {
            out.insert(name, args[i + 1].clone());
            i += 2;
        } else {
            return None;
        }
    }
    Some(out)
}

/// The value of an option that is text.
fn need<'a>(o: &'a Opts, k: &str) -> Result<&'a str, ExitCode> {
    o.get(k)
        .and_then(|v| v.to_str())
        .ok_or(ExitCode::from(EXIT_USAGE))
}

/// The value of an option that is a path; it need not be UTF-8.
fn need_path<'a>(o: &'a Opts, k: &str) -> Result<&'a Path, ExitCode> {
    o.get(k).map(Path::new).ok_or(ExitCode::from(EXIT_USAGE))
}

fn read_body(o: &Opts) -> Result<Option<String>, ExitCode> {
    if o.contains_key(FLAG_NO_BODY) {
        return Ok(None);
    }
    let file = need_path(o, "--body-file")?;
    let raw = std::fs::read(file).map_err(|_| ExitCode::from(EXIT_REFUSED))?;
    String::from_utf8(raw)
        .map(Some)
        .map_err(|_| ExitCode::from(EXIT_REFUSED))
}

fn canonical_from(o: &Opts) -> Result<Vec<u8>, ExitCode> {
    let body = read_body(o)?;
    Ok(canonical::canonical_request(
        need(o, "--node")?,
        need(o, "--method")?,
        need(o, "--path")?,
        body.as_deref(),
        need(o, "--ts")?,
    ))
}

/// Prints why an operation was refused; returns the exit code for it.
fn refused(e: CoreError) -> ExitCode {
    eprintln!("{e}");
    ExitCode::from(match e {
        CoreError::LedgerBusy(_) => EXIT_TRY_AGAIN,
        _ => EXIT_REFUSED,
    })
}

/// Prints why something could not be read; returns the exit code for it.
fn unreadable(why: impl std::fmt::Display) -> ExitCode {
    eprintln!("{why}");
    ExitCode::from(EXIT_REFUSED)
}

fn secret_from(o: &Opts) -> Result<[u8; tabc_core::consts::SECRET_KEY_LEN], ExitCode> {
    key::read_secret(need_path(o, "--home")?, need(o, "--node")?).map_err(refused)
}

fn run(args: &[OsString]) -> Result<String, ExitCode> {
    let usage = ExitCode::from(EXIT_USAGE);
    let (cmd, rest) = args.split_first().ok_or(usage)?;
    let o = parse_opts(rest).ok_or(ExitCode::from(EXIT_USAGE))?;
    match cmd.to_str().unwrap_or_default() {
        "sign" => Ok(sign::sign_b58(&secret_from(&o)?, &canonical_from(&o)?)),
        "pubkey" => Ok(sign::public_key_b58(&secret_from(&o)?)),
        "verify" => {
            let ok = verify::verify_b58(
                need(&o, "--pubkey")?,
                need(&o, "--sig")?,
                &canonical_from(&o)?,
            );
            Ok(ok.to_string())
        }
        "ledger-dump" => dump::ledger(need_path(&o, "--db")?).map_err(refused),
        "name-keys" => names::keys(need_path(&o, "--names")?).map_err(unreadable),
        "name-refusals" => names::refusals(need_path(&o, "--names")?).map_err(unreadable),
        "settings" => settings::read(need_path(&o, "--config")?).map_err(refused),
        "processes" => processes::seen(need(&o, "--pids")?).ok_or(ExitCode::from(EXIT_USAGE)),
        "state-paths" => settings::state_paths().map_err(unreadable),
        _ => Err(ExitCode::from(EXIT_USAGE)),
    }
}

fn main() -> ExitCode {
    let args: Vec<OsString> = std::env::args_os().skip(1).collect();
    match run(&args) {
        Ok(text) => {
            println!("{text}");
            ExitCode::SUCCESS
        }
        Err(code) => code,
    }
}
