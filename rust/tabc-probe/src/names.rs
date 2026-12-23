//! The keys tac names are compared by.

use std::io;
use std::path::Path;
use tabc_core::tac_name;

/// Takes a file with a JSON list of names; returns the JSON list of their keys, in that order.
pub fn keys(path: &Path) -> io::Result<String> {
    let names: Vec<String> = serde_json::from_slice(&std::fs::read(path)?)?;
    let keys: Vec<String> = names.iter().map(|name| tac_name::key(name)).collect();
    Ok(serde_json::to_string(&keys)?)
}
