//! Signing and public key derivation from a raw secret.

use crate::base58;
use crate::consts::{SECRET_KEY_LEN, SIGNATURE_LEN};
use ed25519_dalek::{Signer, SigningKey};

/// Takes a 32-byte secret and a message; returns the 64-byte signature.
pub fn sign_bytes(secret: &[u8; SECRET_KEY_LEN], message: &[u8]) -> [u8; SIGNATURE_LEN] {
    SigningKey::from_bytes(secret).sign(message).to_bytes()
}

/// Takes a 32-byte secret and a message; returns the signature in base58.
pub fn sign_b58(secret: &[u8; SECRET_KEY_LEN], message: &[u8]) -> String {
    base58::encode(&sign_bytes(secret, message))
}

/// Takes a 32-byte secret; returns the public key in base58.
pub fn public_key_b58(secret: &[u8; SECRET_KEY_LEN]) -> String {
    base58::encode(SigningKey::from_bytes(secret).verifying_key().as_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    // RFC 8032 test vector 1 (empty message).
    const SK: &str = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60";
    const PK: &str = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a";
    const SIG: &str = "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b";

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len() / 2)
            .map(|i| u8::from_str_radix(&s[2 * i..2 * i + 2], 16).unwrap())
            .collect()
    }

    #[test]
    fn rfc8032_vector() {
        let sk: [u8; 32] = unhex(SK).try_into().unwrap();
        assert_eq!(sign_bytes(&sk, b"").to_vec(), unhex(SIG));
        assert_eq!(public_key_b58(&sk), base58::encode(&unhex(PK)));
        assert_eq!(sign_b58(&sk, b""), base58::encode(&unhex(SIG)));
    }
}
