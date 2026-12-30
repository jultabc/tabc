//! Limits of one request, and the clock allowance of a signature.

use std::time::Duration;

/// How long the line of an admin request may take to arrive and its answer to be taken, its
/// longest length, and how long the one who asked waits.
pub const ADMIN_READ: Duration = Duration::from_secs(3);
pub const MAX_ADMIN_LINE_BYTES: usize = 64 * 1024;
pub const ADMIN_ANSWER: Duration = Duration::from_secs(30);

/// Longest one socket read may wait for data.
pub const SOCKET_IDLE: Duration = Duration::from_secs(3);

/// Longest the whole body of an accepted request may take to arrive.
pub const BODY_READ: Duration = Duration::from_secs(30);

/// Largest accepted request body.
pub const MAX_REQUEST_BYTES: u64 = 512 * 1024;

/// Largest refused body that is read and dropped before the answer, and for how long.
pub const DRAIN_MAX_BYTES: u64 = 16 * 1024 * 1024;
pub const DRAIN: Duration = Duration::from_secs(5);

/// Longest request line or header line, and most headers.
pub const MAX_LINE_BYTES: usize = 65_536;
pub const MAX_HEADERS: usize = 99;

/// Bytes taken from the socket in one read.
pub const READ_BYTES: usize = 64 * 1024;

/// How far the time of a signature may be from this machine's clock, in seconds.
pub const SIGNATURE_WINDOW_SEC: u64 = 300;

/// How long an answer waits for the ledger to write what is only shown.
pub const SHOWN_WAIT: Duration = Duration::from_secs(1);

/// Longest a request for mail waits for a letter, and how often it looks.
pub const PULL_HOLD: Duration = Duration::from_secs(25);
pub const PULL_TICK: Duration = Duration::from_millis(500);
