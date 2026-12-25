//! Judging the Content-Length headers of a request.

use crate::answer::Answer;
use crate::limits::MAX_REQUEST_BYTES;
use serde_json::json;

/// Largest length an answer names as a number.
const MAX_REPORTED: u64 = i64::MAX as u64;

/// A refused length. `declared` is the length when it can be named.
#[derive(Debug, PartialEq)]
pub struct Refused {
    pub answer: Answer,
    pub declared: Option<u64>,
}

/// Takes every Content-Length value; returns the length of the body, 0 when there is no value.
/// Values may repeat when they are the same number.
pub fn declared(values: &[&[u8]]) -> Result<u64, Refused> {
    let mut digits: Option<&[u8]> = None;
    for value in values {
        let one = digits_of(value).ok_or_else(invalid)?;
        if digits.is_some_and(|before| before != one) {
            return Err(invalid());
        }
        digits = Some(one);
    }
    let text = String::from_utf8_lossy(digits.unwrap_or(b"0"));
    match text.parse::<u64>().ok().filter(|n| *n <= MAX_REPORTED) {
        Some(n) if n <= MAX_REQUEST_BYTES => Ok(n),
        size => Err(too_large(size)),
    }
}

/// The digits of one value without the blanks around it and without leading zeros; "0" for an
/// empty value, `None` when anything else is in it.
fn digits_of(value: &[u8]) -> Option<&[u8]> {
    let blank = |b: &u8| matches!(b, b' ' | b'\t');
    let start = value.iter().position(|b| !blank(b)).unwrap_or(value.len());
    let end = value
        .iter()
        .rposition(|b| !blank(b))
        .map_or(start, |i| i + 1);
    let raw = &value[start..end];
    if !raw.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let first = raw.iter().position(|b| *b != b'0');
    Some(first.map_or(b"0", |i| &raw[i..]))
}

fn invalid() -> Refused {
    let answer = Answer::refusal(
        400,
        "invalid Content-Length",
        "REQUEST_LENGTH_INVALID",
        "Content-Length must be a non-negative integer",
        json!({}),
        "never",
    );
    Refused {
        answer,
        declared: None,
    }
}

fn too_large(size: Option<u64>) -> Refused {
    let mut details = json!({"limit": MAX_REQUEST_BYTES, "unit": "bytes"});
    let seen = match size {
        Some(n) => {
            details["bytes"] = json!(n);
            format!("{n}")
        }
        None => format!("more than {MAX_REPORTED}"),
    };
    let answer = Answer::refusal(
        413,
        "request body too large",
        "REQUEST_TOO_LARGE",
        &format!("request body is {seen} bytes; the limit is {MAX_REQUEST_BYTES}"),
        details,
        "never",
    );
    Refused {
        answer,
        declared: size,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepted_lengths() {
        let cases: &[(&[&[u8]], u64)] = &[
            (&[], 0),
            (&[b""], 0),
            (&[b" \t12 "], 12),
            (&[b"0012", b"12"], 12),
            (&[b"000"], 0),
            (&[b"524288"], MAX_REQUEST_BYTES),
        ];
        for (values, want) in cases {
            assert_eq!(declared(values), Ok(*want), "{values:?}");
        }
    }

    #[test]
    fn refused_lengths() {
        type Case = (&'static [&'static [u8]], u16, Option<u64>);
        let cases: &[Case] = &[
            (&[b"-1"], 400, None),
            (&[b"+1"], 400, None),
            (&[b"1_0"], 400, None),
            (&[b"12\xa0"], 400, None),
            (&[b"1", b"2"], 400, None),
            (&[b"524289"], 413, Some(524_289)),
            (&[b"9223372036854775808"], 413, None),
            (&[b"99999999999999999999999999"], 413, None),
        ];
        for (values, status, size) in cases {
            let refused = declared(values).unwrap_err();
            assert_eq!(
                (refused.answer.status, refused.declared),
                (*status, *size),
                "{values:?}"
            );
        }
    }
}
