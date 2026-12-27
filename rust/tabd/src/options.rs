//! The command line of tabd.

use crate::admin;
use serde_json::{json, Map, Value};
use std::slice::Iter;
use tabc_core::consts::{DEFAULT_BUS_HOST, PROTOCOL_VERSION};

pub const USAGE: &str = "usage: tabd [-h] [-v] [--port PORT] [--bind BIND]
       tabd doorbell
       tabd admin doorbell
       tabd admin disable --node NODE [--by BY] --yes
       tabd admin enable --node NODE [--by BY]
       tabd admin purge --node NODE [--by BY] --yes
       tabd admin rotate-key --node NODE --pubkey PUBKEY --by BY
       tabd admin add-member --tac TAC --node NODE [--by BY]";

/// The word before an admin action, and the option that confirms one that is hard to undo.
const ADMIN: &str = "admin";
const YES: &str = "--yes";

/// The word that rings bells, and after `admin` the one that asks whether it does.
const DOORBELL: &str = "doorbell";

/// `port` is `None` when the settings decide it.
#[derive(Debug, PartialEq)]
pub struct Options {
    pub port: Option<u16>,
    pub bind: String,
}

#[derive(Debug, PartialEq)]
pub enum Asked {
    Serve(Options),
    /// Print this text and end.
    Print(String),
    /// Ask the running server this.
    Admin(Value),
    /// Ring the bells of nodes with unread mail.
    Doorbell,
    /// Show whether another process does that.
    DoorbellState,
}

/// Takes the arguments after the program name. A value follows its option or stands after "=";
/// of a repeated option the last one counts. The error is a sentence for the user.
pub fn parse(args: &[String]) -> Result<Asked, String> {
    let words: Vec<&str> = args.iter().map(String::as_str).collect();
    match words.as_slice() {
        [DOORBELL] => return Ok(Asked::Doorbell),
        [DOORBELL, "-h" | "--help"] => return Ok(Asked::Print(USAGE.to_string())),
        [DOORBELL, more, ..] => return Err(unrecognized(more)),
        [ADMIN, DOORBELL] => return Ok(Asked::DoorbellState),
        [ADMIN, ..] => return parse_admin(&args[1..]),
        _ => {}
    }
    let mut options = Options {
        port: None,
        bind: DEFAULT_BUS_HOST.to_string(),
    };
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let (name, joined) = split(arg);
        let mut value = || value(name, joined, &mut rest);
        match name {
            "-h" | "--help" => return Ok(Asked::Print(USAGE.to_string())),
            "-v" | "--version" => {
                let version = env!("CARGO_PKG_VERSION");
                return Ok(Asked::Print(format!(
                    "tabd {version}\nprotocol {PROTOCOL_VERSION}"
                )));
            }
            "--bind" => options.bind = value()?,
            "--port" => {
                let text = value()?;
                let port = text.parse();
                options.port =
                    Some(port.map_err(|_| format!("argument --port: not a port: {text:?}"))?);
            }
            _ => return Err(unrecognized(arg)),
        }
    }
    Ok(Asked::Serve(options))
}

/// Takes the arguments after `admin`: an action, and an option for each field it takes.
fn parse_admin(args: &[String]) -> Result<Asked, String> {
    let help = |arg: &String| matches!(arg.as_str(), "-h" | "--help");
    if args.iter().any(help) {
        return Ok(Asked::Print(USAGE.to_string()));
    }
    let (name, rest) = args.split_first().ok_or("an admin action is required")?;
    let action = admin::action(name).ok_or(format!("unknown admin action: {name}"))?;
    let mut line = Map::from_iter([(admin::ACTION.to_string(), json!(name))]);
    let (mut rest, mut confirmed) = (rest.iter(), !action.asks_first);
    while let Some(arg) = rest.next() {
        if arg == YES && action.asks_first {
            confirmed = true;
            continue;
        }
        let (name, joined) = split(arg);
        let field = name.strip_prefix("--").ok_or(unrecognized(arg))?;
        if field != admin::BY && !action.needs.contains(&field) {
            return Err(unrecognized(arg));
        }
        line.insert(field.to_string(), json!(value(name, joined, &mut rest)?));
    }
    if let Some(field) = action.needs.iter().find(|f| !line.contains_key(**f)) {
        return Err(format!("the following arguments are required: --{field}"));
    }
    match confirmed {
        true => Ok(Asked::Admin(line.into())),
        false => Err(format!("{name} is hard to undo; pass {YES} to confirm")),
    }
}

/// An argument as the name of an option and the value joined to it by "=".
fn split(arg: &str) -> (&str, Option<&str>) {
    match arg.split_once('=') {
        Some((name, value)) => (name, Some(value)),
        None => (arg, None),
    }
}

/// The value of an option: the one joined to it, or the next argument.
fn value(name: &str, joined: Option<&str>, rest: &mut Iter<String>) -> Result<String, String> {
    joined
        .map(String::from)
        .or_else(|| rest.next().cloned())
        .ok_or(format!("argument {name}: expected one argument"))
}

fn unrecognized(arg: &str) -> String {
    format!("unrecognized arguments: {arg}")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parsed(args: &[&str]) -> Result<Asked, String> {
        parse(&args.iter().map(|a| a.to_string()).collect::<Vec<_>>())
    }

    #[test]
    fn an_admin_action_takes_its_own_fields_only() {
        let line = |line| Ok(Asked::Admin(line));
        assert_eq!(
            parsed(&["admin", "disable", "--node", "a", "--by=b", "--yes"]),
            line(json!({"action": "disable", "node": "a", "by": "b"}))
        );
        assert_eq!(
            parsed(&["admin", "add-member", "--tac=t", "--node", "--yes"]),
            line(json!({"action": "add-member", "tac": "t", "node": "--yes"}))
        );
        for wrong in [
            &["admin"][..],
            &["admin", "remove", "--node", "a"],
            &["admin", "enable"],
            &["admin", "enable", "--node"],
            &["admin", "enable", "--node", "a", "--yes"],
            &["admin", "enable", "--node", "a", "--tac", "t"],
            &["admin", "enable", "a"],
            &["admin", "disable", "--node", "a"],
            &["admin", "purge", "--node", "a"],
            &["admin", "rotate-key", "--node", "a", "--pubkey", "k"],
        ] {
            assert!(parsed(wrong).is_err(), "{wrong:?}");
        }
    }

    #[test]
    fn the_doorbell_takes_nothing_more() {
        assert_eq!(parsed(&["doorbell"]), Ok(Asked::Doorbell));
        assert_eq!(parsed(&["admin", "doorbell"]), Ok(Asked::DoorbellState));
        for wrong in [
            &["doorbell", "--port", "9"][..],
            &["admin", "doorbell", "x"],
            &["--port", "9", "doorbell"],
        ] {
            assert!(parsed(wrong).is_err(), "{wrong:?}");
        }
    }

    #[test]
    fn options_are_read() {
        let serve = |port, bind: &str| {
            Ok(Asked::Serve(Options {
                port,
                bind: bind.to_string(),
            }))
        };
        assert_eq!(parsed(&[]), serve(None, DEFAULT_BUS_HOST));
        assert_eq!(
            parsed(&["--port", "9", "--bind=0.0.0.0"]),
            serve(Some(9), "0.0.0.0")
        );
        assert_eq!(
            parsed(&["--port=0", "--port", "7"]),
            serve(Some(7), DEFAULT_BUS_HOST)
        );
        for wrong in [
            &["--port"][..],
            &["--port", "x"],
            &["--port=65536"],
            &["here"],
        ] {
            assert!(parsed(wrong).is_err(), "{wrong:?}");
        }
    }
}
