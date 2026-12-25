//! The user a process runs as.

use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;

/// The user id of this process.
pub fn own() -> u32 {
    // SAFETY: geteuid takes nothing and cannot fail.
    unsafe { libc::geteuid() }
}

/// The user id of the process at the other end, as the system says it.
#[cfg(target_os = "macos")]
pub fn at_other_end(stream: &UnixStream) -> io::Result<u32> {
    let (mut user, mut group) = (0, 0);
    // SAFETY: the descriptor is open while `stream` is, and both pointers lead to live values.
    match unsafe { libc::getpeereid(stream.as_raw_fd(), &mut user, &mut group) } {
        0 => Ok(user),
        _ => Err(io::Error::last_os_error()),
    }
}

/// The user id of the process at the other end, as the system says it.
#[cfg(target_os = "linux")]
pub fn at_other_end(stream: &UnixStream) -> io::Result<u32> {
    let mut found = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let whole = size_of::<libc::ucred>() as libc::socklen_t;
    let mut size = whole;
    // SAFETY: the descriptor is open while `stream` is, and `size` is the size of `found`.
    let done = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&raw mut found).cast(),
            &mut size,
        )
    };
    match done {
        0 if size == whole => Ok(found.uid),
        0 => Err(io::Error::other("the system gave no user")),
        _ => Err(io::Error::last_os_error()),
    }
}
