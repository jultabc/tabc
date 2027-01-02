//! Which state directory a thread of Codex belongs to: one file for each thread, for all state
//! directories of this user. Only the doorbell of its owner touches the queue of a thread.

use std::fs::{self, DirBuilder};
use std::io::{self, ErrorKind};
use std::os::unix::fs::DirBuilderExt;
use std::path::PathBuf;
use std::process;
use tabc_core::new_file;
use tabc_core::text::strip;

const ONLY_ITS_USER: u32 = 0o700;

pub struct Owners {
    dir: PathBuf,
    /// The state directory of this doorbell.
    own: String,
}

impl Owners {
    /// Takes the folder of the files and the state directory of this doorbell.
    pub fn new(dir: PathBuf, own: String) -> Owners {
        Owners { dir, own }
    }

    /// The owner of a thread, which is written as a UUID is.
    pub fn of(&self, thread: &str) -> io::Result<Option<String>> {
        let written = match fs::read_to_string(self.dir.join(thread)) {
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
            written => written?,
        };
        Ok(Some(strip(&written).to_string()).filter(|owner| !owner.is_empty()))
    }

    pub fn is_own(&self, thread: &str) -> io::Result<bool> {
        Ok(self.of(thread)?.as_ref() == Some(&self.own))
    }

    /// Takes a thread that has no owner; returns whether it is the thread of this doorbell.
    pub fn claim(&self, thread: &str) -> io::Result<bool> {
        if self.of(thread)?.is_none() {
            DirBuilder::new()
                .recursive(true)
                .mode(ONLY_ITS_USER)
                .create(&self.dir)?;
            new_file::make(&self.dir.join(thread), self.own.as_bytes())?;
        }
        self.is_own(thread)
    }

    /// Has a thread belong to this state directory in the place of that owner; returns whether it
    /// does. When another has it by now, nothing is changed.
    pub fn take_from(&self, thread: &str, owner: &str) -> io::Result<bool> {
        let made = self.dir.join(format!("{thread}.new-{}", process::id()));
        let _ = fs::remove_file(&made);
        new_file::make(&made, self.own.as_bytes())?;
        if self.of(thread)?.as_deref() != Some(owner) {
            fs::remove_file(&made)?;
            return self.is_own(thread);
        }
        fs::rename(&made, self.dir.join(thread))?;
        self.is_own(thread)
    }

    /// Has a thread belong to nobody.
    pub fn give_up(&self, thread: &str) -> io::Result<()> {
        fs::remove_file(self.dir.join(thread))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_first_that_claims_a_thread_owns_it() {
        let dir = std::env::temp_dir().join(format!("tabd-owners-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let [one, two] = ["/one", "/two"].map(|own| Owners::new(dir.join("in"), own.into()));
        assert_eq!(two.of("t").unwrap(), None);
        assert!(one.claim("t").unwrap() && one.claim("t").unwrap());
        assert!(!two.claim("t").unwrap() && !two.is_own("t").unwrap());
        assert_eq!(two.of("t").unwrap(), Some("/one".into()));
        fs::write(dir.join("in/u"), "/two\n").unwrap();
        assert!(two.claim("u").unwrap());
        fs::write(dir.join("in/v"), "").unwrap();
        assert!(!two.claim("v").unwrap());
        assert!(!two.take_from("t", "/three").unwrap() && one.is_own("t").unwrap());
        assert!(two.take_from("t", "/one").unwrap() && two.is_own("t").unwrap());
        assert_eq!(fs::read_dir(dir.join("in")).unwrap().count(), 3);
        two.give_up("t").unwrap();
        assert_eq!(two.of("t").unwrap(), None);
        fs::remove_dir_all(&dir).unwrap();
    }
}
