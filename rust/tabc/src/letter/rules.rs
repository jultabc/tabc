//! The rules of the fields of a letter in the form v1.

use super::V1;
use serde_json::{Map, Value};
use tabc_core::clock::days_of;
use tabc_core::text::python_repr;

pub const MAX_ATTACHMENTS: usize = 16;
pub const IMAGE: &str = "image";
pub const FILE: &str = "file";

const MAX_NAME_CHARS: usize = 255;
const MAX_ORIGIN_CHARS: usize = 255;
const MAX_MIME_CHARS: usize = 127;
const MAX_PATH_CHARS: usize = 1_024;
const MAX_MADE_AT_CHARS: usize = 35;
const SHA256_CHARS: usize = 64;

/// How much of a value a sentence quotes, and what stands for the rest.
const QUOTED_CHARS: usize = 60;
const CUT: &str = "...";

const TOP: &[&str] = &["format", "text", "fields", "attachments", "origin", "ext"];
const TOP_NEEDED: &[&str] = &["format", "text"];
const FIELD: &[&str] = &["name", "value"];
const ORIGIN: &[&str] = &["tool", "source_id", "app", "bundle_id", "made_at"];
const ORIGIN_NEEDED: &[&str] = &["tool"];
const ATTACHMENT: &[&str] = &[
    "type", "mime", "name", "sha256", "bytes", "path", "width", "height",
];
const ATTACHMENT_NEEDED: &[&str] = &["type", "mime", "name", "sha256", "bytes", "path"];

type Checked = Result<(), String>;

/// The first rule that a letter breaks, or `None`.
pub fn problem(letter: &Value) -> Option<String> {
    check(letter).err()
}

fn check(letter: &Value) -> Checked {
    let top = object("letter", letter, TOP, TOP_NEEDED)?;
    if top["format"] != V1 {
        return Err(format!("format: must be {V1}"));
    }
    text("text", &top["text"], 1, None)?;
    for (n, field) in list(top, "fields")?.iter().enumerate() {
        let place = format!("fields[{n}]");
        let field = object(&place, field, FIELD, FIELD)?;
        text(&format!("{place}.name"), &field["name"], 1, None)?;
        text(&format!("{place}.value"), &field["value"], 0, None)?;
    }
    let attachments = list(top, "attachments")?;
    if attachments.len() > MAX_ATTACHMENTS {
        return Err(format!("attachments: more than {MAX_ATTACHMENTS}"));
    }
    for (n, one) in attachments.iter().enumerate() {
        attachment(&format!("attachments[{n}]"), one)?;
    }
    let made_at = match top.get("origin") {
        Some(given) => origin(given)?,
        None => None,
    };
    if let Some(ext) = top.get("ext") {
        let ext = ext.as_object().ok_or("ext: must be an object")?;
        if let Some((name, _)) = ext.iter().find(|(_, value)| !value.is_object()) {
            return Err(format!("ext[{}]: must be an object", quoted(name)));
        }
    }
    match made_at {
        Some((text, false)) => Err(format!(
            "origin.made_at: not a real date-time {}",
            quoted(text)
        )),
        _ => Ok(()),
    }
}

/// Checks where a letter comes from; returns when it was made and whether there is such a time.
fn origin(origin: &Value) -> Result<Option<(&str, bool)>, String> {
    let origin = object("origin", origin, ORIGIN, ORIGIN_NEEDED)?;
    for &name in ORIGIN {
        let Some(value) = origin.get(name) else {
            continue;
        };
        let most = match name {
            "made_at" => MAX_MADE_AT_CHARS,
            _ => MAX_ORIGIN_CHARS,
        };
        let place = format!("origin.{name}");
        let least = usize::from(ORIGIN_NEEDED.contains(&name));
        no_control(&place, text(&place, value, least, Some(most))?)?;
    }
    let Some(made_at) = origin.get("made_at").and_then(Value::as_str) else {
        return Ok(None);
    };
    let is_real = is_real_time(made_at).ok_or("origin.made_at: not an RFC 3339 date-time")?;
    Ok(Some((made_at, is_real)))
}

fn attachment(place: &str, attachment: &Value) -> Checked {
    let fields = object(place, attachment, ATTACHMENT, ATTACHMENT_NEEDED)?;
    if fields["type"] != IMAGE && fields["type"] != FILE {
        return Err(format!("{place}.type: must be {IMAGE} or {FILE}"));
    }
    let at = format!("{place}.mime");
    let mime = text(&at, &fields["mime"], 0, Some(MAX_MIME_CHARS))?;
    no_control(&at, mime)?;
    if !is_mime(mime) {
        return Err(format!("{at}: not a type/subtype"));
    }
    let at = format!("{place}.name");
    let name = text(&at, &fields["name"], 1, Some(MAX_NAME_CHARS))?;
    if name.contains(|c| c == '/' || is_control(c)) || [".", ".."].contains(&name) {
        return Err(format!(
            "{at}: must be a file name (no slash, no control character, not . or ..)"
        ));
    }
    let at = format!("{place}.sha256");
    let sha256 = text(&at, &fields["sha256"], SHA256_CHARS, Some(SHA256_CHARS))?;
    if !sha256
        .bytes()
        .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    {
        return Err(format!(
            "{at}: must be {SHA256_CHARS} lowercase hex characters"
        ));
    }
    if whole(&fields["bytes"]).is_none_or(|bytes| bytes < 0.0) {
        return Err(format!("{place}.bytes: must be a non-negative integer"));
    }
    let at = format!("{place}.path");
    let path = text(&at, &fields["path"], 2, Some(MAX_PATH_CHARS))?;
    let has_odd_part = |path: &str| path.split('/').any(|part| ["", ".", ".."].contains(&part));
    let is_plain = path
        .strip_prefix('/')
        .is_some_and(|path| !has_odd_part(path));
    if !is_plain || path.contains(is_control) {
        return Err(format!(
            "{at}: must be absolute, with no control character, no . or .. segment and no empty \
             segment"
        ));
    }
    for name in ["width", "height"] {
        let size = fields.get(name).map(whole);
        if size.is_some_and(|size| size.is_none_or(|size| size < 1.0)) {
            return Err(format!("{place}.{name}: must be an integer of at least 1"));
        }
    }
    Ok(())
}

/// Takes a value that must be an object with only the `known` fields and all the `needed` ones.
fn object<'a>(
    place: &str,
    value: &'a Value,
    known: &[&str],
    needed: &[&str],
) -> Result<&'a Map<String, Value>, String> {
    let fields = value
        .as_object()
        .ok_or_else(|| format!("{place}: must be an object"))?;
    if let Some(name) = needed.iter().find(|name| !fields.contains_key(**name)) {
        return Err(format!("{place}: missing '{name}'"));
    }
    match fields.keys().find(|name| !known.contains(&name.as_str())) {
        Some(name) => Err(format!("{place}: unknown field {}", quoted(name))),
        None => Ok(fields),
    }
}

/// The items of a field that must be a list when it is there.
fn list<'a>(fields: &'a Map<String, Value>, name: &str) -> Result<&'a [Value], String> {
    match fields.get(name) {
        None => Ok(&[]),
        Some(Value::Array(items)) => Ok(items),
        Some(_) => Err(format!("{name}: must be a list")),
    }
}

/// Takes a value that must be a text of `least` to `most` characters.
fn text<'a>(
    place: &str,
    value: &'a Value,
    least: usize,
    most: Option<usize>,
) -> Result<&'a str, String> {
    let text = value
        .as_str()
        .ok_or_else(|| format!("{place}: must be a string"))?;
    let size = text.chars().count();
    match (size < least, most) {
        (true, _) if least == 1 => Err(format!("{place}: must not be empty")),
        (true, _) => Err(format!("{place}: too short")),
        (false, Some(most)) if size > most => {
            Err(format!("{place}: longer than {most} characters"))
        }
        _ => Ok(text),
    }
}

fn no_control(place: &str, text: &str) -> Checked {
    match text.contains(is_control) {
        true => Err(format!("{place}: contains a control character")),
        false => Ok(()),
    }
}

/// Whether the character is a control character or ends a line.
fn is_control(c: char) -> bool {
    c.is_control() || matches!(c, '\u{2028}' | '\u{2029}')
}

/// Whether the text is a type and a subtype as a letter has them.
fn is_mime(text: &str) -> bool {
    let is_letter = |b: u8| b.is_ascii_lowercase();
    text.split_once('/').is_some_and(|(kind, sub)| {
        !kind.is_empty()
            && !sub.is_empty()
            && kind.bytes().all(is_letter)
            && sub
                .bytes()
                .all(|b| is_letter(b) || b.is_ascii_digit() || b".+-".contains(&b))
    })
}

/// The value of a whole number, also of one written with a point; `None` of anything else.
fn whole(value: &Value) -> Option<f64> {
    value.as_f64().filter(|number| number.fract() == 0.0)
}

/// Takes a text; returns whether the moment it names exists, or `None` when it is not
/// `YYYY-MM-DDTHH:MM:SS`, a fraction of up to 9 digits or none, and `Z` or an offset.
fn is_real_time(text: &str) -> Option<bool> {
    let (time, rest) = text.split_at_checked("YYYY-MM-DDTHH:MM:SS".len())?;
    let [year, month, day, hour, minute, second] = numbers(time, "dddd-dd-ddTdd:dd:dd")?[..] else {
        return None;
    };
    let zone = match rest.strip_prefix('.') {
        Some(fraction) => {
            let size = fraction.bytes().take_while(u8::is_ascii_digit).count();
            (1..=9).contains(&size).then(|| &fraction[size..])?
        }
        None => rest,
    };
    let is_zone = match zone.strip_prefix(['+', '-']) {
        Some(offset) => {
            let offset = numbers(offset, "dd:dd")?;
            offset[0] < 24 && offset[1] < 60
        }
        None => (zone == "Z").then_some(true)?,
    };
    let is_day = days_of(year, month, day).is_some();
    Some(is_day && hour < 24 && minute < 60 && second < 60 && is_zone)
}

/// The numbers of a text of just this form, in which `d` is a digit.
fn numbers(text: &str, form: &str) -> Option<Vec<i64>> {
    let fits = |(c, f): (u8, u8)| {
        if f == b'd' {
            c.is_ascii_digit()
        } else {
            c == f
        }
    };
    let is_all = text.len() == form.len() && text.bytes().zip(form.bytes()).all(fits);
    let parts = text.split(|c: char| !c.is_ascii_digit());
    is_all.then(|| parts.map(|part| part.parse().unwrap_or_default()).collect())
}

/// A text as a sentence quotes it, cut when it is long.
pub fn quoted(text: &str) -> String {
    let shown = python_repr(text);
    if shown.chars().count() <= QUOTED_CHARS {
        return shown;
    }
    let start: String = shown.chars().take(QUOTED_CHARS - CUT.len()).collect();
    start + CUT
}
