//! The state directory: there, and open to its owner only.

use std::fs::{self, DirBuilder, Permissions};
use std::io;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::Path;

pub const MODE: u32 = 0o700;

/// The bits of a mode that let others in, and those a mode is shown with.
pub const OF_OTHERS: u32 = 0o077;
const SHOWN: u32 = 0o777;

/// Makes the directory when it is missing, and takes away what others may do in it. Returns what
/// to tell the user when something was taken away.
pub fn prepare(dir: &Path) -> io::Result<Option<String>> {
    DirBuilder::new().recursive(true).mode(MODE).create(dir)?;
    let mode = fs::metadata(dir)?.permissions().mode() & SHOWN;
    if mode & OF_OTHERS == 0 {
        return Ok(None);
    }
    fs::set_permissions(dir, Permissions::from_mode(MODE))?;
    Ok(Some(format!(
        "tightened {} from {mode:o} to {MODE:o} — it holds private keys",
        dir.display()
    )))
}
