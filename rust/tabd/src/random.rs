//! Random bytes of the operating system, and what is made of them.

use std::fs::File;
use std::io::{self, Read};
use tabc_core::canonical::hex;

const SOURCE: &str = "/dev/urandom";

fn bytes<const SIZE: usize>() -> io::Result<[u8; SIZE]> {
    let mut bytes = [0; SIZE];
    File::open(SOURCE)?.read_exact(&mut bytes)?;
    Ok(bytes)
}

/// So many random bytes, in lowercase hexadecimal.
pub fn hexadecimal<const SIZE: usize>() -> io::Result<String> {
    Ok(hex(&bytes::<SIZE>()?))
}

/// A random UUID (version 4), in lowercase with hyphens.
pub fn uuid() -> io::Result<String> {
    let mut bytes = bytes::<16>()?;
    bytes[6] = bytes[6] & 0x0f | 0x40;
    bytes[8] = bytes[8] & 0x3f | 0x80;
    let text = hex(&bytes);
    let groups = [
        &text[..8],
        &text[8..12],
        &text[12..16],
        &text[16..20],
        &text[20..],
    ];
    Ok(groups.join("-"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_uuid_names_its_version_and_is_new_each_time() {
        let (one, two) = (uuid().unwrap(), uuid().unwrap());
        assert_ne!(one, two);
        for text in [one, two] {
            let lengths: Vec<usize> = text.split('-').map(str::len).collect();
            assert_eq!(lengths, [8, 4, 4, 4, 12], "{text}");
            assert_eq!(&text[14..15], "4", "{text}");
            assert!("89ab".contains(&text[19..20]), "{text}");
        }
    }
}
