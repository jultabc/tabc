//! Named constants shared by the modules of this crate.

use std::time::Duration;

/// The state directory inside the user's home directory, and the files in it.
pub const STATE_DIR_NAME: &str = ".tabc";
pub const CONFIG_NAME: &str = "config.json";
pub const LEDGER_NAME: &str = "tabus.db";

/// Settings used when nothing else gives them.
pub const DEFAULT_BUS_HOST: &str = "127.0.0.1";
pub const DEFAULT_BUS_PORT: u16 = 8765;
pub const DEFAULT_DOORBELL_POLL_SEC: f64 = 2.0;

/// Longest allowed time between doorbell rounds: one day.
pub const MAX_DOORBELL_POLL_SEC: f64 = 86_400.0;

/// Most digits a port may be written with.
pub const MAX_PORT_DIGITS: usize = 5;

/// The rules of the messages between tabd and its clients.
pub const PROTOCOL_VERSION: &str = "tabus.v1";

/// Exit codes: refused, trying again gives the same; and refused for now, trying again may work.
pub const EXIT_REFUSED: u8 = 2;
pub const EXIT_TRY_AGAIN: u8 = 75;

/// How long a ledger read waits for another process that holds the ledger.
pub const LEDGER_BUSY_TIMEOUT: Duration = Duration::from_secs(10);

/// Base58 alphabet (Bitcoin / Solana), index = digit value.
pub const B58_ALPHABET: &[u8; 58] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

/// Number base of base58 text: the alphabet length.
pub const B58_BASE: u32 = B58_ALPHABET.len() as u32;

/// Length of a sha256 digest written as lowercase hex.
pub const SHA256_HEX_LEN: usize = 64;

/// Length in bytes of a raw ed25519 private key file.
pub const SECRET_KEY_LEN: usize = 32;

/// Length in bytes of a raw ed25519 public key.
pub const PUBLIC_KEY_LEN: usize = 32;

/// Length in bytes of an ed25519 signature.
pub const SIGNATURE_LEN: usize = 64;

/// Prefix of a per-node key file name.
pub const KEY_FILE_PREFIX: &str = ".node_key.";

/// Separator between the five hashed fields of a canonical request.
pub const CANONICAL_SEPARATOR: &str = "\n";
