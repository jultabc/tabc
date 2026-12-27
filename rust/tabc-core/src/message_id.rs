//! The id of a message: the one it gets when its sender gave none, and how one is written.

use crate::canonical::hex;
use sha2::{Digest, Sha256};

/// Hexadecimal digits of a UUID.
const DIGITS: usize = 32;

/// Places of the version and of the variant in the 32 hexadecimal digits of a UUID.
const VERSION_AT: usize = 12;
const VARIANT_AT: usize = 16;

/// Ends of the first four groups of a UUID, in digits.
const GROUP_ENDS: [usize; 4] = [8, 12, 16, 20];

/// Takes the signature of a request; returns an id made from its SHA-256, in the form of a UUID of
/// version 8. The same signature gives the same id.
pub fn from_signature(signature: &[u8]) -> String {
    let digits = hex(&Sha256::digest(signature)[..DIGITS / 2]);
    let marked = digits.chars().enumerate().map(|(i, digit)| match i {
        VERSION_AT => '8',
        VARIANT_AT => ['8', '9', 'a', 'b'][digit.to_digit(16).unwrap_or(0) as usize % 4],
        _ => digit,
    });
    grouped(&marked.collect::<String>())
}

/// Takes a whole UUID as Python's `uuid.UUID` reads it: 32 hexadecimal digits, with or without `-`,
/// braces around it and `urn:uuid:` before it. Returns it in small letters with its four `-`.
pub fn canonical(text: &str) -> Option<String> {
    let bare = text.replace("urn:", "").replace("uuid:", "");
    let digits = bare.trim_matches(['{', '}']).replace('-', "");
    if digits.len() != DIGITS || !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    Some(grouped(&digits.to_ascii_lowercase()))
}

/// Takes the digits of a UUID; returns them with a `-` after each of the first four groups.
pub(crate) fn grouped(digits: &str) -> String {
    let mut id = String::with_capacity(digits.len() + GROUP_ENDS.len());
    for (i, digit) in digits.chars().enumerate() {
        if GROUP_ENDS.contains(&i) {
            id.push('-');
        }
        id.push(digit);
    }
    id
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_signature_gives_one_id_of_version_8() {
        // SHA-256 of "": e3b0c442 98fc 1c14 9afb f4c8996fb924...
        assert_eq!(from_signature(b""), "e3b0c442-98fc-8c14-9afb-f4c8996fb924");
        assert_ne!(from_signature(b"a"), from_signature(b"b"));
    }

    #[test]
    fn an_id_is_read_as_python_reads_a_uuid() {
        let want = "0123abcd-4567-89ab-cdef-0123456789ab";
        for text in [
            want,
            "0123ABCD-4567-89AB-CDEF-0123456789AB",
            "{0123abcd456789abcdef0123456789ab}",
            "urn:uuid:0123abcd-4567-89ab-cdef-0123456789ab",
            "0123-abcd456789abcdef01234567-89ab",
        ] {
            assert_eq!(canonical(text).as_deref(), Some(want), "{text}");
        }
        for text in [
            "",
            "0123abcd",
            "g123abcd456789abcdef0123456789ab",
            " 0123abcd456789abcdef0123456789ab",
        ] {
            assert_eq!(canonical(text), None, "{text}");
        }
    }
}
