//! The state directory: there, and open to its owner only.

use std::fs::{self, DirBuilder, Permissions};
use std::io;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::Path;

pub const MODE: u32 = 0o700;

/// The bits of a mode that let others in.
pub const OF_OTHERS: u32 = 0o077;

/// Makes the directory when it is missing, and takes away what others may do in it.
pub fn prepare(dir: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(MODE).create(dir)?;
    let mode = fs::metadata(dir)?.permissions().mode();
    if mode & OF_OTHERS != 0 {
        fs::set_permissions(dir, Permissions::from_mode(MODE))?;
        eprintln!(
            "tabd: tightened {} to {MODE:o} — it holds private keys",
            dir.display()
        );
    }
    Ok(())
}
