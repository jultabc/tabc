//! The files that wake a waiting session: one for each node that asked, rewritten while it waits.

use crate::home::{MODE as DIR_MODE, OF_OTHERS};
use crate::log;
use crate::reads::status_answer;
use crate::ring;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};
use std::fs::{self, DirBuilder, File, OpenOptions, Permissions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread;
use std::time::{Duration, Instant};
use tabc_core::canonical::{hex, hex_sha256};
use tabc_core::error::CoreError;
use tabc_core::states::UNOPENED;

/// The rules of the line in a file.
const VERSION: &str = "v4";

/// The directory below the state directory that holds one directory for each port.
const DIR_NAME: &str = "wake";
const FILE_MODE: u32 = 0o600;

/// How many characters of the hash of a node name its file has.
const NAME_CHARS: usize = 32;

/// Random bytes in the mark of one start of the server, and in the name of a new file.
const BOOT_BYTES: usize = 8;
const TMP_BYTES: usize = 4;

/// How often every file is written, and how long after a request its node is written.
const EVERY: Duration = Duration::from_secs(2);
const KEPT: Duration = Duration::from_secs(600);

const RANDOM: &str = "/dev/urandom";

/// Counts the mail of a node: takes the ledger and the node, returns its `/status` answer.
type Count = fn(&Path, &str) -> Result<Value, CoreError>;

/// `seq`: how often the node was counted since the server started. `until`: when its file is no
/// longer written.
struct Waiting {
    seq: u64,
    until: Instant,
}

/// Writes the files of one server. `owner`: the user id of this process.
pub struct Wake {
    ledger: PathBuf,
    wake_dir: PathBuf,
    port_dir: PathBuf,
    shown_dir: String,
    boot: String,
    owner: u32,
    count: Count,
    nodes: Mutex<HashMap<String, Waiting>>,
}

/// What one count gave. `lean`: what the file says, or why it was not written.
struct Counted {
    status: Value,
    lean: Result<Value, String>,
}

impl Wake {
    /// Takes the state directory, the port and the ledger of the server.
    pub fn new(state_dir: &Path, port: u16, ledger: &Path) -> io::Result<Wake> {
        let wake_dir = state_dir.join(DIR_NAME);
        Ok(Wake {
            ledger: ledger.to_path_buf(),
            port_dir: wake_dir.join(port.to_string()),
            shown_dir: format!("{DIR_NAME}/{port}"),
            wake_dir,
            boot: random_hex(BOOT_BYTES)?,
            owner: owner_of_new_files(state_dir)?,
            count: status_answer,
            nodes: Mutex::new(HashMap::new()),
        })
    }

    /// Writes every waiting node's file again and again, in a thread of its own.
    pub fn start(self: &Arc<Self>) -> io::Result<()> {
        let wake = Arc::clone(self);
        thread::Builder::new()
            .name("wake".to_string())
            .spawn(move || loop {
                wake.round(Instant::now());
                thread::sleep(EVERY);
            })?;
        Ok(())
    }

    /// The nodes, also when a thread failed while it held them.
    fn nodes(&self) -> MutexGuard<'_, HashMap<String, Waiting>> {
        self.nodes.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Notes that a node waits, counts its mail and writes its file; returns the `/status` answer
    /// of that count, with `lean` when the file was written.
    pub fn status(&self, node: &str, now: Instant) -> Result<Value, CoreError> {
        let mut nodes = self.nodes();
        let until = now + KEPT;
        let waiting = nodes
            .entry(node.to_string())
            .or_insert(Waiting { seq: 0, until });
        waiting.until = until;
        let Counted { mut status, lean } = self.record(node, waiting)?;
        drop(nodes);
        match lean {
            Ok(lean) => status["lean"] = lean,
            Err(why) => log::line(format_args!("wake marker skipped: {why}")),
        }
        Ok(status)
    }

    /// Counts and writes every node that still waits, each under a lock of its own. Those not
    /// written are logged together.
    fn round(&self, now: Instant) {
        let waiting: Vec<String> = {
            let nodes = self.nodes();
            let live = nodes.iter().filter(|(_, waiting)| waiting.until > now);
            live.map(|(node, _)| node.clone()).collect()
        };
        let mut skipped: BTreeMap<String, usize> = BTreeMap::new();
        for node in waiting {
            let recorded = catch_unwind(AssertUnwindSafe(|| {
                let mut nodes = self.nodes();
                match nodes.get_mut(&node) {
                    Some(waiting) => match self.record(&node, waiting) {
                        Ok(counted) => counted.lean.err(),
                        Err(e) => Some(format!("count failed ({e})")),
                    },
                    None => None,
                }
            }));
            if let Some(why) = recorded.unwrap_or_else(|_| Some("count failed".to_string())) {
                *skipped.entry(why).or_default() += 1;
            }
        }
        if !skipped.is_empty() {
            let reasons: Vec<String> = skipped
                .iter()
                .map(|(why, count)| format!("{why}: {count} node(s)"))
                .collect();
            log::line(format_args!("wake marker round: {}", reasons.join(", ")));
        }
    }

    /// Counts the mail of a node once and writes its file from that count.
    fn record(&self, node: &str, waiting: &mut Waiting) -> Result<Counted, CoreError> {
        let status = (self.count)(&self.ledger, node)?;
        waiting.seq += 1;
        let unread: i64 = UNOPENED
            .iter()
            .filter_map(|state| status["by_state"][state].as_i64())
            .sum();
        let ring = ring::in_one_line(status["ring"].as_str(), unread);
        let line = format!("{VERSION} {} {} {unread} {ring}\n", self.boot, waiting.seq);
        let lean = self
            .write(node, &line)
            .map(|()| json!({"boot": self.boot, "seq": waiting.seq, "unread": unread}));
        Ok(Counted { status, lean })
    }

    /// Replaces the file of a node by one that holds this line.
    fn write(&self, node: &str, line: &str) -> Result<(), String> {
        for dir in [&self.wake_dir, &self.port_dir] {
            if !matches!(self.is_own_dir(dir), Ok(true)) {
                return Err(format!(
                    "{} is not a plain directory of this user",
                    self.shown_dir
                ));
            }
        }
        let name = &hex_sha256(node)[..NAME_CHARS];
        random_hex(TMP_BYTES)
            .and_then(|random| {
                let new = self.port_dir.join(format!("{name}.{random}.tmp"));
                replace(&new, &self.port_dir.join(name), line)
            })
            .map_err(|e| format!("write failed ({})", e.kind()))
    }

    /// Makes a directory when it is missing, and closes it to others; false when it is no
    /// directory, or another user's.
    fn is_own_dir(&self, dir: &Path) -> io::Result<bool> {
        match DirBuilder::new().mode(DIR_MODE).create(dir) {
            Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e),
            _ => {}
        }
        let seen = fs::symlink_metadata(dir)?;
        if !seen.is_dir() || seen.uid() != self.owner {
            return Ok(false);
        }
        if seen.mode() & OF_OTHERS != 0 {
            fs::set_permissions(dir, Permissions::from_mode(DIR_MODE))?;
        }
        Ok(true)
    }
}

/// Makes a new file that only its owner may read; an error when the name is taken.
fn new_file(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(FILE_MODE)
        .open(path)
}

/// Writes a whole new file and gives it the name of `target`. When that fails, the new file is
/// removed; a file that was there before is left as it is.
fn replace(new: &Path, target: &Path, text: &str) -> io::Result<()> {
    let mut file = new_file(new)?;
    let done = file
        .write_all(text.as_bytes())
        .and_then(|()| fs::rename(new, target));
    if done.is_err() {
        let _ = fs::remove_file(new);
    }
    done
}

/// The user id that a file made in this directory gets.
fn owner_of_new_files(dir: &Path) -> io::Result<u32> {
    let path = dir.join(format!("{DIR_NAME}.{}.tmp", random_hex(TMP_BYTES)?));
    let owner = new_file(&path)?.metadata().map(|made| made.uid());
    fs::remove_file(&path)?;
    owner
}

/// So many random bytes, in lowercase hexadecimal.
fn random_hex(size: usize) -> io::Result<String> {
    let mut bytes = vec![0; size];
    File::open(RANDOM)?.read_exact(&mut bytes)?;
    Ok(hex(&bytes))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tabc_core::states::UNREAD;

    fn counted(_: &Path, node: &str) -> Result<Value, CoreError> {
        match node {
            "panics" => panic!("a count that fails"),
            "unreadable" => Err(CoreError::LedgerBusy("held".to_string())),
            _ => Ok(
                json!({"by_state": {(UNREAD[0]): 2, (UNREAD[1]): 1, (UNREAD[2]): 5}, "ring": "x"}),
            ),
        }
    }

    /// Runs a test on the files of a server with its own state directory.
    fn with_wake(name: &str, test: impl FnOnce(Wake, &Path)) {
        let dir = std::env::temp_dir().join(format!("tabd-wake-{name}-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let mut wake = Wake::new(&dir, 1, &dir).unwrap();
        wake.count = counted;
        test(wake, &dir);
        fs::remove_dir_all(&dir).unwrap();
    }

    fn line_of(wake: &Wake, node: &str) -> String {
        fs::read_to_string(wake.port_dir.join(&hex_sha256(node)[..NAME_CHARS])).unwrap()
    }

    #[test]
    fn a_node_is_written_for_a_while_after_it_asked() {
        with_wake("while", |wake, dir| {
            assert_eq!(fs::read_dir(dir).unwrap().count(), 0, "a file is left");
            let start = Instant::now();
            let status = wake.status("a", start).unwrap();
            assert_eq!(
                (&status["lean"]["seq"], &status["lean"]["unread"]),
                (&json!(1), &json!(3))
            );
            wake.round(start + KEPT - Duration::from_millis(1));
            assert_eq!(line_of(&wake, "a"), format!("v4 {} 2 3 x\n", wake.boot));
            wake.round(start + KEPT);
            assert!(line_of(&wake, "a").contains(" 2 3 x"));
            let again = wake.status("a", start + KEPT).unwrap();
            assert_eq!(again["lean"]["seq"], 3);
        });
    }

    #[test]
    fn a_count_that_fails_stops_no_other_node() {
        with_wake("fails", |wake, _| {
            let now = Instant::now();
            for node in ["panics", "unreadable"] {
                let asked = catch_unwind(AssertUnwindSafe(|| wake.status(node, now).is_err()));
                assert!(asked.unwrap_or(true), "{node}");
            }
            wake.status("a", now).unwrap();
            wake.round(now);
            wake.round(now);
            assert!(line_of(&wake, "a").contains(" 3 3 x"));
            let nodes = wake.nodes();
            assert_eq!((nodes["panics"].seq, nodes["unreadable"].seq), (0, 0));
        });
    }

    #[test]
    fn only_a_file_it_made_is_removed_when_a_write_fails() {
        with_wake("replace", |_, dir| {
            let (new, target) = (dir.join("new.tmp"), dir.join("target"));
            fs::write(&new, "another's").unwrap();
            let taken = replace(&new, &target, "line").unwrap_err();
            assert_eq!(taken.kind(), io::ErrorKind::AlreadyExists);
            assert_eq!(fs::read_to_string(&new).unwrap(), "another's");
            assert!(!target.exists());

            fs::remove_file(&new).unwrap();
            fs::create_dir(&target).unwrap();
            assert!(replace(&new, &target, "line").is_err());
            assert!(!new.exists() && target.is_dir());
        });
    }

    #[test]
    fn nothing_is_made_in_a_directory_of_another_user() {
        with_wake("owner", |mut wake, dir| {
            fs::create_dir(dir.join(DIR_NAME)).unwrap();
            wake.owner += 1;
            let status = wake.status("a", Instant::now()).unwrap();
            assert!(status.get("lean").is_none());
            assert_eq!(fs::read_dir(dir.join(DIR_NAME)).unwrap().count(), 0);
            assert_eq!(wake.nodes()["a"].seq, 1);
        });
    }
}
