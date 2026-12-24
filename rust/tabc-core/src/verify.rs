//! Signature verification. Never panics; every malformed input is false.

use crate::base58;
use crate::consts::{PUBLIC_KEY_LEN, SIGNATURE_LEN};
use ed25519_dalek::{Signature, VerifyingKey};

/// Takes a base58 public key, a base58 signature and the signed bytes; returns
/// true only if the signature passes strict verification.
pub fn verify_b58(pubkey_b58: &str, sig_b58: &str, message: &[u8]) -> bool {
    let (Ok(pk), Ok(sig)) = (base58::decode(pubkey_b58), base58::decode(sig_b58)) else {
        return false;
    };
    verify_bytes(&pk, &sig, message)
}

/// Takes raw public key bytes, raw signature bytes and the signed bytes;
/// returns true only if lengths are right and strict verification passes.
pub fn verify_bytes(pubkey: &[u8], sig: &[u8], message: &[u8]) -> bool {
    let Ok(pk) = <[u8; PUBLIC_KEY_LEN]>::try_from(pubkey) else {
        return false;
    };
    let Ok(sig) = <[u8; SIGNATURE_LEN]>::try_from(sig) else {
        return false;
    };
    let Ok(key) = VerifyingKey::from_bytes(&pk) else {
        return false;
    };
    key.verify_strict(message, &Signature::from_bytes(&sig))
        .is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sign::{public_key_b58, sign_b58, sign_bytes};

    #[test]
    fn roundtrip_and_tamper() {
        let sk = [7u8; 32];
        let pk = public_key_b58(&sk);
        let sig = sign_b58(&sk, b"msg");
        assert!(verify_b58(&pk, &sig, b"msg"));
        assert!(!verify_b58(&pk, &sig, b"msg2"));
        let mut raw = sign_bytes(&sk, b"msg");
        raw[0] ^= 1;
        assert!(!verify_b58(&pk, &base58::encode(&raw), b"msg"));
    }

    #[test]
    fn malformed_inputs_are_false() {
        let sk = [7u8; 32];
        let pk = public_key_b58(&sk);
        let sig = sign_b58(&sk, b"m");
        assert!(!verify_b58("", &sig, b"m"));
        assert!(!verify_b58(&pk, "", b"m"));
        assert!(!verify_b58("0OIl", &sig, b"m"));
        assert!(!verify_b58(&pk, "0OIl", b"m"));
        let raw = sign_bytes(&sk, b"m");
        assert!(!verify_bytes(&[0u8; 32], &raw[..63], b"m"));
        let mut long = raw.to_vec();
        long.push(0);
        assert!(!verify_bytes(&[0u8; 32], &long, b"m"));
    }

    #[test]
    fn small_order_public_key_rejected() {
        let mut identity = [0u8; 32];
        identity[0] = 1;
        let mut sig = [0u8; 64];
        sig[..32].copy_from_slice(&identity);
        assert!(!verify_bytes(&identity, &sig, b"any message"));
    }

    #[test]
    fn public_key_off_curve_rejected() {
        let off = (2u8..=255)
            .map(|i| {
                let mut b = [0u8; 32];
                b[0] = i;
                b
            })
            .find(|b| VerifyingKey::from_bytes(b).is_err())
            .expect("an encoding off the curve exists among the first 254");
        let sig = sign_bytes(&[7u8; 32], b"m");
        assert!(!verify_bytes(&off, &sig, b"m"));
    }

    #[test]
    fn non_canonical_s_rejected() {
        let sk = [7u8; 32];
        let pk = public_key_b58(&sk);
        let mut raw = sign_bytes(&sk, b"m");
        for b in raw[32..].iter_mut() {
            *b = 0xff;
        }
        assert!(!verify_b58(&pk, &base58::encode(&raw), b"m"));
    }
}
