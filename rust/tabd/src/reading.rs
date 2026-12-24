//! Reading from a connection for a limited time.

use std::io::{self, Read};
use std::net::TcpStream;
use std::os::unix::net::UnixStream;
use std::time::{Duration, Instant};

/// A connection whose reads can be given a limit.
pub trait Connection: Read {
    fn wait_at_most(&self, limit: Duration) -> io::Result<()>;
    fn wait_never(&self, never: bool) -> io::Result<()>;
}

impl Connection for TcpStream {
    fn wait_at_most(&self, limit: Duration) -> io::Result<()> {
        self.set_read_timeout(Some(limit))
    }
    fn wait_never(&self, never: bool) -> io::Result<()> {
        self.set_nonblocking(never)
    }
}

impl Connection for UnixStream {
    fn wait_at_most(&self, limit: Duration) -> io::Result<()> {
        self.set_read_timeout(Some(limit))
    }
    fn wait_never(&self, never: bool) -> io::Result<()> {
        self.set_nonblocking(never)
    }
}

/// Reads what comes within `limit`. Where that limit cannot be set, reads only what is already
/// there, and fails at once when there is nothing.
pub fn read_within(
    stream: &mut impl Connection,
    limit: Duration,
    chunk: &mut [u8],
) -> io::Result<usize> {
    let Err(unset) = stream.wait_at_most(limit) else {
        return stream.read(chunk);
    };
    stream.wait_never(true)?;
    let came = stream.read(chunk);
    stream.wait_never(false)?;
    came.map_err(|e| match waited(&e) {
        true => io::Error::other(format!("no more is there and no wait can be set: {unset}")),
        false => e,
    })
}

/// How long the next read may wait: `idle`, less when the deadline is nearer, `None` once it has
/// passed.
pub fn time_left(deadline: Instant, idle: Duration) -> Option<Duration> {
    let left = deadline.checked_duration_since(Instant::now())?;
    (!left.is_zero()).then(|| left.min(idle))
}

/// Whether a read ended because its limit was over.
pub fn waited(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
    )
}
