//! The doorbell line: one line built from a node's unread senders.

use std::collections::HashSet;
use tabc_core::ledger::UnreadSender;

/// The line for mail that came to the node alone, and for mail that came through a tac.
const RING: &str = "[dm] {unread} unread · from: {who}";
const RING_TAC: &str = "[tac] {tac} · {unread} unread · from: {who}";

/// Takes the unread senders, latest first; returns the line, one part for each tac or for the
/// mail without a tac, joined by " / ". `None` when there are no senders, or when the latest
/// has no sender name.
pub fn ring_text(senders: &[UnreadSender]) -> Option<String> {
    if senders.first()?.sender.is_empty() {
        return None;
    }
    let mut seen: HashSet<Option<&str>> = HashSet::new();
    let mut parts = Vec::new();
    for item in senders {
        let scope = item.tac_id.as_deref();
        if !seen.insert(scope) {
            continue;
        }
        let unread = item.count.to_string();
        let part = match scope.filter(|s| !s.is_empty()) {
            Some(scope) => {
                let tac = item
                    .tac_name
                    .as_deref()
                    .filter(|n| !n.is_empty())
                    .unwrap_or(scope);
                fill(
                    RING_TAC,
                    &[("tac", tac), ("unread", &unread), ("who", &item.sender)],
                )
            }
            None => fill(RING, &[("unread", &unread), ("who", &item.sender)]),
        };
        parts.push(part);
    }
    Some(parts.join(" / "))
}

/// Takes a template and the values of its `{name}` places; returns the template with each place
/// replaced, in one pass: a value is never read as a place.
fn fill(template: &str, values: &[(&str, &str)]) -> String {
    let mut out = String::new();
    let mut rest = template;
    while let Some(start) = rest.find('{') {
        out.push_str(&rest[..start]);
        rest = &rest[start..];
        let named = values
            .iter()
            .find(|(name, _)| rest[1..].starts_with(&format!("{name}}}")));
        match named {
            Some((name, value)) => {
                out.push_str(value);
                rest = &rest[name.len() + 2..];
            }
            None => {
                out.push('{');
                rest = &rest[1..];
            }
        }
    }
    out.push_str(rest);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::Path;

    fn sender(who: &str, tac: Option<(&str, Option<&str>)>, count: i64) -> UnreadSender {
        UnreadSender {
            sender: who.to_string(),
            tac_id: tac.map(|(id, _)| id.to_string()),
            tac_name: tac.and_then(|(_, name)| name).map(String::from),
            count,
        }
    }

    #[test]
    fn one_part_for_each_scope() {
        let senders = [
            sender("b", None, 2),
            sender("c", Some(("t1", Some("topic"))), 1),
            sender("d", None, 5),
            sender("e", Some(("t2", None)), 3),
        ];
        let want = "[dm] 2 unread · from: b / [tac] topic · 1 unread · from: c / \
                    [tac] t2 · 3 unread · from: e";
        assert_eq!(ring_text(&senders).as_deref(), Some(want));
        assert_eq!(ring_text(&[]), None);
        assert_eq!(ring_text(&[sender("", None, 1)]), None);
    }

    #[test]
    fn a_value_is_not_read_as_a_place() {
        assert_eq!(fill("{a} {b}", &[("a", "{b}"), ("b", "x")]), "{b} x");
        assert_eq!(fill("{c} {", &[("a", "1")]), "{c} {");
    }

    #[test]
    fn the_lines_are_those_of_the_catalogue() {
        let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tabus/locales/en.json");
        let catalogue: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
        assert_eq!(catalogue["doorbell.ring"], RING);
        assert_eq!(catalogue["doorbell.ring_tac"], RING_TAC);
    }
}
