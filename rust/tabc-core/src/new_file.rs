//! Making a file that is whole from the moment it has its name.

use crate::random::hexadecimal;
use std::fs::{self, OpenOptions};
use std::io::{self, ErrorKind, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

/// Only its owner reads and writes it.
pub const OWNER_ONLY: u32 = 0o600;
const RANDOM_BYTES: usize = 8;

/// Makes the file with these bytes. When the name is taken nothing is changed, and that is no
/// error: of two programs that make one file, both find the bytes of the first.
pub fn make(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let folder = path.parent().unwrap_or(Path::new("/"));
    let made = folder.join(format!(".tabc-new-{}", hexadecimal::<RANDOM_BYTES>()?));
    let written = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(OWNER_ONLY)
        .open(&made)
        .and_then(|mut file| file.write_all(bytes).and_then(|()| file.sync_all()));
    let named = written.and_then(|()| match fs::hard_link(&made, path) {
        Err(e) if e.kind() == ErrorKind::AlreadyExists => Ok(()),
        named => named,
    });
    let removed = match fs::remove_file(&made) {
        Err(e) if e.kind() != ErrorKind::NotFound => Err(e),
        _ => Ok(()),
    };
    named.and(removed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    use std::thread;

    #[test]
    fn the_first_bytes_stay_and_nothing_else_is_left() {
        let folder = std::env::temp_dir().join(hexadecimal::<RANDOM_BYTES>().unwrap());
        fs::create_dir(&folder).unwrap();
        let path = folder.join("one");
        let makers: Vec<_> = (0..8u8)
            .map(|n| {
                let path = path.clone();
                thread::spawn(move || {
                    make(&path, &[n; 32]).unwrap();
                    fs::read(&path).unwrap()
                })
            })
            .collect();
        let read: Vec<_> = makers.into_iter().map(|m| m.join().unwrap()).collect();
        assert!(read.iter().all(|bytes| *bytes == read[0]), "{read:?}");
        assert_eq!(read[0].len(), 32);
        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, OWNER_ONLY);
        assert_eq!(fs::read_dir(&folder).unwrap().count(), 1);
        fs::remove_dir_all(&folder).unwrap();
        assert!(make(&path, b"x").is_err());
    }
}
