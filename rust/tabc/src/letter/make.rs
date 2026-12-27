//! Making the body that is sent.

use super::rules::{FILE, IMAGE, MAX_ATTACHMENTS};
use super::{judge, mime, parse, rules, Judged, V1};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions};
use std::io::{self, Read};
use std::os::unix::fs::OpenOptionsExt;
use tabc_core::canonical::hex;
use tabc_core::letter::BODY_BYTES_MAX;
use tabc_core::system;

/// The largest file that a letter names; a larger one cannot be fetched.
pub const MAX_FILE_BYTES: u64 = 32 * 1024 * 1024;

const UNKNOWN_MIME: &str = "application/octet-stream";

/// What a sender gives for a body.
pub struct Wanted<'a> {
    pub text: Option<String>,
    pub files: Vec<&'a str>,
    pub letter_file: Option<&'a str>,
    /// Whether the text is sent as the text of a letter.
    pub is_plain: bool,
}

/// Returns the body to send: a file as it is, a letter made of a text and files, or the text;
/// `None` when nothing is given. The error is a sentence.
pub fn body(wanted: Wanted) -> Result<Option<String>, String> {
    let makes_letter = !wanted.files.is_empty() || wanted.is_plain;
    if let Some(path) = wanted.letter_file {
        if wanted.text.is_some() || makes_letter {
            return Err(
                "--letter-file is sent as it is: do not combine it with --body, --body-file, \
                 --file or --plain"
                    .to_string(),
            );
        }
        return letter_file(path).map(Some);
    }
    if makes_letter {
        return letter(wanted.text.unwrap_or_default(), &wanted.files).map(Some);
    }
    let kind = match wanted.text.as_deref().map(judge) {
        None | Some(Judged::Plain) => return Ok(wanted.text),
        Some(letter) => letter.kind(),
    };
    Err(format!(
        "this text reads as a tabc letter ({kind}): use --letter-file to send it as a letter, or \
         --plain to send it as text"
    ))
}

/// Reads a file that must hold a letter in the form v1.
fn letter_file(path: &str) -> Result<String, String> {
    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|file| file.take(BODY_BYTES_MAX as u64 + 1).read_to_end(&mut bytes))
        .map_err(|e| unreadable(path, &system::why(&e)))?;
    let wrong = |why: String| format!("{path}: {why}");
    if bytes.len() > BODY_BYTES_MAX {
        return Err(wrong("body too large".to_string()));
    }
    let text = String::from_utf8(bytes).map_err(|_| wrong("not UTF-8".to_string()))?;
    match rules::problem(&parse(&text).map_err(wrong)?) {
        Some(why) => Err(wrong(why)),
        None => Ok(text),
    }
}

/// Makes a letter in the form v1.
fn letter(text: String, files: &[&str]) -> Result<String, String> {
    if text.is_empty() {
        return Err("a letter needs text: give --body or --body-file".to_string());
    }
    if files.len() > MAX_ATTACHMENTS {
        return Err(format!("at most {MAX_ATTACHMENTS} files per letter"));
    }
    let mut letter = json!({"format": V1, "text": text});
    if !files.is_empty() {
        let files: Result<Vec<Value>, String> = files.iter().map(|path| attachment(path)).collect();
        letter["attachments"] = Value::Array(files?);
    }
    let body = letter.to_string();
    if body.len() > BODY_BYTES_MAX {
        return Err(format!(
            "the letter is {} bytes; the limit is {BODY_BYTES_MAX}",
            body.len()
        ));
    }
    match judge(&body) {
        Judged::Broken(why) => Err(format!("the letter would not be valid: {why}")),
        _ => Ok(body),
    }
}

/// What a letter says about one file. Its path has no link in it.
fn attachment(path: &str) -> Result<Value, String> {
    let no_file = || format!("{path}: not a regular file");
    let too_large = || format!("{path}: larger than {MAX_FILE_BYTES} bytes");
    let unreadable = |e: io::Error| unreadable(path, &system::why(&e));
    if path.ends_with('/') {
        return Err(no_file());
    }
    let real = std::fs::canonicalize(path).map_err(unreadable)?;
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(&real)
        .map_err(unreadable)?;
    let info = file.metadata().map_err(unreadable)?;
    if !info.is_file() {
        return Err(no_file());
    }
    if info.len() > MAX_FILE_BYTES {
        return Err(too_large());
    }
    let mut hash = Sha256::new();
    let bytes =
        io::copy(&mut (&mut file).take(MAX_FILE_BYTES + 1), &mut hash).map_err(unreadable)?;
    if bytes > MAX_FILE_BYTES {
        return Err(too_large());
    }
    let real = real.to_str().ok_or("the text is not valid UTF-8")?;
    let name = real.rsplit('/').next().unwrap_or_default();
    let mime = mime::of(name).unwrap_or(UNKNOWN_MIME);
    Ok(json!({
        "type": if mime.starts_with("image/") { IMAGE } else { FILE },
        "mime": mime,
        "name": name,
        "sha256": hex(&hash.finalize()),
        "bytes": bytes,
        "path": real,
    }))
}

pub fn unreadable(path: &str, why: &str) -> String {
    format!("cannot read {path}: {why}")
}
