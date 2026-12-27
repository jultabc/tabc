//! Standard output or standard error that waits only so long for the reader, and tells whether it
//! took what was written.
//!
//! A pipe or a socket holds what was written until the reader takes it. Of a file or a terminal,
//! written is taken.

use crate::system::checked;
use std::fs::File;
use std::io::{self, Write};
use std::os::fd::{AsFd, AsRawFd, RawFd};
use std::os::unix::fs::FileTypeExt;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::thread;
use std::time::{Duration, Instant};

/// How long the reader may take nothing at all before it counts as gone.
const TAKEN_WAIT: Duration = Duration::from_secs(5);

/// How long to wait before looking again.
const PAUSE: Duration = Duration::from_millis(1);

/// The size of one write: the most that goes into a pipe whole or waits.
const PIECE: usize = 512;

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Pipe,
    Socket,
    /// Holds nothing back.
    Other,
}

/// A stream to write to. A thread of its own writes. When a write blocks, this one can stop
/// waiting; the program then ends with the write undone.
pub struct Outlet {
    file: File,
    kind: Kind,
    pieces: Sender<Vec<u8>>,
    done: Receiver<io::Result<()>>,
}

impl Outlet {
    pub fn new(stream: impl AsFd) -> io::Result<Outlet> {
        let file = File::from(stream.as_fd().try_clone_to_owned()?);
        let info = file.metadata()?.file_type();
        let kind = match (info.is_fifo(), info.is_socket()) {
            (true, _) => Kind::Pipe,
            (_, true) => Kind::Socket,
            _ => Kind::Other,
        };
        let mut writer = file.try_clone()?;
        let (pieces, waiting) = mpsc::channel::<Vec<u8>>();
        let (tell, done) = mpsc::channel();
        thread::spawn(move || {
            for piece in waiting {
                if tell.send(writer.write_all(&piece)).is_err() {
                    break;
                }
            }
        });
        Ok(Outlet {
            file,
            kind,
            pieces,
            done,
        })
    }

    /// Writes the text and waits until the reader has taken all that was written. The error is a
    /// sentence: the reader closed, took nothing for `TAKEN_WAIT`, or cannot be asked.
    pub fn give(&self, text: &str) -> Result<(), String> {
        let mut watch = self.written(text)?;
        while watch.look()? > 0 {
            thread::sleep(PAUSE);
        }
        Ok(())
    }

    /// Writes the text, and does not wait until it is taken. The error is as that of `give`.
    pub fn write(&self, text: &str) -> Result<(), String> {
        self.written(text).map(|_| ())
    }

    fn written(&self, text: &str) -> Result<Watch<'_>, String> {
        let mut watch = Watch::new(self);
        for piece in text.as_bytes().chunks(PIECE) {
            let gone = || "nothing can be written".to_string();
            self.pieces.send(piece.to_vec()).map_err(|_| gone())?;
            loop {
                match self.done.recv_timeout(PAUSE) {
                    Ok(Ok(())) => break,
                    Ok(Err(e)) => return Err(crate::system::why(&e)),
                    Err(RecvTimeoutError::Timeout) => watch.look()?,
                    Err(RecvTimeoutError::Disconnected) => return Err(gone()),
                };
            }
            watch.since = Instant::now();
        }
        Ok(watch)
    }
}

/// Looks at how much the reader left, and when that last changed.
struct Watch<'a> {
    outlet: &'a Outlet,
    left: usize,
    since: Instant,
}

impl<'a> Watch<'a> {
    fn new(outlet: &'a Outlet) -> Watch<'a> {
        Watch {
            outlet,
            left: 0,
            since: Instant::now(),
        }
    }

    /// Returns how many bytes the reader has not taken. The error is a sentence.
    fn look(&mut self) -> Result<usize, String> {
        let fd = self.outlet.file.as_raw_fd();
        let left = match self.outlet.kind {
            Kind::Other => return Ok(0),
            Kind::Pipe => still_left(|| ask::left_in_pipe(fd), || ask::is_closed(fd)),
            Kind::Socket => still_left(|| ask::left_in_socket(fd), || ask::is_closed(fd)),
        }?;
        if left != self.left {
            (self.left, self.since) = (left, Instant::now());
        }
        match self.since.elapsed() < TAKEN_WAIT {
            true => Ok(left),
            false => Err(format!(
                "the reader took nothing for {} seconds",
                TAKEN_WAIT.as_secs()
            )),
        }
    }
}

/// Asks how much is left, and then whether the reader closed; that it closed counts, whatever is
/// left.
fn still_left(
    left: impl FnOnce() -> io::Result<usize>,
    is_closed: impl FnOnce() -> io::Result<bool>,
) -> Result<usize, String> {
    let left = left().map_err(|e| format!("what is left cannot be asked: {e}"))?;
    match is_closed().map_err(|e| format!("the reader cannot be asked: {e}"))? {
        true => Err("the reader closed".to_string()),
        false => Ok(left),
    }
}

#[cfg(target_os = "macos")]
mod ask {
    use super::*;
    use std::mem::{size_of, zeroed};
    use std::ptr::null_mut;

    /// How many bytes a pipe holds, asked at the end that writes.
    pub fn left_in_pipe(fd: RawFd) -> io::Result<usize> {
        // SAFETY: zeros are a valid `stat`, which `fstat` fills and which lives through the call.
        let info = unsafe {
            let mut info: libc::stat = zeroed();
            checked(libc::fstat(fd, &mut info))?;
            info
        };
        usize::try_from(info.st_size).map_err(io::Error::other)
    }

    /// How many bytes a socket holds; all it can hold while less than its low-water mark is free.
    pub fn left_in_socket(fd: RawFd) -> io::Result<usize> {
        let mut size: libc::c_int = 0;
        let mut length = size_of::<libc::c_int>() as libc::socklen_t;
        let place = (&raw mut size).cast();
        // SAFETY: `size` and `length` live through the call, and `length` is the size of `size`.
        checked(unsafe {
            libc::getsockopt(fd, libc::SOL_SOCKET, libc::SO_SNDBUF, place, &mut length)
        })?;
        let free = writable(fd)?.map_or(0, |event| event.data);
        Ok((size as isize).abs_diff(free))
    }

    /// Whether nobody can read any more.
    pub fn is_closed(fd: RawFd) -> io::Result<bool> {
        Ok(writable(fd)?.is_some_and(|event| event.flags & libc::EV_EOF != 0))
    }

    /// The event for writing; `None` while less than the low-water mark is free.
    fn writable(fd: RawFd) -> io::Result<Option<libc::kevent>> {
        // SAFETY: the events and the time live through the calls, and the counts are theirs; the
        // queue is closed once, here.
        unsafe {
            let queue = checked(libc::kqueue())?;
            let asked = libc::kevent {
                ident: fd as libc::uintptr_t,
                filter: libc::EVFILT_WRITE,
                flags: libc::EV_ADD,
                fflags: 0,
                data: 0,
                udata: null_mut(),
            };
            let mut event = asked;
            let now: libc::timespec = zeroed();
            let found = libc::kevent(queue, &asked, 1, &mut event, 1, &now);
            let found = checked(found);
            libc::close(queue);
            if found? == 0 {
                return Ok(None);
            }
            if event.flags & libc::EV_ERROR != 0 {
                return Err(io::Error::from_raw_os_error(event.data as i32));
            }
            Ok(Some(event))
        }
    }
}

#[cfg(target_os = "linux")]
mod ask {
    use super::*;

    /// How many bytes a pipe holds.
    pub fn left_in_pipe(fd: RawFd) -> io::Result<usize> {
        left(fd, libc::FIONREAD)
    }

    /// How many bytes of memory hold what the reader of a socket has not taken.
    pub fn left_in_socket(fd: RawFd) -> io::Result<usize> {
        left(fd, libc::TIOCOUTQ)
    }

    fn left(fd: RawFd, request: libc::Ioctl) -> io::Result<usize> {
        let mut size: libc::c_int = 0;
        // SAFETY: both requests write one `int`, which lives through the call.
        checked(unsafe { libc::ioctl(fd, request, &mut size) })?;
        usize::try_from(size).map_err(io::Error::other)
    }

    /// Whether nobody can read any more.
    pub fn is_closed(fd: RawFd) -> io::Result<bool> {
        let mut asked = libc::pollfd {
            fd,
            events: 0,
            revents: 0,
        };
        // SAFETY: one entry is given, and it lives through the call.
        checked(unsafe { libc::poll(&mut asked, 1, 0) })?;
        Ok(asked.revents & (libc::POLLERR | libc::POLLHUP) != 0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    #[test]
    fn a_reader_that_closes_between_the_two_questions_did_not_take_the_rest() {
        let closed = Cell::new(false);
        // The reader closes right after the first question, whichever it is.
        let left = || Ok(if closed.replace(true) { 0 } else { 5 });
        let is_closed = || Ok(closed.replace(true));
        assert!(still_left(left, is_closed).is_err());
    }

    #[test]
    fn what_cannot_be_asked_is_not_taken() {
        let fails = || Err(io::Error::other("x"));
        assert!(still_left(fails, || Ok(false)).is_err());
        assert!(still_left(|| Ok(0), || Err(io::Error::other("x"))).is_err());
        assert_eq!(still_left(|| Ok(3), || Ok(false)), Ok(3));
    }
}
