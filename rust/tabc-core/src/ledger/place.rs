//! Where a served ledger is: its file and the lock file beside it, as they were at the start.

use crate::error::CoreError;
use std::fs::{self, File, Metadata};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

/// The device and the number of a file on it: the same while the file is, whatever its name.
type FileId = (u64, u64);

fn id(file: &Metadata) -> FileId {
    (file.dev(), file.ino())
}

/// A ledger and its lock file. A path that leads to another file, or to none, was moved.
#[derive(Debug, Clone)]
pub struct Place {
    ledger: PathBuf,
    files: [(PathBuf, FileId); 2],
}

impl Place {
    /// Takes a ledger that is there, and the path and the open file of its lock.
    pub fn new(ledger: &Path, lock_path: &Path, lock: &File) -> io::Result<Place> {
        let files = [
            (ledger.to_path_buf(), id(&fs::metadata(ledger)?)),
            (lock_path.to_path_buf(), id(&lock.metadata()?)),
        ];
        Ok(Place {
            ledger: ledger.to_path_buf(),
            files,
        })
    }

    /// Stops when a path leads to another file than at the start, or cannot be looked at.
    pub(super) fn check(&self) -> Result<(), CoreError> {
        for (path, at_start) in &self.files {
            let why = match fs::metadata(path) {
                Ok(now) if id(&now) == *at_start => continue,
                Ok(_) => "is another file than at the start".to_string(),
                Err(e) => format!("cannot be looked at: {e}"),
            };
            return Err(CoreError::LedgerMoved(format!("{} {why}", path.display())));
        }
        Ok(())
    }
}

impl AsRef<Path> for Place {
    fn as_ref(&self) -> &Path {
        &self.ledger
    }
}

/// Takes why a ledger could not be opened; says that it was moved when no file is at its path.
pub(super) fn not_opened(path: &Path, why: CoreError) -> CoreError {
    match fs::metadata(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            CoreError::LedgerMoved(format!("no ledger at {}", path.display()))
        }
        _ => why,
    }
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;

    /// The place of a ledger in a test, with a new lock file.
    pub fn of(ledger: &Path) -> Place {
        let lock = ledger.with_extension("lock");
        Place::new(ledger, &lock, &File::create(&lock).unwrap()).unwrap()
    }

    #[test]
    fn a_file_that_was_replaced_or_is_gone_was_moved_and_one_that_grew_was_not() {
        let dir = std::env::temp_dir().join(format!("tabc-core-place-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let ledger = dir.join("tabus.db");
        fs::write(&ledger, "a").unwrap();
        let place = of(&ledger);
        fs::write(&ledger, "longer").unwrap();
        assert!(place.check().is_ok());
        for path in [ledger.clone(), ledger.with_extension("lock")] {
            let kept = dir.join("kept");
            fs::rename(&path, &kept).unwrap();
            assert!(matches!(place.check(), Err(CoreError::LedgerMoved(_))));
            fs::copy(&kept, &path).unwrap();
            assert!(matches!(place.check(), Err(CoreError::LedgerMoved(_))));
            fs::rename(&kept, &path).unwrap();
            assert!(place.check().is_ok());
        }
        fs::remove_dir_all(&dir).unwrap();
    }
}
