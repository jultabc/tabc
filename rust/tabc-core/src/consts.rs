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

/// The headers that sign a request: the node, the time and the signature.
pub const SIGNING_HEADERS: [&str; 3] = ["X-Node", "X-Node-Ts", "X-Node-Sig"];

/// The error for a path that tabd does not know.
pub const NO_PATH: &str = "not found";

/// The code of a refusal whose shortened id fits several messages.
pub const REPLY_TARGET_AMBIGUOUS: &str = "REPLY_TARGET_AMBIGUOUS";

/// What a registration says of an automatic Enter setting that was not given.
pub const SAME_ROUTE_KEPT: &str = "preserve-same-route";

/// Stands before the adapter in the sentence of a registration that made a route.
pub const ROUTE_MADE: &str = "route=";

/// The most that one request gets: titles of a mailbox, hits of a search in tacs, letters of a tac.
pub const TITLES_MOST: i64 = 200;
pub const HITS_MOST: i64 = 200;
pub const LETTERS_MOST: i64 = 200;

/// Longest text to search tacs for, in characters.
pub const SEARCH_TEXT_MOST: usize = 500;

/// Exit codes: refused, trying again gives the same; and refused for now, trying again may work.
pub const EXIT_REFUSED: u8 = 2;
pub const EXIT_TRY_AGAIN: u8 = 75;

/// How long a ledger read waits for another process that holds the ledger.
pub const LEDGER_BUSY_TIMEOUT: Duration = Duration::from_secs(10);

/// Base58 alphabet (Bitcoin / Solana), index = digit value.
pub const B58_ALPHABET: &[u8; 58] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

/// Number base of base58 text: the alphabet length.
pub const B58_BASE: u32 = B58_ALPHABET.len() as u32;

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
