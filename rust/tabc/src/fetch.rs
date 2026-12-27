//! Copying a file that a letter names into a folder, after checking it.
//!
//! The file must lie under an allowed folder, with no link on the way, and have the size and the
//! hash the letter states. The copy never replaces a file.

use crate::folder::{chain_of, names, Folder};
use crate::letter::make::MAX_FILE_BYTES;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use tabc_core::canonical::hex;
use tabc_core::paths::without_links;
use tabc_core::random::hexadecimal;
use tabc_core::system;

const OTHER_SIZE: &str = "size differs from the letter";
const TEMP_PREFIX: &str = ".tabc-part-";
const TEMP_RANDOM_BYTES: usize = 8;

/// The errors of a file system without hard links.
const NO_LINKS: [i32; 4] = [libc::EPERM, libc::ENOTSUP, libc::EOPNOTSUPP, libc::EXDEV];

/// Why there is no copy.
#[derive(Debug, PartialEq)]
pub enum NoCopy {
    /// An allowed folder or the output folder cannot be used.
    Setup(String),
    /// This file is not copied.
    Refused(String),
}

/// A copy that was made.
#[derive(Debug, PartialEq)]
pub struct Copied {
    pub path: String,
    /// Why a temporary file is left beside it.
    pub left: Option<String>,
}

fn refused(why: impl Into<String>) -> NoCopy {
    NoCopy::Refused(why.into())
}

/// What an error on the way to a file or folder means.
fn why(e: &io::Error) -> String {
    match e.raw_os_error() {
        Some(libc::ELOOP | libc::ENOTDIR) => "a link, or not a folder, on the way".to_string(),
        Some(libc::ENOENT) => "not found".to_string(),
        Some(libc::EACCES | libc::EPERM) => "cannot read".to_string(),
        _ => system::why(e),
    }
}

/// Copies the file that `attachment`, a part of a letter without a problem, names; returns its copy.
///
/// `allowed` and `out` are absolute folders. `forbidden` are the folders of the state of tabc,
/// without links in their paths: no folder may hold one, be one or lie in one.
pub fn fetch(
    attachment: &Value,
    allowed: &[String],
    out: &str,
    forbidden: &[PathBuf],
) -> Result<Copied, NoCopy> {
    let mut open: Vec<(&str, Option<Folder>)> = Vec::new();
    for path in allowed {
        open.push((path, checked_folder(path, forbidden, "allowed folder")?));
    }
    let missing = |label: &str, path: &str| NoCopy::Setup(format!("{label} {path}: not found"));
    let out_folder = checked_folder(out, forbidden, "output folder")?.ok_or_else(|| {
        let hint = real_path_hint(out);
        NoCopy::Setup(format!("output folder {out}: not found{hint}"))
    })?;
    let field = |name: &str| attachment[name].as_str().unwrap_or_default();
    // A whole number, by the rules of a letter; it may be written with a point, as in `3.0`.
    let bytes = attachment["bytes"].as_f64().ok_or(refused("no size"))? as u64;
    if bytes > MAX_FILE_BYTES {
        return Err(refused(format!("larger than {MAX_FILE_BYTES} bytes")));
    }
    let (path, name) = (field("path"), field("name"));
    let below = |folder: &str| path.strip_prefix(&format!("{}/", folder.trim_end_matches('/')));
    let holding = open.iter().filter(|(folder, _)| below(folder).is_some());
    let (root, folder) = holding
        .max_by_key(|(folder, _)| folder.len())
        .ok_or(refused("path is outside the allowed folders"))?;
    let folder = folder
        .as_ref()
        .ok_or_else(|| missing("allowed folder", root))?;
    let rest: Vec<&str> = names(below(root).unwrap_or_default()).collect();
    let data = match rest.split_last() {
        Some((last, on_the_way)) if !path.ends_with('/') => {
            source(folder, on_the_way, last, bytes, field("sha256"))?
        }
        _ => return Err(refused("path does not name a file")),
    };
    let left = publish(&out_folder, name, &data)?;
    let path = format!("{}/{name}", out.trim_end_matches('/'));
    Ok(Copied { path, left })
}

/// Opens a folder that may be used; `None` when it is not there.
fn checked_folder(
    path: &str,
    forbidden: &[PathBuf],
    label: &str,
) -> Result<Option<Folder>, NoCopy> {
    let unusable = |what: String| NoCopy::Setup(format!("{label} {path}: {what}"));
    let (folder, chain) = match Folder::at(path) {
        Ok(opened) => opened,
        Err(e) if e.raw_os_error() == Some(libc::ENOENT) => return Ok(None),
        Err(e) => return Err(unusable(why(&e) + &real_path_hint(path))),
    };
    for state in forbidden {
        let (state_chain, is_there) = chain_of(state).map_err(|e| {
            let state = state.display();
            unusable(format!(
                "cannot check tabc state folder {state}: {}",
                why(&e)
            ))
        })?;
        let holds = is_there && state_chain.last().is_some_and(|own| chain.contains(own));
        let lies_inside = chain.last().is_some_and(|own| state_chain.contains(own));
        if holds || lies_inside {
            let state = state.display();
            return Err(unusable(format!(
                "it holds or lies inside tabc state ({state})"
            )));
        }
    }
    Ok(Some(folder))
}

/// The path a folder has without links, for a message about one that has them.
fn real_path_hint(path: &str) -> String {
    let real = without_links(Path::new(path));
    match real == Path::new(path) {
        true => String::new(),
        false => format!(" (real path: {})", real.display()),
    }
}

/// Reads the file below an open folder and checks it against the letter.
fn source(
    folder: &Folder,
    on_the_way: &[&str],
    name: &str,
    bytes: u64,
    sha256: &str,
) -> Result<Vec<u8>, NoCopy> {
    let blocked = |e: io::Error| refused(why(&e));
    let unreadable = |e: io::Error| refused(format!("cannot read ({})", why(&e)));
    let mut inner = None;
    for part in on_the_way {
        let next = inner.as_ref().unwrap_or(folder).folder(part);
        inner = Some(next.map_err(blocked)?);
    }
    let file = inner.as_ref().unwrap_or(folder).file(name);
    let file = file.map_err(blocked)?;
    let info = file.metadata().map_err(unreadable)?;
    if !info.is_file() {
        return Err(refused("not a regular file"));
    }
    if info.nlink() != 1 {
        return Err(refused("file has more than one hard link"));
    }
    if info.len() != bytes {
        return Err(refused(OTHER_SIZE));
    }
    let mut data = Vec::new();
    file.take(bytes + 1)
        .read_to_end(&mut data)
        .map_err(unreadable)?;
    if data.len() as u64 != bytes {
        return Err(refused(OTHER_SIZE));
    }
    match hex(&Sha256::digest(&data)) == sha256 {
        true => Ok(data),
        false => Err(refused("sha256 differs from the letter")),
    }
}

/// Writes a temporary file and gives it the name, which must be free. Returns why the temporary
/// file is still there, when it is.
fn publish(out: &Folder, name: &str, data: &[u8]) -> Result<Option<String>, NoCopy> {
    let unwritable =
        |e: &io::Error| refused(format!("cannot write in the output folder ({})", why(e)));
    let random = hexadecimal::<TEMP_RANDOM_BYTES>().map_err(|e| unwritable(&e))?;
    let temp = format!("{TEMP_PREFIX}{random}");
    let file = out.new_file(&temp).map_err(|e| unwritable(&e))?;
    let named = write(file, data)
        .map_err(|e| unwritten(&e))
        .and_then(|()| out.link(&temp, name).map_err(|e| not_named(&e, name)));
    let left = match out.remove(&temp) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => Some(format!(
            "could not remove the temporary file {temp} ({})",
            why(&e)
        )),
        _ => None,
    };
    match (named, left) {
        (Ok(()), left) => Ok(left),
        (Err(why), None) => Err(refused(why)),
        (Err(why), Some(left)) => Err(refused(format!("{why}; {left}"))),
    }
}

fn unwritten(e: &io::Error) -> String {
    format!("cannot write the copy ({})", why(e))
}

/// Why the copy did not get its name.
fn not_named(e: &io::Error, name: &str) -> String {
    match e.raw_os_error() {
        Some(libc::EEXIST) => format!("{name} already exists in the output folder"),
        Some(number) if NO_LINKS.contains(&number) => format!(
            "this file system cannot publish a copy without replacing ({})",
            why(e)
        ),
        _ => unwritten(e),
    }
}

/// Writes all of it and waits until the system has it on the disk.
fn write(mut file: File, data: &[u8]) -> io::Result<()> {
    file.write_all(data)?;
    // SAFETY: the descriptor is open until `file` is dropped.
    match unsafe { libc::fsync(file.as_raw_fd()) } {
        -1 => Err(io::Error::last_os_error()),
        _ => Ok(()),
    }
}
