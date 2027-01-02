//! The signals that ask a program to end, noted so that it can finish what it does.

use std::io::{self, ErrorKind, Read};
use std::os::fd::IntoRawFd;
use std::os::unix::net::UnixStream;
use std::ptr::null_mut;
use std::sync::atomic::{AtomicI32, Ordering::SeqCst};
use std::time::Duration;

const ENDING: [i32; 2] = [libc::SIGTERM, libc::SIGINT];

/// The shortest wait: a socket takes a limit of zero for no limit.
const SHORTEST: Duration = Duration::from_millis(1);

/// Where `note` writes the number of the signal.
static NOTED: AtomicI32 = AtomicI32::new(-1);

/// The signals that came.
pub struct Stop {
    came: UnixStream,
}

/// Notes the signals that ask to end from now on; before, they end the program.
pub fn hold() -> io::Result<Stop> {
    let (came, note_to) = UnixStream::pair()?;
    note_to.set_nonblocking(true)?;
    NOTED.store(note_to.into_raw_fd(), SeqCst);
    let handler: extern "C" fn(i32) = note;
    for signal in ENDING {
        // SAFETY: a zeroed `sigaction` is a valid one, with an empty mask. The handler only
        // calls `write`, and the pointer leads to a value that lives through the call.
        let done = unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = handler as *const () as usize;
            action.sa_flags = libc::SA_RESTART;
            libc::sigaction(signal, &action, null_mut())
        };
        if done != 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(Stop { came })
}

extern "C" fn note(signal: i32) {
    let number = signal as u8;
    // SAFETY: `write` may be called in a handler, and the byte lives through the call. That it
    // fails, with many noted already, changes nothing.
    unsafe { libc::write(NOTED.load(SeqCst), (&raw const number).cast(), 1) };
}

impl Stop {
    /// Waits so long, or less when a signal came or comes; returns its number.
    pub fn wait(&self, limit: Duration) -> io::Result<Option<i32>> {
        self.came.set_read_timeout(Some(limit.max(SHORTEST)))?;
        let mut number = [0];
        loop {
            return match (&self.came).read(&mut number) {
                Ok(_) => Ok(Some(number[0].into())),
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
                    Ok(None)
                }
                Err(e) => Err(e),
            };
        }
    }
}
