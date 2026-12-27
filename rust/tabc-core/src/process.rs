//! What the operating system says of a process: who runs it, from where, on which terminal.

use std::collections::HashSet;
use std::ffi::OsString;
use std::path::PathBuf;

/// One line of the process table.
#[derive(Clone, Debug, PartialEq)]
pub struct Row {
    pub user: u32,
    pub parent: i32,
    pub group: i32,
    /// The process group in the foreground of its terminal.
    pub foreground: i32,
    /// Its controlling terminal without "/dev/"; `None` when it has none.
    pub terminal: Option<String>,
}

/// Arguments of more bytes are not read.
const MAX_ARGUMENT_BYTES: usize = 1_024 * 1_024;

/// How many ancestors of a process are looked at.
const MOST_ANCESTORS: usize = 64;

/// The way from a process up through its ancestors.
#[derive(Default)]
pub struct Way(HashSet<i32>);

impl Way {
    /// Whether to look at this process: not the first one of the machine, one that was not looked
    /// at before, and not one too many.
    pub fn goes_to(&mut self, pid: i32) -> bool {
        pid > 1 && self.0.len() < MOST_ANCESTORS && self.0.insert(pid)
    }
}

/// How a terminal that is none is written.
const NO_TERMINAL: [&str; 4] = ["", "?", "??", "-"];

/// Takes the name of a terminal, with or without "/dev/"; returns it without, or `None` for a word
/// that stands for no terminal.
pub fn terminal(name: &str) -> Option<String> {
    let name = name.trim();
    let name = name.strip_prefix("/dev/").unwrap_or(name);
    (!NO_TERMINAL.contains(&name)).then(|| name.to_string())
}

/// The processes of a machine. `None` is what cannot be shown to be so.
pub trait Processes {
    fn row(&self, pid: i32) -> Option<Row>;
    /// The arguments it was started with, its name first; never none.
    fn arguments(&self, pid: i32) -> Option<Vec<OsString>>;
    /// The file it runs, without links in its path.
    fn executable(&self, pid: i32) -> Option<PathBuf>;
    fn session(&self, pid: i32) -> Option<i32>;
    /// The file its standard input is.
    fn input(&self, pid: i32) -> Option<PathBuf>;
}

/// The processes of this machine.
pub struct Here;

impl Processes for Here {
    fn row(&self, pid: i32) -> Option<Row> {
        system::row(pid)
    }

    fn arguments(&self, pid: i32) -> Option<Vec<OsString>> {
        system::arguments(pid).filter(|args| !args.is_empty())
    }

    fn executable(&self, pid: i32) -> Option<PathBuf> {
        system::executable(pid)
    }

    fn session(&self, pid: i32) -> Option<i32> {
        // SAFETY: getsid takes a number and changes nothing.
        match unsafe { libc::getsid(pid) } {
            -1 => None,
            session => Some(session),
        }
    }

    fn input(&self, pid: i32) -> Option<PathBuf> {
        system::input(pid)
    }
}

/// The user this process runs for.
pub fn user() -> u32 {
    // SAFETY: getuid takes nothing and cannot fail.
    unsafe { libc::getuid() }
}

mod ps {
    use super::{terminal, Row};
    use crate::program::run;
    use std::time::Duration;

    const LIMIT: Duration = Duration::from_secs(1);

    /// The row of a process as `ps` prints it.
    pub fn row(pid: i32) -> Option<Row> {
        let fields = "uid=,ppid=,pgid=,tpgid=,tty=";
        let ended = run("ps", &["-p", &pid.to_string(), "-o", fields], LIMIT).ok()?;
        let printed = String::from_utf8(ended.out).ok()?;
        let fields: Vec<&str> = printed.split_whitespace().collect();
        let [user, parent, group, foreground, tty] = fields[..] else {
            return None;
        };
        ended.status.success().then_some(Row {
            // `ps` prints the highest numbers as negative ones.
            user: user.parse::<i64>().ok()? as u32,
            parent: parent.parse().ok()?,
            group: group.parse().ok()?,
            foreground: foreground.parse().ok()?,
            terminal: terminal(tty),
        })
    }
}

#[cfg(target_os = "macos")]
mod system {
    use super::{ps, terminal, Row, MAX_ARGUMENT_BYTES};
    use crate::paths::without_links;
    use crate::program::run;
    use std::ffi::{CStr, OsStr, OsString};
    use std::mem::{size_of, zeroed};
    use std::os::unix::ffi::{OsStrExt, OsStringExt};
    use std::path::{Path, PathBuf};
    use std::ptr::null_mut;
    use std::time::Duration;

    /// A device number that stands for no terminal.
    const NO_DEVICE: u32 = u32::MAX;
    const MAX_PATH_BYTES: usize = 4_096;
    const MAX_ARGUMENTS: i32 = 4_096;

    const LSOF: &str = "/usr/sbin/lsof";
    const LSOF_LIMIT: Duration = Duration::from_secs(1);

    /// From the system itself; from `ps` for a process of which it says nothing.
    pub fn row(pid: i32) -> Option<Row> {
        let whole = size_of::<libc::proc_bsdinfo>() as i32;
        // SAFETY: every field is a number or an array of numbers, for which zero is a value.
        let mut info: libc::proc_bsdinfo = unsafe { zeroed() };
        let to = (&raw mut info).cast();
        // SAFETY: `to` leads to `whole` bytes that live until the call returns.
        let got = unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 0, to, whole) };
        if got <= 0 {
            return ps::row(pid);
        }
        if got != whole || info.pbi_pid != pid as u32 {
            return None;
        }
        let terminal = match info.e_tdev {
            NO_DEVICE => None,
            device => terminal(&device_name(device)?),
        };
        Some(Row {
            user: info.pbi_uid,
            parent: info.pbi_ppid as i32,
            group: info.pbi_pgid as i32,
            foreground: info.e_tpgid as i32,
            terminal,
        })
    }

    fn device_name(device: u32) -> Option<String> {
        // SAFETY: the text devname returns ends with a zero; it is copied before another call of
        // this thread can change it.
        unsafe {
            let name = libc::devname(device as libc::dev_t, libc::S_IFCHR);
            (!name.is_null()).then(|| CStr::from_ptr(name).to_string_lossy().into_owned())
        }
    }

    pub fn arguments(pid: i32) -> Option<Vec<OsString>> {
        let mut size = 0;
        let query = |to: *mut libc::c_void, size: &mut usize| {
            let mut name = [libc::CTL_KERN, libc::KERN_PROCARGS2, pid];
            let parts = name.len() as u32;
            // SAFETY: `to` is null or leads to `size` bytes that live until the call returns.
            unsafe { libc::sysctl(name.as_mut_ptr(), parts, to, size, null_mut(), 0) == 0 }
        };
        if pid <= 0 || !query(null_mut(), &mut size) || !(1..=MAX_ARGUMENT_BYTES).contains(&size) {
            return None;
        }
        let mut raw = vec![0; size];
        if !query(raw.as_mut_ptr().cast(), &mut size) {
            return None;
        }
        listed(raw.get(..size)?)
    }

    /// Takes what the system keeps of the start of a process: the number of its arguments, the
    /// path of its file, zeros, the arguments and then its environment, which is not looked at.
    pub fn listed(raw: &[u8]) -> Option<Vec<OsString>> {
        let (count, rest) = raw.split_first_chunk()?;
        let count = i32::from_ne_bytes(*count);
        if !(1..=MAX_ARGUMENTS).contains(&count) {
            return None;
        }
        let path_end = rest.iter().position(|b| *b == 0)?;
        let zeros = rest[path_end..].iter().take_while(|b| **b == 0).count();
        let mut rest = &rest[path_end + zeros..];
        let mut arguments = Vec::new();
        for _ in 0..count {
            let end = rest.iter().position(|b| *b == 0)?;
            arguments.push(OsString::from_vec(rest[..end].to_vec()));
            rest = &rest[end + 1..];
        }
        Some(arguments)
    }

    pub fn executable(pid: i32) -> Option<PathBuf> {
        let mut path = [0u8; MAX_PATH_BYTES];
        // SAFETY: the buffer has as many bytes as is said and lives until the call returns.
        let got = unsafe { libc::proc_pidpath(pid, path.as_mut_ptr().cast(), path.len() as u32) };
        let path = path.get(..usize::try_from(got).ok()?)?;
        (!path.is_empty()).then(|| without_links(Path::new(OsStr::from_bytes(path))))
    }

    pub fn input(pid: i32) -> Option<PathBuf> {
        let args = ["-a", "-p", &pid.to_string(), "-d", "0", "-Fn"];
        let ended = run(LSOF, &args, LSOF_LIMIT).ok()?;
        let mut names = ended
            .out
            .split(|b| *b == b'\n')
            .filter_map(|l| l.strip_prefix(b"n"));
        match (ended.status.success(), names.next(), names.next()) {
            (true, Some(name), None) => Some(OsStr::from_bytes(name).into()),
            _ => None,
        }
    }
}

#[cfg(target_os = "linux")]
mod system {
    pub use super::ps::row;
    use super::MAX_ARGUMENT_BYTES;
    use crate::paths::without_links;
    use std::ffi::OsString;
    use std::fs::{self, File};
    use std::io::Read;
    use std::os::unix::ffi::OsStringExt;
    use std::path::PathBuf;

    pub fn arguments(pid: i32) -> Option<Vec<OsString>> {
        let mut raw = Vec::new();
        let file = File::open(format!("/proc/{pid}/cmdline")).ok()?;
        file.take(MAX_ARGUMENT_BYTES as u64 + 1)
            .read_to_end(&mut raw)
            .ok()?;
        if raw.len() > MAX_ARGUMENT_BYTES {
            return None;
        }
        let arguments = raw.strip_suffix(b"\0")?.split(|b| *b == 0);
        Some(arguments.map(|a| OsString::from_vec(a.to_vec())).collect())
    }

    fn behind(pid: i32, name: &str) -> Option<PathBuf> {
        let link = fs::read_link(format!("/proc/{pid}/{name}")).ok()?;
        Some(without_links(&link))
    }

    pub fn executable(pid: i32) -> Option<PathBuf> {
        behind(pid, "exe")
    }

    pub fn input(pid: i32) -> Option<PathBuf> {
        behind(pid, "fd/0")
    }
}

/// Processes made up for a test.
#[cfg(test)]
pub mod made_up {
    use super::*;
    use std::cell::Cell;
    use std::collections::HashMap;

    /// Each with its session and the file its standard input is.
    #[derive(Clone, Default)]
    pub struct MadeUp(pub HashMap<i32, One>);

    #[derive(Clone)]
    pub struct One {
        pub row: Row,
        pub arguments: Vec<OsString>,
        pub executable: Option<PathBuf>,
        pub session: i32,
        pub input: PathBuf,
    }

    impl MadeUp {
        /// Adds a process of this user that leads its group, without a terminal.
        pub fn add(&mut self, pid: i32, parent: i32, session: i32, command: &[&str]) -> &mut One {
            let one = One {
                row: Row {
                    user: user(),
                    parent,
                    group: pid,
                    foreground: 0,
                    terminal: None,
                },
                arguments: command.iter().map(OsString::from).collect(),
                executable: Some(command[0].into()),
                session,
                input: "/dev/null".into(),
            };
            self.0.insert(pid, one);
            self.0.get_mut(&pid).unwrap()
        }

        pub fn one(&mut self, pid: i32) -> &mut One {
            self.0.get_mut(&pid).unwrap()
        }
    }

    /// Processes that are others from the second look at one of them on.
    pub struct Replaced {
        first: MadeUp,
        pid: i32,
        later: MadeUp,
        looks: Cell<usize>,
    }

    impl Replaced {
        pub fn new(first: MadeUp, pid: i32, later: MadeUp) -> Replaced {
            let looks = Cell::new(0);
            Replaced {
                first,
                pid,
                later,
                looks,
            }
        }

        fn now(&self) -> &MadeUp {
            match self.looks.get() > 1 {
                true => &self.later,
                false => &self.first,
            }
        }
    }

    impl Processes for Replaced {
        fn row(&self, pid: i32) -> Option<Row> {
            self.looks
                .update(|looks| looks + usize::from(pid == self.pid));
            self.now().row(pid)
        }
        fn arguments(&self, pid: i32) -> Option<Vec<OsString>> {
            self.now().arguments(pid)
        }
        fn executable(&self, pid: i32) -> Option<PathBuf> {
            self.now().executable(pid)
        }
        fn session(&self, pid: i32) -> Option<i32> {
            self.now().session(pid)
        }
        fn input(&self, pid: i32) -> Option<PathBuf> {
            self.now().input(pid)
        }
    }

    impl Processes for MadeUp {
        fn row(&self, pid: i32) -> Option<Row> {
            self.0.get(&pid).map(|one| one.row.clone())
        }
        fn arguments(&self, pid: i32) -> Option<Vec<OsString>> {
            self.0.get(&pid).map(|one| one.arguments.clone())
        }
        fn executable(&self, pid: i32) -> Option<PathBuf> {
            self.0.get(&pid)?.executable.clone()
        }
        fn session(&self, pid: i32) -> Option<i32> {
            self.0.get(&pid).map(|one| one.session)
        }
        fn input(&self, pid: i32) -> Option<PathBuf> {
            self.0.get(&pid).map(|one| one.input.clone())
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn this_process_is_known() {
        let pid = std::process::id() as i32;
        let row = Here.row(pid).unwrap();
        assert_eq!(row.user, user());
        assert_eq!(row.parent, std::os::unix::process::parent_id() as i32);
        let arguments: Vec<OsString> = std::env::args_os().collect();
        assert_eq!(Here.arguments(pid), Some(arguments));
        let file = std::env::current_exe().unwrap();
        assert_eq!(Here.executable(pid), Some(file.canonicalize().unwrap()));
        assert_eq!(Here.arguments(0), None);
    }

    #[test]
    fn a_terminal_has_a_name_without_its_folder() {
        for (name, want) in [
            ("/dev/ttys003\n", Some("ttys003")),
            ("pts/1", Some("pts/1")),
            ("??", None),
            ("-", None),
            (" ", None),
            ("/dev/", None),
        ] {
            assert_eq!(terminal(name).as_deref(), want, "{name:?}");
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn arguments_end_before_the_environment() {
        let raw = |count: i32, rest: &[u8]| [&count.to_ne_bytes(), rest].concat();
        let listed = |raw: Vec<u8>| system::listed(&raw).map(|found| found.len());
        assert_eq!(listed(raw(2, b"/bin/a\0\0\0a\0\0KEY=1\0")), Some(2));
        assert_eq!(listed(raw(1, b"/bin/a\0a")), None);
        assert_eq!(listed(raw(0, b"/bin/a\0a\0")), None);
        assert_eq!(listed(raw(1, b"/bin/a")), None);
        assert_eq!(listed(b"\x01".to_vec()), None);
    }
}
