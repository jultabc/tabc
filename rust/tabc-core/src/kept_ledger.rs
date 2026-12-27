//! A ledger that stays open from one use to the next, as long as its file stays in its place.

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

pub struct KeptLedger {
    path: PathBuf,
    /// The statements that make it ready, its tables among them.
    begin: &'static str,
    /// With the device and number of the file.
    open: Option<(Rc<Connection>, (u64, u64))>,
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

    /// The ledger, which is opened and made ready when another file is in its place, or none.
    pub fn open(&mut self) -> Result<Rc<Connection>, Fault> {
        let file = || fs::metadata(&self.path).map(|file| (file.dev(), file.ino()));
        let now = file().ok();
        let open = self.open.as_ref().filter(|(_, file)| Some(*file) == now);
        if let Some((con, _)) = open {
            return Ok(con.clone());
        }
        let con = Rc::new(Connection::open(&self.path)?);
        con.busy_timeout(BUSY_WAIT)?;
        // The files beside the ledger stay, and other programs can open it read-only.
        con.set_db_config(DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, true)?;
        con.execute_batch(self.begin)?;
        self.open = file().ok().map(|file| (con.clone(), file));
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
    fn it_stays_open_until_its_file_is_another_or_it_is_closed() {
        let dir = std::env::temp_dir().join(format!("tabc-kept-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("one.db");
        let mut ledger = KeptLedger::new(&path, "CREATE TABLE IF NOT EXISTS t (n)");
        let first = ledger.open().unwrap();
        assert!(Rc::ptr_eq(&first, &ledger.open().unwrap()));
        ledger.close();
        let second = ledger.open().unwrap();
        assert!(!Rc::ptr_eq(&first, &second));
        fs::rename(&path, dir.join("away.db")).unwrap();
        let third = ledger.open().unwrap();
        assert!(!Rc::ptr_eq(&second, &third) && third.table_exists(None, "t").unwrap());
        fs::remove_dir_all(&dir).unwrap();
    }
}
