//! `file get`: copying an attachment that is on this machine.

use crate::bus::{acting_node, state_paths, Bus};
use crate::ending::{Ending, FAILED, REFUSED};
use crate::fetch::{fetch, NoCopy};
use crate::fields::{list, need_text, some};
use crate::letter::view::line;
use crate::letter::{judge, Judged};
use crate::options::Given;
use crate::print::Printed;
use crate::python;
use crate::reading::reopen;
use crate::tac_lookup::id_of;
use serde_json::Value;
use std::env;
use std::path::{Path, PathBuf};
use tabc_core::config::Config;
use tabc_core::environment::{doorbell_ledger, StatePaths};
use tabc_core::number::whole_number;
use tabc_core::paths::{absolute, without_links};

pub const GET: &str = "get";

/// How many of the newest messages of a tac are searched for the id.
pub const SEARCHED_IN_TAC: usize = 200;

/// Prints a line whose parts come from a letter, tabd or the settings; returns the ending.
fn end(code: u8, text: &str, out: &mut Printed) -> Ending {
    out.line(line(text));
    Ending::said(code)
}

pub fn get(given: &Given, out: &mut Printed) -> Result<(), Ending> {
    let node = acting_node(given.get("--node"), out)?;
    let paths = state_paths()?;
    let config = Config::read(&paths.config)
        .map_err(|e| end(REFUSED, &format!("config error: {e}"), out))?;
    let allowed = config.attach_dirs();
    if allowed.is_empty() {
        let text = format!(
            "no allowed folder is set. Add a list of absolute folders to {}, for example: \
             {{\"attach_dirs\": [\"/path/to/folder\"]}}",
            paths.config.display()
        );
        return Err(end(REFUSED, &text, out));
    }
    let number = whole_number(given.text("number")).unwrap_or(i64::MAX);
    let Some(index) = usize::try_from(number).ok().and_then(|n| n.checked_sub(1)) else {
        return Err(end(REFUSED, "the attachment number starts at 1", out));
    };
    let body = body(&Bus::of(Some(&node), out)?, given, out)?;
    let mut refuse = |why: String| end(FAILED, &format!("not fetched ({why})"), out);
    let letter = match judge(&body) {
        Judged::V1(letter) => letter,
        other => {
            let why = match &other {
                Judged::Broken(why) => format!(": {why}"),
                _ => String::new(),
            };
            return Err(refuse(format!("the letter is {}{why}", other.kind())));
        }
    };
    let attachments = letter["attachments"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    let Some(attachment) = attachments.get(index) else {
        let count = attachments.len();
        return Err(refuse(format!("the letter has {count} attachments")));
    };
    let no_folder = |e| Ending::because(FAILED, format!("no current folder: {e}"));
    let folder = absolute(given.text("--out").as_ref(), env::current_dir).map_err(no_folder)?;
    let forbidden = state_folders(&paths).map_err(no_folder)?;
    match fetch(attachment, allowed, &folder.to_string_lossy(), &forbidden) {
        Ok(copy) => {
            out.line(line(&format!("fetched {}", copy.path)));
            if let Some(left) = copy.left {
                out.line(line(&format!("warning: {left}")));
            }
            out.line("local copy (sender device not verified)");
            Ok(())
        }
        Err(NoCopy::Setup(why)) => Err(end(REFUSED, &format!("config error: {why}"), out)),
        Err(NoCopy::Refused(why)) => Err(refuse(why)),
    }
}

/// The folders with the state and the ledgers of tabc, without links in their paths.
fn state_folders(paths: &StatePaths) -> std::io::Result<Vec<PathBuf>> {
    let mut folders = vec![without_links(&paths.dir)];
    for ledger in [paths.ledger.clone(), doorbell_ledger(&paths.dir)] {
        let ledger = absolute(ledger.as_os_str(), env::current_dir)?;
        folders.push(without_links(ledger.parent().unwrap_or(Path::new("/"))));
    }
    folders.sort();
    folders.dedup();
    Ok(folders)
}

/// The body of the letter: opened as `open` does, or found in a tac without marking anything.
fn body(bus: &Bus, given: &Given, out: &mut Printed) -> Result<String, Ending> {
    let text = |message: &Value| match some(message, "body") {
        Some(_) => need_text(message, "body").map(String::from),
        None => Ok(String::new()),
    };
    let mut refuse = |why: String| end(FAILED, &format!("not fetched ({why})"), out);
    let id = given.text("id");
    let Some(tac) = given.get("--tac").filter(|tac| !tac.is_empty()) else {
        let opened = reopen(bus, &bus.node, id)?;
        if !opened.is_ok() {
            return Err(refuse(python::text(opened.why())));
        }
        return text(&opened.body);
    };
    let tac = id_of(bus, tac)?;
    let answer = bus.get(&format!("/tac_messages?tac={tac}&limit={SEARCHED_IN_TAC}"))?;
    if !answer.is_ok() {
        let status = format!("the server answered {}", answer.status);
        return Err(refuse(
            some(&answer.body, "error").map_or(status, python::text),
        ));
    }
    if answer.body.get("exists") == Some(&Value::Bool(false)) {
        return Err(refuse("no such tac".to_string()));
    }
    let wanted = id.to_lowercase();
    let mut found = Vec::new();
    for message in list(&answer.body, "messages")? {
        if need_text(message, "id")?.starts_with(&wanted) {
            found.push(message);
        }
    }
    match found[..] {
        [message] => text(message),
        [] => Err(refuse("no such letter in that tac".to_string())),
        _ => Err(refuse("id matches several letters in that tac".to_string())),
    }
}
