//! A ledger that stays open from one use to the next, as long as its files stay in their places.

use crate::error::Fault;
use rusqlite::config::DbConfig;
use rusqlite::Connection;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::Duration;

/// How long a use of the ledger waits for another program that holds it.
const BUSY_WAIT: Duration = Duration::from_secs(5);

/// What SQLite adds to the name of a ledger for the files beside it.
const BESIDE: [&str; 2] = ["-wal", "-shm"];

/// The device and number of a file, when it is there.
type Id = Option<(u64, u64)>;

pub struct KeptLedger {
    path: PathBuf,
    /// The statements that make it ready, its tables among them.
    begin: &'static str,
    /// With its file and those beside it.
    open: Option<(Rc<Connection>, [Id; 3])>,
}

impl KeptLedger {
    pub fn new(path: &Path, begin: &'static str) -> KeptLedger {
        KeptLedger {
            path: path.to_path_buf(),
            begin,
            open: None,
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    fn files(&self) -> [Id; 3] {
        ["", BESIDE[0], BESIDE[1]].map(|end| {
            let mut path = self.path.clone().into_os_string();
            path.push(end);
            let file = fs::metadata(path).ok()?;
            Some((file.dev(), file.ino()))
        })
    }

    /// The ledger, which is opened and made ready when one of its files is another, or gone.
    pub fn open(&mut self) -> Result<Rc<Connection>, Fault> {
        let files = self.files();
        if let Some((con, _)) = self.open.as_ref().filter(|(_, had)| *had == files) {
            return Ok(con.clone());
        }
        self.close();
        let con = Rc::new(Connection::open(&self.path)?);
        con.busy_timeout(BUSY_WAIT)?;
        // The files beside the ledger stay, and other programs can open it read-only.
        con.set_db_config(DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, true)?;
        con.execute_batch(self.begin)?;
        self.open = Some((con.clone(), self.files()));
        Ok(con)
    }

    /// Has the next use open it anew.
    pub fn close(&mut self) {
        self.open = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_stays_open_until_a_file_is_another_or_it_is_closed() {
        let dir = std::env::temp_dir().join(format!("tabc-kept-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("one.db");
        let mut ledger = KeptLedger::new(
            &path,
            "PRAGMA journal_mode = WAL; CREATE TABLE IF NOT EXISTS t (n)",
        );
        let first = ledger.open().unwrap();
        assert!(Rc::ptr_eq(&first, &ledger.open().unwrap()));
        ledger.close();
        let second = ledger.open().unwrap();
        assert!(!Rc::ptr_eq(&first, &second));
        fs::rename(&path, dir.join("away.db")).unwrap();
        let third = ledger.open().unwrap();
        assert!(!Rc::ptr_eq(&second, &third) && third.table_exists(None, "t").unwrap());
        drop((first, second, third));
        for end in BESIDE {
            fs::remove_file(dir.join(format!("one.db{end}"))).unwrap();
            let kept = ledger.open().unwrap();
            kept.execute("INSERT INTO t VALUES (1)", []).unwrap();
            let other = Connection::open(&path).unwrap();
            let seen: i64 = other
                .query_row("SELECT count(*) FROM t", [], |r| r.get(0))
                .unwrap();
            assert!(
                seen > 0 && dir.join(format!("one.db{end}")).exists(),
                "{end}"
            );
        }
        fs::remove_dir_all(&dir).unwrap();
    }
}
