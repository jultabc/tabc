//! What an installation says of itself when a node registers. Neither proves who asks.

use crate::text::strip;
use crate::{new_file, random};
use std::fs;
use std::io::{self, ErrorKind};
use std::path::Path;

const ID_FILE: &str = "host_id";
const EMAIL_FILE: &str = "user_email";

/// The identifier of this installation, which says whose routes are whose. Made when there is none.
pub fn id(state_dir: &Path) -> io::Result<String> {
    let path = state_dir.join(ID_FILE);
    if !path.exists() {
        new_file::make(&path, random::uuid()?.as_bytes())?;
    }
    Ok(strip(&fs::read_to_string(path)?).to_string())
}

/// The address of the owner; `None` when none is kept or the file cannot be opened.
pub fn email(state_dir: &Path) -> io::Result<Option<String>> {
    match fs::read_to_string(state_dir.join(EMAIL_FILE)) {
        Ok(text) => Ok(Some(strip(&text).to_string()).filter(|email| !email.is_empty())),
        Err(e) if e.kind() == ErrorKind::InvalidData => Err(e),
        Err(_) => Ok(None),
    }
}
