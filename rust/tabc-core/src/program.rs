//! Running another program for a limited time.

use std::io::{self, Read};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};

/// The program of macOS that runs a script in the language of its apps.
pub const SCRIPT_RUNNER: &str = "osascript";

/// How often it is looked at whether the program has ended.
const POLL: Duration = Duration::from_millis(10);

/// What a program that ended has left.
pub struct Ended {
    pub status: ExitStatus,
    pub out: Vec<u8>,
    pub err: Vec<u8>,
}

/// Why there is no `Ended`. A program that was started does not run on.
#[derive(Debug)]
pub enum Failure {
    NotStarted(io::Error),
    TooSlow,
    NotAwaited(io::Error),
    /// What it printed could not be read.
    Unread(io::Error),
}

/// Runs a program with nothing on its standard input; ends it when it takes longer than `limit`.
pub fn run(program: &str, args: &[&str], limit: Duration) -> Result<Ended, Failure> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(Failure::NotStarted)?;
    let (out, err) = (collect(child.stdout.take()), collect(child.stderr.take()));
    let deadline = Instant::now() + limit;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => thread::sleep(POLL),
            Ok(None) => {
                end(&mut child);
                return Err(Failure::TooSlow);
            }
            Err(e) => {
                end(&mut child);
                return Err(Failure::NotAwaited(e));
            }
        }
    };
    let left = || deadline.saturating_duration_since(Instant::now());
    let (Ok(out), Ok(err)) = (out.recv_timeout(left()), err.recv_timeout(left())) else {
        return Err(Failure::TooSlow);
    };
    Ok(Ended {
        status,
        out: out.map_err(Failure::Unread)?,
        err: err.map_err(Failure::Unread)?,
    })
}

/// Takes a pipe; returns what will be read from it to its end, or why it could not be, in
/// another thread. When nobody waits for it any more it is dropped.
fn collect(pipe: Option<impl Read + Send + 'static>) -> Receiver<io::Result<Vec<u8>>> {
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let read = match pipe {
            Some(mut pipe) => pipe.read_to_end(&mut bytes).map(|_| bytes),
            None => Err(io::Error::other("no pipe")),
        };
        let _ = send.send(read);
    });
    receive
}

/// Ends a process and collects it.
fn end(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMIT: Duration = Duration::from_secs(20);

    #[test]
    fn a_program_leaves_its_code_and_its_words() {
        let ended = run("/bin/sh", &["-c", "echo a; echo b >&2; exit 3"], LIMIT).unwrap();
        assert_eq!(ended.status.code(), Some(3));
        assert_eq!((ended.out, ended.err), (b"a\n".to_vec(), b"b\n".to_vec()));
    }

    #[test]
    fn a_slow_program_is_ended_and_a_missing_one_is_named() {
        let began = Instant::now();
        let slow = run("/bin/sleep", &["20"], Duration::from_millis(50));
        assert!(matches!(slow, Err(Failure::TooSlow)));
        assert!(began.elapsed() < LIMIT / 2);
        let missing = run("/no/such/program", &[], LIMIT);
        assert!(matches!(missing, Err(Failure::NotStarted(_))));
    }
}
