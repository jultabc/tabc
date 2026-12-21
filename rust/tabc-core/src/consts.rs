//! Named constants shared by the modules of this crate.

use std::time::Duration;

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
