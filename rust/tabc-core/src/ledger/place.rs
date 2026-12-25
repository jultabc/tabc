//! Where a served ledger is: its file and the lock file beside it, as they were at the start.

use super::ledger_error;
use crate::error::CoreError;
use rusqlite::Connection;
use std::fs::{self, File, Metadata};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

/// The device and the number of a file on it: the same while the file is, whatever its name.
type FileId = (u64, u64);

fn id(file: &Metadata) -> FileId {
    (file.dev(), file.ino())
}

/// A path, and the file it led to at the start.
#[derive(Debug, Clone)]
struct Kept {
    path: PathBuf,
    at_start: FileId,
}

impl Kept {
    /// `LedgerMoved` when the path leads to another file, or to none that can be looked at.
    fn check(&self) -> Result<(), CoreError> {
        let why = match fs::metadata(&self.path) {
            Ok(now) if id(&now) == self.at_start => return Ok(()),
            Ok(_) => "is another file than at the start".to_string(),
            Err(e) => format!("cannot be looked at: {e}"),
        };
        let moved = format!("{} {why}", self.path.display());
        Err(CoreError::LedgerMoved(moved))
    }
}

/// A ledger and its lock file.
#[derive(Debug, Clone)]
pub struct Place {
    ledger: Kept,
    lock: Kept,
}

impl Place {
    /// Takes a ledger that is there, and the path and the open file of its lock.
    pub fn new(ledger: &Path, lock_path: &Path, lock: &File) -> io::Result<Place> {
        Ok(Place {
            ledger: Kept {
                path: ledger.to_path_buf(),
                at_start: id(&fs::metadata(ledger)?),
            },
            lock: Kept {
                path: lock_path.to_path_buf(),
                at_start: id(&lock.metadata()?),
            },
        })
    }

    /// Opens the ledger with `open`, which may read nothing by the connection; an error when the
    /// ledger was moved before or meanwhile. A file that was opened is known by itself, not by its
    /// path, and SQLite looks at what is beside it only when the connection is used.
    pub(super) fn open(
        &self,
        open: impl FnOnce(&Path) -> rusqlite::Result<Connection>,
    ) -> Result<Connection, CoreError> {
        self.ledger.check()?;
        let opened = open(&self.ledger.path);
        self.ledger.check()?;
        opened.map_err(ledger_error)
    }

    /// Stops when the ledger or its lock file was moved.
    pub(super) fn check(&self) -> Result<(), CoreError> {
        self.ledger.check()?;
        self.lock.check()
    }
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;
    use rusqlite::OpenFlags;

    /// The place of a ledger in a test, with a new lock file.
    pub fn of(ledger: &Path) -> Place {
        let lock = ledger.with_extension("lock");
        Place::new(ledger, &lock, &File::create(&lock).unwrap()).unwrap()
    }

    #[test]
    fn a_ledger_that_is_moved_while_it_is_opened_loses_nothing() {
        let dir = std::env::temp_dir().join(format!("tabc-core-opened-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let [path, kept, other, wal] =
            ["tabus.db", "kept.db", "other.db", "tabus.db-wal"].map(|name| dir.join(name));
        let first = Connection::open(&path).unwrap();
        first
            .execute_batch(
                "PRAGMA journal_mode = WAL; CREATE TABLE t (a); INSERT INTO t VALUES (1);",
            )
            .unwrap();
        Connection::open(&other)
            .and_then(|con| con.execute_batch("CREATE TABLE u (a);"))
            .unwrap();
        let (left, put) = (fs::read(&wal).unwrap(), fs::read(&other).unwrap());
        assert!(!left.is_empty());

        let opened = of(&path).open(|at| {
            fs::rename(at, &kept).unwrap();
            fs::rename(&other, at).unwrap();
            Connection::open(at)
        });
        assert!(matches!(opened, Err(CoreError::LedgerMoved(_))));
        drop(opened);
        assert!(fs::read(&wal).unwrap() == left && fs::read(&path).unwrap() == put);

        let place = of(&path);
        let gone = place.open(|at| {
            fs::remove_file(at).unwrap();
            Connection::open_with_flags(at, OpenFlags::SQLITE_OPEN_READ_ONLY)
        });
        assert!(matches!(gone, Err(CoreError::LedgerMoved(_))));
        let again = place.open(|_| panic!("a ledger that was moved is opened"));
        assert!(matches!(again, Err(CoreError::LedgerMoved(_))));
        drop(first);
        fs::remove_dir_all(&dir).unwrap();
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
