//! tabc-probe: thin command line shell over tabc-core for comparison runs.
//!
//! Exit 0 = ok, 2 = refused or unreadable, 64 = bad usage, 75 = in use, try again.

mod dump;
mod settings;

use std::collections::HashMap;
use std::path::Path;
use std::process::ExitCode;
use tabc_core::error::CoreError;
use tabc_core::{canonical, key, sign, verify};

const EXIT_REFUSED: u8 = 2;
const EXIT_USAGE: u8 = 64;
const EXIT_TRY_AGAIN: u8 = 75;
const FLAG_NO_BODY: &str = "--no-body";

type Opts = HashMap<String, String>;

fn parse_opts(args: &[String]) -> Option<Opts> {
    let mut out = Opts::new();
    let mut i = 0;
    while i < args.len() {
        let name = args[i].clone();
        if name == FLAG_NO_BODY {
            out.insert(name, String::new());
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

fn need<'a>(o: &'a Opts, k: &str) -> Result<&'a str, ExitCode> {
    o.get(k).map(String::as_str).ok_or(ExitCode::from(EXIT_USAGE))
}

fn read_body(o: &Opts) -> Result<Option<String>, ExitCode> {
    if o.contains_key(FLAG_NO_BODY) {
        return Ok(None);
    }
    let file = need(o, "--body-file")?;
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

fn secret_from(o: &Opts) -> Result<[u8; tabc_core::consts::SECRET_KEY_LEN], ExitCode> {
    key::read_secret(Path::new(need(o, "--home")?), need(o, "--node")?).map_err(refused)
}

fn run(args: &[String]) -> Result<String, ExitCode> {
    let usage = ExitCode::from(EXIT_USAGE);
    let (cmd, rest) = args.split_first().ok_or(usage)?;
    let o = parse_opts(rest).ok_or(ExitCode::from(EXIT_USAGE))?;
    match cmd.as_str() {
        "sign" => Ok(sign::sign_b58(&secret_from(&o)?, &canonical_from(&o)?)),
        "pubkey" => Ok(sign::public_key_b58(&secret_from(&o)?)),
        "verify" => {
            let ok = verify::verify_b58(need(&o, "--pubkey")?, need(&o, "--sig")?, &canonical_from(&o)?);
            Ok(ok.to_string())
        }
        "ledger-dump" => dump::ledger(Path::new(need(&o, "--db")?)).map_err(refused),
        "settings" => settings::read(Path::new(need(&o, "--config")?)).map_err(refused),
        "state-paths" => settings::state_paths().map_err(|e| {
            eprintln!("{e}");
            ExitCode::from(EXIT_REFUSED)
        }),
        _ => Err(ExitCode::from(EXIT_USAGE)),
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(&args) {
        Ok(text) => {
            println!("{text}");
            ExitCode::SUCCESS
        }
        Err(code) => code,
    }
}
