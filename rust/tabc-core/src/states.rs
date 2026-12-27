//! The delivery states, grouped by what they mean to a reader.

/// The states counted as unread: listings, status and the doorbell.
pub const UNREAD: &[&str] = &[ACCEPTED, CLAIMED, INJECTED];

/// The unread states not yet opened; they block a send and wake a waiting session.
pub const UNOPENED: &[&str] = &[ACCEPTED, CLAIMED];

/// The state of a new delivery, and of one that was handed out and not yet opened.
pub const ACCEPTED: &str = "ACCEPTED";
pub const CLAIMED: &str = "CLAIMED";

/// The state of a delivery that was opened and not yet marked read.
pub const INJECTED: &str = "INJECTED";

/// The state of a message that was marked read.
pub const READ: &str = "READ";
/// The state of one that is done.
const PROCESSED: &str = "PROCESSED";
/// The states of a message that was dealt with.
pub const SETTLED: &[&str] = &[READ, PROCESSED];

/// The states a message reaches once it was opened, in the order they follow each other.
pub const OPENED: &[&str] = &[INJECTED, READ, PROCESSED];

/// The state of a delivery that is not handed out: too many tries, or a message with a fault.
pub const DEAD: &str = "DEAD";
pub const QUARANTINED: &str = "QUARANTINED";

/// What an answer calls a settled message whose body was changed. No delivery is stored with it.
pub const TAMPERED: &str = "TAMPERED";

/// The states a node may set: each, the one state it follows, and the column of its time.
pub const TRANSITIONS: &[(&str, &str, &str)] = &[
    (INJECTED, CLAIMED, "injected_at"),
    (READ, INJECTED, "read_at"),
    (PROCESSED, READ, "processed_at"),
];

/// Takes states; returns them as the body of an SQL list: `'ACCEPTED','CLAIMED'`.
pub fn sql_list(states: &[&str]) -> String {
    states
        .iter()
        .map(|s| format!("'{s}'"))
        .collect::<Vec<_>>()
        .join(",")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::Path;

    #[test]
    fn a_list_is_quoted_and_comma_separated() {
        assert_eq!(sql_list(UNOPENED), "'ACCEPTED','CLAIMED'");
        assert_eq!(sql_list(&[]), "");
    }

    /// Every `.rs` file under `dir` that is not `states.rs`, with its text.
    fn sources(dir: &Path, found: &mut Vec<(String, String)>) {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                sources(&path, found);
            } else if path.extension().is_some_and(|e| e == "rs")
                && path.file_name().is_some_and(|n| n != "states.rs")
            {
                found.push((
                    path.display().to_string(),
                    fs::read_to_string(&path).unwrap(),
                ));
            }
        }
    }

    #[test]
    fn no_other_source_writes_a_state_as_text() {
        let manifest = Path::new(env!("CARGO_MANIFEST_DIR"));
        let mut found = Vec::new();
        for src in [
            manifest.join("src"),
            manifest.join("../tabd/src"),
            manifest.join("../tabc/src"),
        ] {
            sources(&src, &mut found);
        }
        assert!(found.len() > 10, "no sources were found");
        for (path, text) in found {
            for state in ["ACCEPTED", "CLAIMED", "INJECTED"] {
                for quoted in [format!("\"{state}\""), format!("'{state}'")] {
                    assert!(!text.contains(&quoted), "{path} writes {quoted}");
                }
            }
        }
    }
}
