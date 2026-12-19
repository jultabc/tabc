//! Error type of this crate.

use std::fmt;

/// Reasons an operation is refused.
#[derive(Debug)]
pub enum CoreError {
    /// Node id is empty or has a character outside ASCII letters, digits, '-' and '_'.
    UnsafeNodeId(String),
    /// Key file could not be read (missing, unreadable).
    KeyUnreadable(String),
    /// Key file does not hold exactly the expected number of bytes.
    KeyLength(usize),
    /// Text holds a character outside the base58 alphabet.
    NotBase58(char),
}

impl fmt::Display for CoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CoreError::UnsafeNodeId(n) => write!(f, "node id is not safe as a file name: {n:?}"),
            CoreError::KeyUnreadable(m) => write!(f, "node key file cannot be read: {m}"),
            CoreError::KeyLength(n) => write!(f, "node key file is corrupt (got {n} bytes)"),
            CoreError::NotBase58(c) => write!(f, "not a base58 character: {c:?}"),
        }
    }
}

impl std::error::Error for CoreError {}
