//! Node key files: where they are, reading them and making a new one.

use crate::consts::{KEY_FILE_PREFIX, SECRET_KEY_LEN};
use crate::error::CoreError;
use crate::{new_file, random};
use std::path::{Path, PathBuf};

/// Whether a node id is non-empty and only ASCII letters, digits, '-' or '_'.
pub fn is_safe_node_id(node: &str) -> bool {
    !node.is_empty()
        && node
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

/// Takes a home directory and node id; returns the key file path, or an error
/// for an unsafe node id.
pub fn key_path(home: &Path, node: &str) -> Result<PathBuf, CoreError> {
    if !is_safe_node_id(node) {
        return Err(CoreError::UnsafeNodeId(node.to_string()));
    }
    Ok(home.join(format!("{KEY_FILE_PREFIX}{node}")))
}

/// Takes raw key file bytes; returns the 32-byte secret, or an error for any
/// other length.
pub fn parse_secret(raw: &[u8]) -> Result<[u8; SECRET_KEY_LEN], CoreError> {
    <[u8; SECRET_KEY_LEN]>::try_from(raw).map_err(|_| CoreError::KeyLength(raw.len()))
}

/// Reads the key file of a node under a home directory; returns the 32-byte
/// secret. A missing or unreadable file is an error; file mode is not checked.
pub fn read_secret(home: &Path, node: &str) -> Result<[u8; SECRET_KEY_LEN], CoreError> {
    let path = key_path(home, node)?;
    let raw = std::fs::read(&path).map_err(|e| CoreError::KeyUnreadable(e.to_string()))?;
    parse_secret(&raw)
}

/// Makes a new key file for a node that has none, for its owner only. A file that is there is not
/// touched.
pub fn ensure(home: &Path, node: &str) -> Result<(), CoreError> {
    let path = key_path(home, node)?;
    if path.exists() {
        return Ok(());
    }
    random::bytes::<SECRET_KEY_LEN>()
        .and_then(|secret| new_file::make(&path, &secret))
        .map_err(|e| CoreError::KeyNotMade(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn node_ids() {
        assert!(is_safe_node_id("a-b_C9"));
        for bad in ["", "a b", "a/b", "../x", "a.b", "a\n", "а"] {
            assert!(!is_safe_node_id(bad), "{bad:?}");
        }
    }

    #[test]
    fn path_shape() {
        let p = key_path(Path::new("/h"), "n1").unwrap();
        assert_eq!(p, PathBuf::from("/h/.node_key.n1"));
        assert!(key_path(Path::new("/h"), "../x").is_err());
    }

    #[test]
    fn secret_length() {
        assert!(parse_secret(&[1u8; 32]).is_ok());
        for n in [0usize, 31, 33, 64] {
            assert!(parse_secret(&vec![1u8; n]).is_err());
        }
    }

    #[test]
    fn missing_file_is_error_and_not_created() {
        let base = std::env::temp_dir();
        let dir = (0u32..1000)
            .map(|n| base.join(format!("tabc-core-key-test-{}-{n}", std::process::id())))
            .find(|d| std::fs::create_dir(d).is_ok())
            .expect("a new temporary directory can be created within 1000 names");
        assert!(read_secret(&dir, "nokey").is_err());
        assert!(!dir.join(".node_key.nokey").exists());
        std::fs::remove_dir(&dir).unwrap();
    }
}
