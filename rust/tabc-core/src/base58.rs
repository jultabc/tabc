//! Base58 encoding and decoding with the alphabet in `consts`.

use crate::consts::{B58_ALPHABET, B58_BASE};
use crate::error::CoreError;

/// Encodes bytes to base58; each leading zero byte becomes a leading '1'.
pub fn encode(bytes: &[u8]) -> String {
    let zeros = bytes.iter().take_while(|&&b| b == 0).count();
    let mut digits: Vec<u8> = Vec::new(); // little-endian base-58 digits
    for &byte in &bytes[zeros..] {
        let mut carry = byte as u32;
        for d in digits.iter_mut() {
            carry += (*d as u32) << 8;
            *d = (carry % B58_BASE) as u8;
            carry /= B58_BASE;
        }
        while carry > 0 {
            digits.push((carry % B58_BASE) as u8);
            carry /= B58_BASE;
        }
    }
    let mut out = String::with_capacity(zeros + digits.len());
    out.extend(std::iter::repeat_n(B58_ALPHABET[0] as char, zeros));
    out.extend(
        digits
            .iter()
            .rev()
            .map(|&d| B58_ALPHABET[d as usize] as char),
    );
    out
}

/// Decodes base58 text to bytes; each leading '1' becomes a leading zero byte.
/// Returns an error for any character outside the alphabet.
pub fn decode(text: &str) -> Result<Vec<u8>, CoreError> {
    let mut values: Vec<u8> = Vec::with_capacity(text.len());
    for c in text.chars() {
        let idx = u8::try_from(c as u32)
            .ok()
            .and_then(|b| B58_ALPHABET.iter().position(|&a| a == b))
            .ok_or(CoreError::NotBase58(c))?;
        values.push(idx as u8);
    }
    let zeros = values.iter().take_while(|&&v| v == 0).count();
    let mut bytes: Vec<u8> = Vec::new(); // little-endian
    for &v in &values[zeros..] {
        let mut carry = v as u32;
        for b in bytes.iter_mut() {
            carry += (*b as u32) * B58_BASE;
            *b = (carry & 0xff) as u8;
            carry >>= 8;
        }
        while carry > 0 {
            bytes.push((carry & 0xff) as u8);
            carry >>= 8;
        }
    }
    let mut out = vec![0u8; zeros];
    out.extend(bytes.iter().rev());
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_roundtrip() {
        assert_eq!(encode(&[]), "");
        assert_eq!(decode("").unwrap(), Vec::<u8>::new());
    }

    #[test]
    fn leading_zeros() {
        assert_eq!(encode(&[0, 0, 1]), "112");
        assert_eq!(decode("112").unwrap(), vec![0, 0, 1]);
        assert_eq!(encode(&[0, 0, 0]), "111");
        assert_eq!(decode("111").unwrap(), vec![0, 0, 0]);
    }

    #[test]
    fn known_vector() {
        assert_eq!(encode(b"hello world"), "StV1DL6CwTryKyV");
        assert_eq!(decode("StV1DL6CwTryKyV").unwrap(), b"hello world".to_vec());
    }

    #[test]
    fn roundtrip_many() {
        for n in 0..70usize {
            let v: Vec<u8> = (0..n).map(|i| (i * 37 + n) as u8).collect();
            assert_eq!(decode(&encode(&v)).unwrap(), v);
        }
    }

    #[test]
    fn rejects_outside_alphabet() {
        for bad in ["0", "O", "I", "l", "a b", "é", "한"] {
            assert!(decode(bad).is_err(), "{bad}");
        }
    }
}
