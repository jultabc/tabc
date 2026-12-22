//! The environment variables of this program, and the state paths they lead to.

use crate::consts::CONFIG_NAME;
use crate::paths;
use std::env;
use std::io;
use std::path::PathBuf;

const HOME: &str = "HOME";
const STATE_DIR: &str = "TABC_HOME";
const LEDGER: &str = "TABC_DB";
pub const BUS_URL: &str = "TABC_BUS_URL";
pub const DOORBELL_POLL_SEC: &str = "DOORBELL_POLL_SEC";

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
