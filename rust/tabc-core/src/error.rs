//! Error type of this crate.

use std::fmt;

/// What SQLite says of a ledger that could not be used, with its extended result code.
#[derive(Debug, Clone, PartialEq)]
pub struct Fault {
    pub code: Option<i32>,
    pub why: String,
}

impl From<rusqlite::Error> for Fault {
    fn from(e: rusqlite::Error) -> Fault {
        Fault {
            code: e.sqlite_extended_error_code(),
            why: e.to_string(),
        }
    }
}

/// Reasons an operation is refused.
#[derive(Debug)]
pub enum CoreError {
    /// Node id is empty or has a character outside ASCII letters, digits, '-' and '_'.
    UnsafeNodeId(String),
    /// Key file could not be read (missing, unreadable).
    KeyUnreadable(String),
    /// A new key file could not be made.
    KeyNotMade(String),
    /// Key file does not hold exactly the expected number of bytes.
    KeyLength(usize),
    /// Text holds a character outside the base58 alphabet.
    NotBase58(char),
    /// A setting cannot be used; the text names where it stands and which one it is.
    Config(String),
    /// Another process held the ledger for the whole waiting time; trying again may work.
    LedgerBusy(String),
    /// Ledger could not be opened or read (missing, not a database, no permission).
    LedgerUnreadable(String),
    /// The path of the ledger or of its lock file leads to no file, or to another than at the start.
    LedgerMoved(String),
    /// A tabd served a ledger here before, and now there is none.
    LedgerGone(String),
    /// There is no ledger, and beside its path is a file SQLite may need for the one that was
    /// there. A new ledger would take its place.
    LedgerLeft { ledger: String, beside: String },
    /// Another ledger was served here before, and beside this one is a file SQLite may need for
    /// that ledger. Opened with another, it can damage it.
    LedgerMixed { ledger: String, beside: String },
    /// Ledger does not have the known shape; one line for each difference.
    LedgerShape(Vec<String>),
}

impl fmt::Display for CoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CoreError::UnsafeNodeId(n) => write!(f, "node id is not safe as a file name: {n:?}"),
            CoreError::KeyUnreadable(m) => write!(f, "node key file cannot be read: {m}"),
            CoreError::KeyNotMade(m) => write!(f, "node key file cannot be made: {m}"),
            CoreError::KeyLength(n) => write!(f, "node key file is corrupt (got {n} bytes)"),
            CoreError::NotBase58(c) => write!(f, "not a base58 character: {c:?}"),
            CoreError::Config(m) => write!(f, "{m}"),
            CoreError::LedgerBusy(m) => write!(f, "ledger is in use: {m}"),
            CoreError::LedgerUnreadable(m) => write!(f, "ledger cannot be read: {m}"),
            CoreError::LedgerMoved(m) => write!(f, "ledger was moved: {m}"),
            CoreError::LedgerGone(p) => write!(
                f,
                "a tabd served a ledger at {p} before, and now there is none"
            ),
            CoreError::LedgerLeft { ledger, beside } => write!(
                f,
                "there is no ledger at {ledger}, and {beside} may be needed to recover the previous \
                 one"
            ),
            CoreError::LedgerMixed { ledger, beside } => write!(
                f,
                "{ledger} is not the file a tabd served before, and {beside} may belong to that one"
            ),
            CoreError::LedgerShape(d) => {
                write!(f, "ledger does not have the known shape:\n{}", d.join("\n"))
            }
        }
    }
}

impl std::error::Error for CoreError {}
