//! The file that tells a waiting session how much unopened mail its node has: where it is and what
//! its one line says.

use crate::canonical::hex_sha256;
use std::path::{Path, PathBuf};

/// The directory below the state directory that holds one directory for each port.
pub const DIR_NAME: &str = "wake";

/// The rules of the line.
const VERSION: &str = "v4";

/// How many characters of the hash of a node name its file has.
const NAME_CHARS: usize = 32;

/// Takes the state directory and the port of a tabd; returns the directory of its files.
pub fn port_dir(state_dir: &Path, port: u16) -> PathBuf {
    state_dir.join(DIR_NAME).join(port.to_string())
}

/// The name of the file of a node.
pub fn file_name(node: &str) -> String {
    let mut name = hex_sha256(node);
    name.truncate(NAME_CHARS);
    name
}

/// One count of a node's mail. `boot`: the mark of one start of tabd. `seq`: how often it had counted
/// for the node since then. `unread`: the letters not opened.
#[derive(Clone, Debug, PartialEq)]
pub struct Marker {
    pub boot: String,
    pub seq: u64,
    pub unread: u64,
}

impl Marker {
    /// Takes the doorbell line of the node; returns what its file holds.
    pub fn line(&self, ring: &str) -> String {
        let Marker { boot, seq, unread } = self;
        format!("{VERSION} {boot} {seq} {unread} {ring}\n")
    }

    /// Takes what a file holds; returns the count and the doorbell line, or `None` unless it is just
    /// one line that `line` makes.
    pub fn read(text: &str) -> Option<(Marker, &str)> {
        let line = text
            .strip_suffix('\n')
            .filter(|line| !line.contains('\n'))?;
        let mut parts = line.splitn(5, ' ');
        let mut part = || parts.next().filter(|part| !part.is_empty());
        let version = part()?;
        let boot = part()?.to_string();
        let mut number = || part()?.parse().ok();
        let (seq, unread) = (number()?, number()?);
        let ring = part()?;
        (version == VERSION).then_some((Marker { boot, seq, unread }, ring))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_is_read_as_it_was_written() {
        let marker = Marker {
            boot: "b1".to_string(),
            seq: 7,
            unread: 2,
        };
        let line = marker.line("[dm] 2 unread \u{b7} from: a");
        assert_eq!(line, "v4 b1 7 2 [dm] 2 unread \u{b7} from: a\n");
        let read = Some((marker, "[dm] 2 unread \u{b7} from: a"));
        assert_eq!(Marker::read(&line), read);
        for text in [
            "",
            "\n",
            "v4 b1 7 2 x",
            "v4 b1 7 2 x\n\n",
            "v4 b1 7 2 \n",
            "v4 b1 7 2\n",
            "v3 b1 7 2 x\n",
            "v4  7 2 x\n",
            "v4 b1 -7 2 x\n",
            "v4 b1 7 2.0 x\n",
            " v4 b1 7 2 x\n",
        ] {
            assert_eq!(Marker::read(text), None, "{text:?}");
        }
    }
}
