//! What tac names are compared by, and why a text cannot be one.

use std::io;
use std::path::Path;
use tabc_core::tac_name;

fn listed(path: &Path) -> io::Result<Vec<String>> {
    Ok(serde_json::from_slice(&std::fs::read(path)?)?)
}

/// Takes a file with a JSON list of names; returns the JSON list of their keys, in that order.
pub fn keys(path: &Path) -> io::Result<String> {
    let keys: Vec<String> = listed(path)?.iter().map(|n| tac_name::key(n)).collect();
    Ok(serde_json::to_string(&keys)?)
}

/// Takes a file with a JSON list of texts; returns the JSON list of why each is refused as a name,
/// null for one that is not, in that order.
pub fn refusals(path: &Path) -> io::Result<String> {
    let texts = listed(path)?;
    let why: Vec<Option<&str>> = texts.iter().map(|t| tac_name::check(t).err()).collect();
    Ok(serde_json::to_string(&why)?)
}
