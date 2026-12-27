//! The environment variables of this program, and the state paths they lead to.

use crate::consts::CONFIG_NAME;
use crate::paths;
use crate::ring_ledger::Start;
use std::env;
use std::io;
use std::path::{Path, PathBuf};

const HOME: &str = "HOME";
const STATE_DIR: &str = "TABC_HOME";
const LEDGER: &str = "TABC_DB";
const DOORBELL_SPOOL: &str = "TABC_DOORBELL_SPOOL";
const DOORBELL_LEDGER: &str = "DOORBELL_LEDGER";
const DOORBELL_FAIL: &str = "TABC_DOORBELL_FAIL";
pub const BUS_URL: &str = "TABC_BUS_URL";
pub const DOORBELL_POLL_SEC: &str = "DOORBELL_POLL_SEC";
const DOORBELL_MODE: &str = "DOORBELL_MODE";
const DOORBELL_BY: &str = "DOORBELL_BY";
const DOORBELL_WHY: &str = "DOORBELL_WHY";
const CODEX_SOCKET: &str = "CODEX_APP_SERVER_SOCKET";
const CODEX_OWNERS: &str = "TABC_CODEX_OWNER_DIR";
const CODEX_RESUME: &str = "TABC_CODEX_RESUME";

/// Where these are below the home directory when the environment does not say.
const USUAL_CODEX_SOCKET: &str = ".codex/app-server-control/app-server-control.sock";
const USUAL_CODEX_OWNERS: &str = ".local/state/tabc/codex-thread-owners";

/// The names of the variables that hold the name of the user, the first that is set first.
const USER: [&str; 4] = ["LOGNAME", "USER", "LNAME", "USERNAME"];

/// Where doorbell lines go below the state directory.
const DOORBELL_DIR: [&str; 2] = ["data", "doorbell"];

/// Where one installation keeps its files. Nothing is created here.
pub struct StatePaths {
    pub dir: PathBuf,
    pub config: PathBuf,
    pub ledger: PathBuf,
}

/// The state directory, the config file and the ledger the environment points to.
pub fn state_paths() -> io::Result<StatePaths> {
    let account_home = || env::home_dir().ok_or_else(|| io::Error::other("no home directory"));
    let dir = paths::state_dir(
        env::var_os(STATE_DIR).as_deref(),
        env::var_os(HOME).as_deref(),
        account_home,
        env::current_dir,
    )?;
    Ok(StatePaths {
        config: dir.join(CONFIG_NAME),
        ledger: paths::ledger_path(env::var_os(LEDGER).as_deref(), &dir),
        dir,
    })
}

/// Takes the state directory; returns the directory doorbell lines are written to.
pub fn doorbell_spool(state_dir: &Path) -> PathBuf {
    env::var_os(DOORBELL_SPOOL).map_or_else(
        || {
            DOORBELL_DIR
                .iter()
                .fold(state_dir.into(), |dir, part| dir.join(part))
        },
        PathBuf::from,
    )
}

/// Takes the state directory; returns the ledger of the doorbell.
pub fn doorbell_ledger(state_dir: &Path) -> PathBuf {
    let usual = || state_dir.join("data").join("doorbell_ring.db");
    env::var_os(DOORBELL_LEDGER).map_or_else(usual, PathBuf::from)
}

/// The setting that makes every doorbell fail, as it is written, when it is on.
pub fn doorbell_must_fail() -> Option<String> {
    (env::var_os(DOORBELL_FAIL)? == "1").then(|| format!("{DOORBELL_FAIL}=1"))
}

/// How the doorbell is to work, as it is written.
pub fn doorbell_mode() -> Option<String> {
    text(DOORBELL_MODE)
}

/// Who starts the doorbell, and why, as far as the environment says.
pub fn doorbell_start() -> Start {
    Start {
        user: USER
            .iter()
            .find_map(|name| text(name).filter(|user| !user.is_empty())),
        by: text(DOORBELL_BY),
        why: text(DOORBELL_WHY),
    }
}

/// The socket of the app-server of Codex.
pub fn codex_socket() -> PathBuf {
    below_home(CODEX_SOCKET, USUAL_CODEX_SOCKET)
}

/// The folder that says which state directory a thread of Codex belongs to.
pub fn codex_owners() -> PathBuf {
    below_home(CODEX_OWNERS, USUAL_CODEX_OWNERS)
}

/// Whether a thread of Codex is loaded when a text waits there for long.
pub fn codex_resumes() -> bool {
    env::var_os(CODEX_RESUME).is_none_or(|written| written != "0")
}

/// The path in a variable, where a first part `~` is the home directory, or the usual one below
/// that when it is not set or empty.
fn below_home(name: &str, usual: &str) -> PathBuf {
    let home = || env::home_dir().unwrap_or_default();
    match env::var_os(name).filter(|written| !written.is_empty()) {
        None => home().join(usual),
        Some(written) => match Path::new(&written).strip_prefix("~") {
            Ok(rest) => home().join(rest),
            Err(_) => written.into(),
        },
    }
}

fn text(name: &str) -> Option<String> {
    Some(env::var_os(name)?.to_string_lossy().into_owned())
}
