//! Folders and files opened one name at a time from an open folder, never through a link.

use std::ffi::CString;
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use tabc_core::new_file::OWNER_ONLY;
use tabc_core::system::checked;

const FOLDER: libc::c_int = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW;

/// Which file or folder it is, whatever its path says: the numbers of its device and its inode.
pub type Identity = (u64, u64);

/// An open folder.
pub struct Folder(File);

impl Folder {
    fn root() -> io::Result<Folder> {
        File::open("/").map(Folder)
    }

    /// Opens an absolute path. Returns the folder, and the identity of "/" and of every folder on
    /// the way, its own last.
    pub fn at(path: &str) -> io::Result<(Folder, Vec<Identity>)> {
        let mut folder = Folder::root()?;
        let mut chain = vec![folder.identity()?];
        for name in names(path) {
            folder = folder.folder(name)?;
            chain.push(folder.identity()?);
        }
        Ok((folder, chain))
    }

    pub fn folder(&self, name: &str) -> io::Result<Folder> {
        self.open(name, FOLDER).map(Folder)
    }

    /// Opens a file for reading. A pipe or a device does not make it wait.
    pub fn file(&self, name: &str) -> io::Result<File> {
        self.open(name, libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK)
    }

    /// Makes a file that is not there yet, for writing.
    pub fn new_file(&self, name: &str) -> io::Result<File> {
        let flags = libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW;
        self.open(name, flags)
    }

    /// Gives a file of this folder a second name in it; fails when the name is taken.
    pub fn link(&self, from: &str, to: &str) -> io::Result<()> {
        let (fd, from, to) = (self.0.as_raw_fd(), text(from)?, text(to)?);
        // SAFETY: both texts end with a zero and live until the call returns.
        checked(unsafe { libc::linkat(fd, from.as_ptr(), fd, to.as_ptr(), 0) }).map(drop)
    }

    pub fn remove(&self, name: &str) -> io::Result<()> {
        let name = text(name)?;
        // SAFETY: the text ends with a zero and lives until the call returns.
        checked(unsafe { libc::unlinkat(self.0.as_raw_fd(), name.as_ptr(), 0) }).map(drop)
    }

    fn identity(&self) -> io::Result<Identity> {
        self.0.metadata().map(|info| (info.dev(), info.ino()))
    }

    fn open(&self, name: &str, flags: libc::c_int) -> io::Result<File> {
        let name = text(name)?;
        let flags = flags | libc::O_CLOEXEC;
        // SAFETY: the text ends with a zero and lives until the call returns; the descriptor is
        // new and owned by nothing else.
        unsafe {
            let fd = libc::openat(self.0.as_raw_fd(), name.as_ptr(), flags, OWNER_ONLY);
            checked(fd).map(|fd| File::from(OwnedFd::from_raw_fd(fd)))
        }
    }
}

/// The names in a path.
pub fn names(path: &str) -> impl DoubleEndedIterator<Item = &str> {
    path.split('/').filter(|name| !name.is_empty())
}

/// Takes a path without links. Returns the identity of "/" and of every part of it that is there,
/// and whether all of it is.
pub fn chain_of(path: &Path) -> io::Result<(Vec<Identity>, bool)> {
    let mut parts: Vec<&Path> = path.ancestors().collect();
    parts.reverse();
    let mut chain = Vec::new();
    for part in parts {
        match std::fs::metadata(part) {
            Ok(info) => chain.push((info.dev(), info.ino())),
            Err(e) if is_missing(&e) => return Ok((chain, false)),
            Err(e) => return Err(e),
        }
    }
    Ok((chain, true))
}

fn is_missing(e: &io::Error) -> bool {
    [Some(libc::ENOENT), Some(libc::ENOTDIR)].contains(&e.raw_os_error())
}

fn text(name: &str) -> io::Result<CString> {
    CString::new(name).map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))
}
