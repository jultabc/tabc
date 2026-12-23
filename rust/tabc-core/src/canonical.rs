//! Canonical request bytes that a node signature covers.

use crate::consts::{CANONICAL_SEPARATOR, SHA256_HEX_LEN};
use sha2::{Digest, Sha256};

/// The SHA-256 of a text in lowercase hex.
pub fn hex_sha256(text: &str) -> String {
    let digest = Sha256::digest(text.as_bytes());
    let mut out = String::with_capacity(SHA256_HEX_LEN);
    for b in digest {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

/// Takes node, method, path, body (None = no body) and ts text; returns the
/// sha256 hex of each, joined by newline, as bytes. None and "" hash alike.
pub fn canonical_request(
    node: &str,
    method: &str,
    path: &str,
    body: Option<&str>,
    ts: &str,
) -> Vec<u8> {
    let fields = [
        hex_sha256(node),
        hex_sha256(method),
        hex_sha256(path),
        hex_sha256(body.unwrap_or("")),
        hex_sha256(ts),
    ];
    fields.join(CANONICAL_SEPARATOR).into_bytes()
}

#[cfg(test)]
mod tests {
    use super::*;

    const EMPTY_SHA: &str = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

    #[test]
    fn none_equals_empty_body() {
        assert_eq!(
            canonical_request("n", "GET", "/p", None, "1"),
            canonical_request("n", "GET", "/p", Some(""), "1")
        );
    }

    #[test]
    fn ts_text_matters() {
        assert_ne!(
            canonical_request("n", "GET", "/p", None, "123"),
            canonical_request("n", "GET", "/p", None, "0123")
        );
    }

    #[test]
    fn shape() {
        let c = String::from_utf8(canonical_request("", "", "", None, "")).unwrap();
        let parts: Vec<&str> = c.split('\n').collect();
        assert_eq!(parts.len(), 5);
        assert!(parts.iter().all(|p| *p == EMPTY_SHA));
    }
}
