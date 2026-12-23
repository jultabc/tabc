//! Reading the query of a request target, in the two ways the paths read it.

use crate::answer::Answer;
use std::collections::HashMap;

/// Takes the value of a `node` parameter and the node that signed; returns the refusal when the
/// parameter is missing or names another node.
pub fn own_node(asked: Option<&str>, signer: &str, other: &str) -> Result<(), Answer> {
    let asked = asked.unwrap_or_default();
    if asked.is_empty() {
        Err(Answer::sentence(400, "node is required"))
    } else if asked != signer {
        Err(Answer::sentence(403, other))
    } else {
        Ok(())
    }
}

/// Takes a query; returns its parameters as they are written: split at `&`, only the pieces with
/// an `=`, nothing decoded. A name that comes twice keeps its last value.
pub fn plain(query: &str) -> HashMap<&str, &str> {
    query
        .split('&')
        .filter_map(|piece| piece.split_once('='))
        .collect()
}

/// Takes a query; returns every value of each name, decoded: `+` is a space, `%XX` is a byte of
/// UTF-8 text (a byte that is wrong becomes U+FFFD). Empty pieces are skipped; a piece without
/// `=` has the value "".
pub fn decoded(query: &str) -> HashMap<String, Vec<String>> {
    let mut found: HashMap<String, Vec<String>> = HashMap::new();
    for piece in query.split('&').filter(|piece| !piece.is_empty()) {
        let (name, value) = piece.split_once('=').unwrap_or((piece, ""));
        found
            .entry(unquote(&name.replace('+', " ")))
            .or_default()
            .push(unquote(&value.replace('+', " ")));
    }
    found
}

/// Takes ASCII text; returns it with each `%XX` (two hexadecimal digits) replaced by that byte,
/// the whole read as UTF-8 text.
fn unquote(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes.get(i + 1..i + 3).and_then(hex_byte) {
            Some(decoded) if bytes[i] == b'%' => {
                out.push(decoded);
                i += 3;
            }
            _ => {
                out.push(bytes[i]);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Takes two bytes; returns the byte they write in hexadecimal, if they do.
fn hex_byte(pair: &[u8]) -> Option<u8> {
    let digit = |b: u8| char::from(b).to_digit(16);
    Some((digit(pair[0])? * 16 + digit(pair[1])?) as u8)
}

/// Most digits a whole number may be written with, the zeros before it included.
const WHOLE_NUMBER_DIGITS_MAX: usize = 4300;

/// Takes text; returns the whole number it writes: an optional sign, then up to
/// `WHOLE_NUMBER_DIGITS_MAX` digits that may be joined by single `_`. A value past the range of
/// `i64` is held at its end.
pub fn whole_number(text: &str) -> Option<i64> {
    let (negative, digits) = match text.as_bytes().first()? {
        b'-' => (true, &text[1..]),
        b'+' => (false, &text[1..]),
        _ => (false, text),
    };
    let groups: Vec<&str> = digits.split('_').collect();
    let all_digits = groups
        .iter()
        .all(|group| !group.is_empty() && group.bytes().all(|b| b.is_ascii_digit()));
    let digits = groups.concat();
    if !all_digits || digits.len() > WHOLE_NUMBER_DIGITS_MAX {
        return None;
    }
    let value = digits.bytes().fold(0_i64, |value, digit| {
        value
            .saturating_mul(10)
            .saturating_add(i64::from(digit - b'0'))
    });
    Some(if negative { -value } else { value })
}

/// Takes the value of a `limit` parameter; returns the whole number it writes, `default` when the
/// parameter is missing, or `None` for text that is no number.
pub fn limit(asked: Option<&str>, default: i64) -> Option<i64> {
    asked.map_or(Some(default), whole_number)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_keeps_the_last_of_a_name_and_decodes_nothing() {
        let found = plain("a=1&junk&b=%26&a=2&c=&=x");
        assert_eq!(found.get("a"), Some(&"2"));
        assert_eq!(found.get("b"), Some(&"%26"));
        assert_eq!(found.get("c"), Some(&""));
        assert_eq!(found.get(""), Some(&"x"));
        assert!(!found.contains_key("junk"));
    }

    #[test]
    fn decoded_reads_what_python_parse_qs_reads() {
        let found = decoded("a=1&&a=2&b&c=x%26y+z&d=%e9&e=%C3%A9&f=%zz%4");
        assert_eq!(found["a"], ["1", "2"]);
        assert_eq!(found["b"], [""]);
        assert_eq!(found["c"], ["x&y z"]);
        assert_eq!(found["d"], ["\u{fffd}"]);
        assert_eq!(found["e"], ["é"]);
        assert_eq!(found["f"], ["%zz%4"]);
        assert!(decoded("").is_empty());
    }

    #[test]
    fn whole_numbers_are_the_ones_int_reads() {
        let yes = [
            ("5", 5),
            ("+5", 5),
            ("-5", -5),
            ("0_1", 1),
            ("1_0", 10),
            ("007", 7),
        ];
        for (text, want) in yes {
            assert_eq!(whole_number(text), Some(want), "{text}");
        }
        for text in [
            "", "+", "_1", "1_", "1__0", "+_1", "1.0", "0x1", " 1", "1e2", "٣",
        ] {
            assert_eq!(whole_number(text), None, "{text}");
        }
        assert_eq!(whole_number(&"9".repeat(30)), Some(i64::MAX));
        let zeros = "0".repeat(WHOLE_NUMBER_DIGITS_MAX - 1);
        assert_eq!(whole_number(&format!("+{zeros}_1")), Some(1));
        assert_eq!(whole_number(&format!("{zeros}01")), None);
        assert_eq!(
            whole_number(&format!("-{}", "9".repeat(30))),
            Some(-i64::MAX)
        );
    }
}
