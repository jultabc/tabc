//! The command line of tabd.

use tabc_core::consts::{DEFAULT_BUS_HOST, PROTOCOL_VERSION};

pub const USAGE: &str = "usage: tabd [-h] [-v] [--port PORT] [--bind BIND]";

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
}

/// Takes the arguments after the program name. A value follows its option or stands after "=";
/// of a repeated option the last one counts. The error is a sentence for the user.
pub fn parse(args: &[String]) -> Result<Asked, String> {
    let mut options = Options {
        port: None,
        bind: DEFAULT_BUS_HOST.to_string(),
    };
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let (name, joined) = match arg.split_once('=') {
            Some((name, value)) => (name, Some(value.to_string())),
            None => (arg.as_str(), None),
        };
        let mut value = || {
            joined
                .clone()
                .or_else(|| rest.next().cloned())
                .ok_or(format!("argument {name}: expected one argument"))
        };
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
            _ => return Err(format!("unrecognized arguments: {arg}")),
        }
    }
    Ok(Asked::Serve(options))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parsed(args: &[&str]) -> Result<Asked, String> {
        parse(&args.iter().map(|a| a.to_string()).collect::<Vec<_>>())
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
