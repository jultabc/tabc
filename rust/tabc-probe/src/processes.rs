//! What is seen of processes, and whether each would count as one in a terminal or in Codex.

use serde_json::{json, Value};
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use tabc_core::process::{Here, Processes};
use tabc_core::{codex_thread, terminal_route};

/// A number no session has: what a command started by the process is told apart by.
const NO_SESSION: i32 = 0;

fn bytes(text: &OsStr) -> Value {
    json!(text.as_bytes())
}

/// Takes process numbers with commas between them; returns a JSON list with one object for each,
/// or `None` when one is no number.
pub fn seen(pids: &str) -> Option<String> {
    let pids: Result<Vec<i32>, _> = pids.split(',').map(str::parse).collect();
    let in_codex = |pid, session| codex_thread::is_in_codex(&Here, pid, session);
    let one = |pid: &i32| {
        let session = Here.session(*pid);
        let row = Here.row(*pid).map(|row| {
            json!([
                row.user,
                row.parent,
                row.group,
                row.foreground,
                row.terminal
            ])
        });
        let arguments = Here.arguments(*pid);
        let arguments = arguments.map(|args| args.iter().map(|arg| bytes(arg)).collect::<Vec<_>>());
        json!({
            "pid": pid,
            "row": row,
            "arguments": arguments,
            "executable": Here.executable(*pid).map(|path| bytes(path.as_os_str())),
            "session": session,
            "terminal": terminal_route::terminal_of(&Here, *pid, false),
            "in_codex": session.is_some_and(|session| in_codex(*pid, session)),
            "a_command_in_codex": in_codex(*pid, NO_SESSION),
        })
    };
    Some(Value::from_iter(pids.ok()?.iter().map(one)).to_string())
}
