//! Holding a ledger so that one tabd at a time serves it.

use std::fs::{self, File, OpenOptions, TryLockError};
use std::io;
use std::os::unix::fs::{FileExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;
use tabc_core::ledger::Place;

const SUFFIX: &str = ".tabd-lock";
const MODE: u32 = 0o600;

/// What a lock file holds once this ledger was served: the number of the file, and when it was made
/// or `-` where that is not known.
fn mark_of(ledger: &Path) -> io::Result<String> {
    let file = fs::metadata(ledger)?;
    let made = file.created().ok();
    let made = made.and_then(|at| at.duration_since(UNIX_EPOCH).ok());
    let made = made.map_or("-".to_string(), |at| at.as_nanos().to_string());
    Ok(format!("served {} {made}\n", file.ino()))
}

/// The held ledger. The lock ends when this value is dropped or the process ends.
#[derive(Debug)]
pub struct Held {
    pub ledger: PathBuf,
    path: PathBuf,
    file: File,
}

impl Held {
    /// Whether a tabd served a ledger here before.
    pub fn is_marked(&self) -> io::Result<bool> {
        Ok(self.file.metadata()?.len() > 0)
    }

    /// Whether the ledger that is here now is the one that was served.
    pub fn is_same(&self) -> io::Result<bool> {
        let mark = mark_of(&self.ledger)?;
        Ok(fs::read(&self.path)? == mark.as_bytes())
    }

    /// Notes in the lock file that this ledger was served, and returns where the two are.
    pub fn mark(&self) -> io::Result<Place> {
        if !self.is_same()? {
            let mark = mark_of(&self.ledger)?;
            self.file.write_all_at(mark.as_bytes(), 0)?;
            self.file.set_len(mark.len() as u64)?;
            self.file.sync_all()?;
        }
        Place::new(&self.ledger, &self.path, &self.file)
    }

    /// The path of the lock file.
    pub fn path(&self) -> &Path {
        &self.path
    }
}

#[derive(Debug)]
pub enum NotHeld {
    /// Another tabd holds this ledger.
    Taken(PathBuf),
    /// The ledger file has more than one name, so its lock could be passed by.
    ManyNames(PathBuf),
    Failed(PathBuf, io::Error),
}

/// Takes the path of a ledger; follows links to the file itself and locks the file beside it.
/// The ledger is not opened and may be missing; its directory may not.
pub fn hold(path: &Path) -> Result<Held, NotHeld> {
    let failed = |e| NotHeld::Failed(path.to_path_buf(), e);
    let ledger = real_path(path).map_err(failed)?;
    match fs::metadata(&ledger) {
        Ok(file) if file.nlink() > 1 => return Err(NotHeld::ManyNames(ledger)),
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(failed(e)),
        _ => {}
    }
    let mut name = ledger.clone().into_os_string();
    name.push(SUFFIX);
    let lock = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(MODE)
        .open(&name)
        .map_err(failed)?;
    match lock.try_lock() {
        Ok(()) => Ok(Held {
            ledger,
            path: name.into(),
            file: lock,
        }),
        Err(TryLockError::WouldBlock) => Err(NotHeld::Taken(ledger)),
        Err(TryLockError::Error(e)) => Err(failed(e)),
    }
}

/// The path without links in it. Of a file that is missing, its directory is followed; a link
/// that leads nowhere is an error.
fn real_path(path: &Path) -> io::Result<PathBuf> {
    match fs::canonicalize(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound && fs::symlink_metadata(path).is_err() => {
            let name = path.file_name().ok_or(e)?;
            let dir = path.parent().filter(|d| !d.as_os_str().is_empty());
            Ok(fs::canonicalize(dir.unwrap_or(Path::new(".")))?.join(name))
        }
        found => found,
    }
}
