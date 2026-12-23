//! The id of a message whose sender gave none.

use sha2::{Digest, Sha256};

/// Places of the version and of the variant in the 32 hexadecimal digits of a UUID.
const VERSION_AT: usize = 12;
const VARIANT_AT: usize = 16;

/// Ends of the first four groups of a UUID, in digits.
const GROUP_ENDS: [usize; 4] = [8, 12, 16, 20];

/// Takes the signature of a request; returns an id made from its SHA-256, in the form of a UUID of
/// version 8. The same signature gives the same id.
pub fn from_signature(signature: &[u8]) -> String {
    let digest = Sha256::digest(signature);
    let hex: String = digest[..16].iter().map(|b| format!("{b:02x}")).collect();
    let mut id = String::with_capacity(36);
    for (i, digit) in hex.chars().enumerate() {
        if GROUP_ENDS.contains(&i) {
            id.push('-');
        }
        id.push(match i {
            VERSION_AT => '8',
            VARIANT_AT => ['8', '9', 'a', 'b'][digit.to_digit(16).unwrap_or(0) as usize % 4],
            _ => digit,
        });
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
}
