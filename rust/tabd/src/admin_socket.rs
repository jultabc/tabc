//! The socket in the state directory that `tabd admin` talks to a running server by: one line of
//! JSON each way, only between processes of one user.

use crate::admin;
use crate::answer::Answer;
use crate::changes;
use crate::limits::{ADMIN_ANSWER, ADMIN_READ, MAX_ADMIN_LINE_BYTES, READ_BYTES};
use crate::log;
use crate::reading::{read_within, time_left, waited};
use crate::routes::Server;
use crate::serve;
use crate::user;
use serde_json::Value;
use std::fs::{self, Permissions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::thread;
use std::time::Instant;

const NAME: &str = "admin.sock";
const MODE: u32 = 0o600;
const END: u8 = b'\n';

/// Where the socket of a state directory is.
fn path(state_dir: &Path) -> PathBuf {
    state_dir.join(NAME)
}

/// Opens the socket in the place of one that no server listens on any more. Anything else that is
/// there is left alone, and an error.
pub fn open(state_dir: &Path) -> io::Result<UnixListener> {
    let path = path(state_dir);
    match fs::symlink_metadata(&path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(e),
        Ok(there) if !there.file_type().is_socket() => {
            return Err(io::Error::other("a file that is no socket has its name"))
        }
        Ok(_) => match UnixStream::connect(&path) {
            Ok(_) => return Err(io::Error::other("another tabd listens on it")),
            Err(e) if e.kind() == io::ErrorKind::ConnectionRefused => fs::remove_file(&path)?,
            Err(e) => return Err(e),
        },
    }
    let listener = UnixListener::bind(&path)?;
    fs::set_permissions(&path, Permissions::from_mode(MODE))?;
    Ok(listener)
}

/// Answers on the socket, in threads of its own, until the process ends.
pub fn start(listener: UnixListener, server: Arc<Server>) -> io::Result<()> {
    thread::Builder::new()
        .name("admin".to_string())
        .spawn(move || loop {
            let server = Arc::clone(&server);
            serve::each(listener.accept(), move |(stream, _)| {
                connection(stream, &server)
            });
        })?;
    Ok(())
}

fn connection(mut stream: UnixStream, server: &Server) {
    let line = match checked_line(&mut stream, user::at_other_end) {
        Ok(line) => line,
        Err(why) => return log::line(format_args!("admin request dropped: {why}")),
    };
    let answer = match line {
        Some(line) => catch_unwind(AssertUnwindSafe(|| admin::answer(server, &line)))
            .unwrap_or_else(|_| Answer::internal()),
        None => changes::not_done(&format!(
            "the line is longer than {MAX_ADMIN_LINE_BYTES} bytes"
        )),
    };
    log::line(format_args!("admin request answered: {}", answer.status));
    let sent = stream
        .set_write_timeout(Some(ADMIN_READ))
        .and_then(|()| stream.write_all(format!("{}\n", answer.body).as_bytes()));
    if let Err(e) = sent {
        log::line(format_args!("admin answer not delivered: {e}"));
    }
    if answer.ends {
        serve::end_moved();
    }
}

/// Reads the line of a process of this user, `None` when it is too long. `user_of` says whose the
/// other end is; the error is why nothing is answered.
fn checked_line(
    stream: &mut UnixStream,
    user_of: fn(&UnixStream) -> io::Result<u32>,
) -> Result<Option<Vec<u8>>, String> {
    match user_of(stream) {
        Ok(user) if user == user::own() => {}
        Ok(user) => return Err(format!("it came from the user {user}")),
        Err(e) => return Err(format!("its user is not known: {e}")),
    }
    let deadline = Instant::now() + ADMIN_READ;
    let (mut line, mut chunk) = (Vec::new(), vec![0; READ_BYTES]);
    while let Some(wait) = time_left(deadline, ADMIN_READ) {
        let came = match read_within(stream, wait, &mut chunk) {
            Ok(0) => return Err("it ended before its line did".to_string()),
            Ok(came) => &chunk[..came],
            Err(e) if e.kind() == io::ErrorKind::Interrupted || waited(&e) => continue,
            Err(e) => return Err(e.to_string()),
        };
        let end = came.iter().position(|b| *b == END);
        line.extend_from_slice(&came[..end.unwrap_or(came.len())]);
        if line.len() > MAX_ADMIN_LINE_BYTES {
            return Ok(None);
        }
        if end.is_some() {
            return Ok(Some(line));
        }
    }
    Err("its line did not end in time".to_string())
}

/// Why there is no answer. The server acts on a line only once all of it came.
#[derive(Debug)]
pub enum NoAnswer {
    /// Not all of the line was sent: nothing was done.
    NotSent(io::Error),
    /// All of it was sent: what became of it is not known.
    Unknown(io::Error),
}

/// Sends one line to the server of a state directory; returns the JSON it answers with.
pub fn ask(state_dir: &Path, line: &Value) -> Result<Value, NoAnswer> {
    let mut stream = send(state_dir, line).map_err(NoAnswer::NotSent)?;
    let mut answer = String::new();
    stream
        .read_to_string(&mut answer)
        .and_then(|_| Ok(serde_json::from_str(&answer)?))
        .map_err(NoAnswer::Unknown)
}

fn send(state_dir: &Path, line: &Value) -> io::Result<UnixStream> {
    let mut stream = UnixStream::connect(path(state_dir))?;
    stream.set_read_timeout(Some(ADMIN_ANSWER))?;
    stream.write_all(format!("{line}\n").as_bytes())?;
    Ok(stream)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// What is read of a connection whose other end is said to be of this user.
    fn read(
        sent: &[u8],
        user_of: fn(&UnixStream) -> io::Result<u32>,
    ) -> Result<Option<Vec<u8>>, String> {
        let (mut here, mut there) = UnixStream::pair().unwrap();
        let sent = sent.to_vec();
        thread::spawn(move || {
            let _ = there.write_all(&sent);
        });
        checked_line(&mut here, user_of)
    }

    #[test]
    fn only_a_process_of_this_user_is_read() {
        let line = b"{}\n";
        assert_eq!(read(line, user::at_other_end), Ok(Some(b"{}".to_vec())));
        let other = read(line, |_| Ok(user::own() + 1));
        assert!(other.unwrap_err().starts_with("it came from the user"));
        let unknown = read(line, |_| Err(io::Error::other("x")));
        assert_eq!(unknown.unwrap_err(), "its user is not known: x");
    }

    #[test]
    fn a_line_is_read_to_its_end_and_no_longer_than_allowed() {
        let longest = [vec![b'a'; MAX_ADMIN_LINE_BYTES], vec![END]].concat();
        let read = |sent: &[u8]| read(sent, user::at_other_end);
        assert_eq!(read(&longest).unwrap().unwrap().len(), MAX_ADMIN_LINE_BYTES);
        assert_eq!(read(&[b"a", longest.as_slice()].concat()), Ok(None));
        assert_eq!(read(b"a\nb\n"), Ok(Some(b"a".to_vec())));
        assert_eq!(read(b"a").unwrap_err(), "it ended before its line did");
    }
}
