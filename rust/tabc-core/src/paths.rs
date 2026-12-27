//! Where the state directory and the ledger are, and paths in their plain form. Nothing is created
//! or changed here.

use crate::consts::{LEDGER_NAME, STATE_DIR_NAME};
use crate::text::{strip_end, strip_start};
use std::ffi::{OsStr, OsString};
use std::io;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};

const SLASH: u8 = b'/';

/// The state directory. Takes the values of `TABC_HOME` and `HOME` (`None` = not set), the home
/// directory of the account for when `HOME` is not set, and the current directory for a
/// relative `TABC_HOME`; the last two are only called when they are needed.
pub fn state_dir(
    tabc_home: Option<&OsStr>,
    home: Option<&OsStr>,
    account_home: impl FnOnce() -> io::Result<PathBuf>,
    current_dir: impl FnOnce() -> io::Result<PathBuf>,
) -> io::Result<PathBuf> {
    let chosen = strip_path(tabc_home.unwrap_or_default());
    if !chosen.is_empty() {
        return absolute(OsStr::from_bytes(chosen), current_dir);
    }
    let home = match home {
        Some(home) => home.to_owned(),
        None => account_home()?.into_os_string(),
    };
    let mut home = home.into_vec();
    while home.last() == Some(&SLASH) {
        home.pop();
    }
    if home.is_empty() {
        home.push(SLASH);
    }
    Ok(PathBuf::from(OsString::from_vec(home)).join(STATE_DIR_NAME))
}

/// The ledger file: the value of `TABC_DB` as it is, or the ledger in the state directory.
pub fn ledger_path(tabc_db: Option<&OsStr>, state_dir: &Path) -> PathBuf {
    match tabc_db {
        Some(path) => path.into(),
        None => state_dir.join(LEDGER_NAME),
    }
}

/// The path from "/" on, without `.` and `..` parts and doubled or trailing slashes. Links are not
/// followed.
pub fn absolute(
    path: &OsStr,
    current_dir: impl FnOnce() -> io::Result<PathBuf>,
) -> io::Result<PathBuf> {
    let mut full = Vec::new();
    if path.as_bytes().first() != Some(&SLASH) {
        full.extend_from_slice(current_dir()?.as_os_str().as_bytes());
        if full.last() != Some(&SLASH) {
            full.push(SLASH);
        }
    }
    full.extend_from_slice(path.as_bytes());
    Ok(OsString::from_vec(plain(&full)).into())
}

/// How many links are followed in one path.
const MOST_LINKS: usize = 40;

/// Takes an absolute path; returns it without links. A part that is not there stays as it is.
pub fn without_links(path: &Path) -> PathBuf {
    let mut real = PathBuf::from("/");
    let mut links = 0;
    let parts = |path: &Path| -> Vec<OsString> {
        let parts = path.iter().filter(|part| *part != "/" && *part != ".");
        parts.rev().map(Into::into).collect()
    };
    let mut rest = parts(path);
    while let Some(part) = rest.pop() {
        if part == ".." {
            real.pop();
            continue;
        }
        let next = real.join(part);
        match std::fs::read_link(&next) {
            Ok(target) if links < MOST_LINKS => {
                links += 1;
                if target.is_absolute() {
                    real = PathBuf::from("/");
                }
                rest.extend(parts(&target));
            }
            _ => real = next,
        }
    }
    real
}

/// Whether `path` is absolute and written without `.` or `..` parts and without a doubled or
/// trailing slash ("/" itself is).
pub fn is_plain_absolute(path: &str) -> bool {
    !path.contains("//") && plain(path.as_bytes()) == path.as_bytes()
}

/// Takes an absolute path; returns it without `.` and `..` parts and without doubled or
/// trailing slashes. Links are not followed. Exactly two slashes at the start stay two.
fn plain(path: &[u8]) -> Vec<u8> {
    let mut parts: Vec<&[u8]> = Vec::new();
    for part in path.split(|b| *b == SLASH) {
        match part {
            b"" | b"." => {}
            b".." => {
                parts.pop();
            }
            _ => parts.push(part),
        }
    }
    let two = path.starts_with(b"//") && !path.starts_with(b"///");
    let mut out = vec![SLASH; if two { 2 } else { 1 }];
    out.extend(parts.join(&SLASH));
    out
}

/// The bytes of `path` without white space at both ends. A byte that is not UTF-8 is not white
/// space.
fn strip_path(path: &OsStr) -> &[u8] {
    let bytes = path.as_bytes();
    let Some(first) = bytes.utf8_chunks().next() else {
        return bytes;
    };
    let bytes = &bytes[first.valid().len() - strip_start(first.valid()).len()..];
    match bytes.utf8_chunks().last() {
        Some(last) if last.invalid().is_empty() => {
            &bytes[..bytes.len() - (last.valid().len() - strip_end(last.valid()).len())]
        }
        _ => bytes,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_paths() {
        for (path, want) in [
            ("/", "/"),
            ("//a", "//a"),
            ("///a/", "/a"),
            ("/a/./b//c/..", "/a/b"),
            ("/../a", "/a"),
        ] {
            assert_eq!(plain(path.as_bytes()), want.as_bytes(), "{path}");
        }
    }

    #[test]
    fn a_relative_state_directory_starts_at_the_current_one() {
        for (current, chosen, want) in [
            ("/", "a", "/a"),
            ("/", ".", "/"),
            ("/w", "a/../b", "/w/b"),
            ("/w", "//x", "//x"),
        ] {
            let found = state_dir(
                Some(OsStr::new(chosen)),
                None,
                || unreachable!(),
                || Ok(current.into()),
            );
            assert_eq!(found.unwrap().as_os_str(), want, "{current} {chosen}");
        }
    }

    #[test]
    fn white_space_stops_at_a_byte_that_is_not_utf8() {
        for (path, want) in [
            (&b" \x1c/a\xff \t"[..], &b"/a\xff"[..]),
            (b" \xff ", b"\xff"),
            (b"  ", b""),
            (b"", b""),
        ] {
            assert_eq!(strip_path(OsStr::from_bytes(path)), want);
        }
    }
}
