//! What the operating system says.

use std::io;

/// Takes what a system call returned; its error when that is -1.
pub fn checked(returned: libc::c_int) -> io::Result<libc::c_int> {
    match returned {
        -1 => Err(io::Error::last_os_error()),
        returned => Ok(returned),
    }
}

/// Why a call failed, without the number of the error.
pub fn why(e: &io::Error) -> String {
    let text = e.to_string();
    let words = text.split(" (os error").next();
    words.unwrap_or_default().to_string()
}
