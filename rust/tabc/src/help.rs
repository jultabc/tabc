//! The texts that say how a command is written, made from the table of commands.

use crate::commands::{Command, COMMANDS};
use crate::options::{Slot, Takes};

/// How one slot is written.
fn written(slot: &Slot) -> String {
    let name = slot.name;
    let value = match slot.takes {
        Takes::OneOf(words) => format!("{{{}}}", words.join(",")),
        _ => name.trim_start_matches('-').to_uppercase(),
    };
    match (name.starts_with('-'), slot.takes) {
        (true, Takes::Nothing) => name.to_string(),
        (true, Takes::TextOrNothing) => format!("{name} [{value}]"),
        (true, _) => format!("{name} {value}"),
        (false, _) => name.to_string(),
    }
}

/// One line with everything a command takes; what may be left out is in brackets. Without a command,
/// the names of all.
pub fn usage(command: Option<&Command>) -> String {
    let Some(command) = command else {
        let names: Vec<&str> = COMMANDS.iter().map(|c| c.name).collect();
        return format!("usage: tabc [-h] [-v] {{{}}} ...", names.join(","));
    };
    let mut line = format!("usage: tabc {} [-h]", command.name);
    for slot in command.slots {
        line += &match slot.required {
            true => format!(" {}", written(slot)),
            false => format!(" [{}]", written(slot)),
        };
    }
    line
}

/// Everything there is to say about a command, or about all of them.
pub fn help(command: Option<&Command>) -> String {
    let mut text = usage(command);
    let mut entry = |name: String, about: String| text += &format!("\n  {name}\n      {about}");
    match command {
        None => {
            entry(
                "-h, --help".into(),
                "show this text, or that of a command after its name".into(),
            );
            entry(
                "-v, --version".into(),
                "print the release and protocol versions".into(),
            );
            for command in COMMANDS {
                entry(command.name.into(), command.help.into());
            }
        }
        Some(command) => {
            entry(command.name.into(), command.help.into());
            for slot in command.slots {
                let usual = slot.usual.map(|value| format!(" (default {value})"));
                entry(
                    written(slot),
                    format!("{}{}", slot.help, usual.unwrap_or_default()),
                );
            }
        }
    }
    text
}
