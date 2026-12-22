//! Settings and state paths as JSON text, with the environment they depend on.

use serde_json::json;
use std::env;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use tabc_core::config::Config;
use tabc_core::environment::{self, BUS_URL, DOORBELL_POLL_SEC};
use tabc_core::error::CoreError;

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
    let found_paths = environment::state_paths()?;
    let bytes = |path: &Path| json!(path.as_os_str().as_bytes());
    let found = json!({
        "config": bytes(&found_paths.config),
        "ledger": bytes(&found_paths.ledger),
    });
    Ok(found.to_string())
}
