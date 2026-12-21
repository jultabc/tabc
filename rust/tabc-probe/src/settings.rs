//! Settings and state paths as JSON text, with the environment they depend on.

use serde_json::json;
use std::env;
use std::ffi::{OsStr, OsString};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use tabc_core::config::Config;
use tabc_core::consts::CONFIG_NAME;
use tabc_core::error::CoreError;
use tabc_core::paths;

const HOME: &str = "HOME";
const STATE_DIR: &str = "TABC_HOME";
const LEDGER: &str = "TABC_DB";
const BUS_URL: &str = "TABC_BUS_URL";
const DOORBELL_POLL_SEC: &str = "DOORBELL_POLL_SEC";

/// Takes a config file; returns its values and the values used once the environment is counted.
pub fn read(path: &Path) -> Result<String, CoreError> {
    let config = Config::read(path)?;
    let bus_url = config.bus_url(BUS_URL, env::var_os(BUS_URL).as_deref())?;
    let doorbell_poll_sec =
        config.doorbell_poll_sec(DOORBELL_POLL_SEC, env::var_os(DOORBELL_POLL_SEC).as_deref())?;
    let found = json!({
        "file": {
            "port": config.port,
            "bus_url": config.bus_url,
            "doorbell_poll_sec": config.doorbell_poll_sec,
            "attach_dirs": config.attach_dirs,
        },
        "used": {
            "port": config.bus_port(),
            "bus_url": bus_url,
            "doorbell_poll_sec": doorbell_poll_sec,
            "attach_dirs": config.attach_dirs(),
        },
    });
    Ok(found.to_string())
}

/// The config file and the ledger the environment points to, each as its bytes.
pub fn state_paths() -> io::Result<String> {
    let set = |name: &str| -> Option<OsString> { env::var_os(name) };
    let account_home = || env::home_dir().ok_or_else(|| io::Error::other("no home directory"));
    let dir = paths::state_dir(
        set(STATE_DIR).as_deref(),
        set(HOME).as_deref(),
        account_home,
        env::current_dir,
    )?;
    let bytes = |path: &OsStr| json!(path.as_bytes());
    let found = json!({
        "config": bytes(dir.join(CONFIG_NAME).as_os_str()),
        "ledger": bytes(paths::ledger_path(set(LEDGER).as_deref(), &dir).as_os_str()),
    });
    Ok(found.to_string())
}
