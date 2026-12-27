//! The Codex thread this command runs in, for a route through the queue of Codex.
//!
//! The environment names the thread. It counts only when the first ancestor in another session is
//! a server of Codex: the managed one of the standalone product, or the one inside the desktop app.

use crate::message_id::canonical;
use crate::process::{self, Processes, Row, Way};
use std::env;
use std::ffi::{CStr, OsStr, OsString};
use std::mem::MaybeUninit;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::ptr::null_mut;

pub const ADAPTER: &str = "codex-queue";
const THREAD: &str = "CODEX_THREAD_ID";
const NAME: &str = "codex";

/// The files of the desktop app: its server, its own, and those of its helper, which lies in a
/// folder named by a version.
const DESKTOP_SERVER: &str =
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex";
const DESKTOP_APP: &str = "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT";
const DESKTOP_HELPERS: &str =
    "/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/Versions";
const DESKTOP_HELPER: &str = "Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)";

/// Where the standalone product lies below the home of its user, and its file below a version.
const STANDALONE: &str = ".codex/packages/standalone/releases";
const STANDALONE_FILE: &str = "bin/codex";

const SERVER: &str = "app-server";
const MANAGED: [&str; 5] = [
    SERVER,
    "--listen",
    "unix://",
    "--analytics-default-enabled",
    "--managed-daemon",
];

/// The thread this command runs in; `None` when that cannot be shown.
pub fn current(processes: &impl Processes) -> Option<String> {
    let thread = env::var(THREAD).ok()?;
    let is_canonical = canonical(&thread).as_ref() == Some(&thread);
    let pid = std::process::id() as i32;
    let session = processes.session(pid)?;
    (is_canonical && is_in_codex(processes, pid, session)).then_some(thread)
}

/// Whether, from a process on, the first one that is not in this session is a server of Codex.
pub fn is_in_codex(processes: &impl Processes, pid: i32, session: i32) -> bool {
    in_codex(processes, pid, session, home).is_some()
}

fn in_codex(
    processes: &impl Processes,
    start: i32,
    session: i32,
    home: impl FnOnce() -> Option<PathBuf>,
) -> Option<()> {
    let (mut way, mut pid) = (Way::default(), start);
    while way.goes_to(pid) {
        let found = Found::of(processes, pid)?;
        if found.row.user != process::user() {
            return None;
        }
        if processes.session(pid)? != session {
            let is_server = match found.file.as_deref()? == Path::new(DESKTOP_SERVER) {
                true => is_desktop(processes, &found),
                false => is_managed(&found, &home()?),
            };
            return (is_server && found.is_still(processes)).then_some(());
        }
        pid = found.row.parent;
    }
    None
}

/// What was seen of one process.
#[derive(PartialEq)]
struct Found {
    pid: i32,
    row: Row,
    arguments: Vec<OsString>,
    file: Option<PathBuf>,
}

impl Found {
    fn of(processes: &impl Processes, pid: i32) -> Option<Found> {
        Some(Found {
            pid,
            row: processes.row(pid)?,
            arguments: processes.arguments(pid)?,
            file: processes.executable(pid),
        })
    }

    fn is_still(&self, processes: &impl Processes) -> bool {
        Found::of(processes, self.pid).as_ref() == Some(self)
    }

    /// Its arguments after its name, when it is called codex.
    fn told(&self) -> Option<Vec<&OsStr>> {
        let (name, told) = self.arguments.split_first()?;
        let name = name.as_bytes().rsplit(|b| *b == b'/').next()?;
        (name == NAME.as_bytes()).then(|| told.iter().map(OsString::as_os_str).collect())
    }
}

/// The managed server: its own group, no terminal, a released file and the arguments it is
/// started with.
fn is_managed(found: &Found, home: &Path) -> bool {
    let releases = home.join(STANDALONE);
    let is_released = |file: &Path| is_versioned(file, &releases, STANDALONE_FILE);
    found.file.as_deref().is_some_and(is_released)
        && found.row.group == found.pid
        && found.row.terminal.is_none()
        && found.told().is_some_and(|told| told == MANAGED)
}

/// The server of the desktop app: started by its helper, which was started by the app itself.
fn is_desktop(processes: &impl Processes, server: &Found) -> bool {
    let above = |found: &Found| Found::of(processes, found.row.parent);
    let Some(helper) = above(server) else {
        return false;
    };
    let Some(app) = above(&helper) else {
        return false;
    };
    let is_helper = |file: &Path| is_versioned(file, Path::new(DESKTOP_HELPERS), DESKTOP_HELPER);
    is_app_server(server)
        && helper.file.as_deref().is_some_and(is_helper)
        && app.file.as_deref() == Some(Path::new(DESKTOP_APP))
        && app.row.parent == 1
        && [server, &helper, &app]
            .iter()
            .all(|found| found.row.user == server.row.user && found.row.terminal.is_none())
        && helper.is_still(processes)
        && app.is_still(processes)
}

/// Whether it was told to be a server, after settings alone.
fn is_app_server(found: &Found) -> bool {
    let Some(told) = found.told() else {
        return false;
    };
    let mut told = told.into_iter();
    while let Some(word) = told.next() {
        if word != "-c" {
            return word == SERVER;
        }
        if told.next().is_none_or(OsStr::is_empty) {
            return false;
        }
    }
    false
}

/// Whether a path is `file` in a folder of `folder` that is named by a version.
fn is_versioned(path: &Path, folder: &Path, file: &str) -> bool {
    let Ok(below) = path.strip_prefix(folder) else {
        return false;
    };
    let mut parts = below.iter();
    let version = parts.next().unwrap_or_default().as_bytes();
    let is_version = version.first().is_some_and(u8::is_ascii_digit)
        && version
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || b".+_-".contains(b));
    is_version && parts.as_path() == Path::new(file)
}

/// The home of this user as the system has it, whatever the environment says.
fn home() -> Option<PathBuf> {
    const ROOM: usize = 16_384;
    let mut entry = MaybeUninit::<libc::passwd>::uninit();
    let mut room = [0u8; ROOM];
    let mut found = null_mut();
    // SAFETY: every pointer leads to a value that lives until the end of the function, and the
    // room has as many bytes as is said. The entry is read only when it was found.
    unsafe {
        libc::getpwuid_r(
            process::user(),
            entry.as_mut_ptr(),
            room.as_mut_ptr().cast(),
            room.len(),
            &mut found,
        );
        let entry = found.as_ref()?;
        let home = CStr::from_ptr(entry.pw_dir).to_bytes();
        Some(OsStr::from_bytes(home).into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process::made_up::{MadeUp, Replaced};

    const HELPER: &str = "/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/Versions/159.0.1/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)";
    const MANAGED_FILE: &str = "/people/u/.codex/packages/standalone/releases/0.180.0-x/bin/codex";

    const APP: i32 = 10;
    const HELP: i32 = 11;
    const SERVE: i32 = 12;
    const SHELL: i32 = 20;
    const OWN: i32 = 21;

    /// A command below a shell of its own session, below the server of the desktop app.
    fn desktop() -> MadeUp {
        let mut all = MadeUp::default();
        all.add(APP, 1, APP, &[DESKTOP_APP]);
        all.add(HELP, APP, APP, &[HELPER, "--type=utility"]);
        all.add(
            SERVE,
            HELP,
            APP,
            &[DESKTOP_SERVER, "-c", "a=b", "app-server", "--x"],
        );
        all.add(SHELL, SERVE, SHELL, &["/bin/zsh"]);
        all.add(OWN, SHELL, SHELL, &["/bin/tabc"]);
        all
    }

    fn managed() -> MadeUp {
        let mut all = MadeUp::default();
        let command: Vec<&str> = [MANAGED_FILE].into_iter().chain(MANAGED).collect();
        all.add(SERVE, 1, SERVE, &command);
        all.add(OWN, SERVE, OWN, &["/bin/tabc"]);
        all
    }

    fn is_in(all: &impl Processes) -> bool {
        in_codex(all, OWN, all.session(OWN).unwrap(), || {
            Some("/people/u".into())
        })
        .is_some()
    }

    /// Whether it still counts after a change.
    fn after(mut all: MadeUp, change: fn(&mut MadeUp)) -> bool {
        change(&mut all);
        is_in(&all)
    }

    #[test]
    fn a_command_of_the_desktop_app_is_in_codex() {
        assert!(is_in(&desktop()));
        let changes: &[fn(&mut MadeUp)] = &[
            |all| all.one(APP).row.parent = 2,
            |all| all.one(APP).executable = Some("/tmp/ChatGPT".into()),
            |all| all.one(APP).row.user += 1,
            |all| all.one(APP).row.terminal = Some("ttys001".into()),
            |all| all.one(HELP).executable = Some(HELPER.replace("159", "x").into()),
            |all| all.one(HELP).executable = Some(HELPER.replace("159.0.1", "159/0").into()),
            |all| all.one(HELP).executable = None,
            |all| all.one(HELP).row.terminal = Some("ttys001".into()),
            |all| all.one(SERVE).row.terminal = Some("ttys001".into()),
            |all| all.one(SERVE).row.user += 1,
            |all| all.one(SERVE).executable = Some("/tmp/codex".into()),
            |all| all.one(SERVE).arguments[0] = "zsh".into(),
            |all| all.one(SERVE).arguments[2] = "".into(),
            |all| all.one(SERVE).arguments[3] = "exec".into(),
            |all| all.one(SERVE).arguments.truncate(3),
            |all| all.one(SHELL).row.user += 1,
            |all| all.one(SHELL).row.parent = OWN,
            |all| drop(all.0.remove(&HELP)),
        ];
        for (n, change) in changes.iter().enumerate() {
            assert!(!after(desktop(), *change), "change {n}");
        }
    }

    #[test]
    fn a_command_of_the_managed_server_is_in_codex() {
        assert!(is_in(&managed()));
        let changes: &[fn(&mut MadeUp)] = &[
            |all| all.one(SERVE).row.group = 5,
            |all| all.one(SERVE).row.terminal = Some("ttys001".into()),
            |all| all.one(SERVE).arguments.push("--more".into()),
            |all| all.one(SERVE).arguments.truncate(2),
            |all| all.one(SERVE).executable = Some("/people/u/codex".into()),
            |all| all.one(SERVE).executable = Some(MANAGED_FILE.replace("/0.", "/v0.").into()),
            |all| all.one(SERVE).executable = Some(MANAGED_FILE.replace("/bin/", "/").into()),
            |all| all.one(SERVE).executable = None,
            |all| all.one(SERVE).session = OWN,
        ];
        for (n, change) in changes.iter().enumerate() {
            assert!(!after(managed(), *change), "change {n}");
        }
    }

    #[test]
    fn a_server_that_is_replaced_meanwhile_does_not_count() {
        for all in [desktop(), managed()] {
            let after = |change: fn(&mut MadeUp)| {
                let mut later = all.clone();
                change(&mut later);
                is_in(&Replaced::new(all.clone(), SERVE, later))
            };
            assert!(after(|_| {}));
            assert!(!after(|all| all.one(SERVE).arguments.push("x".into())));
            assert!(!after(|all| drop(all.0.remove(&SERVE))));
        }
    }

    #[test]
    fn this_user_has_a_home() {
        assert!(home().is_some_and(|home| home.is_dir()));
    }
}
