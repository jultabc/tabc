//! The doorbell line: one line built from a node's unread senders.

use std::collections::HashSet;
use std::ops::RangeInclusive;
use tabc_core::ledger::UnreadSender;
use tabc_core::text::is_blank;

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

/// The line for a node whose own line cannot be shown.
const RING_FALLBACK: &str = "[dm/tac] {unread} unread";

/// Most characters of a line that is shown.
const SHOWN_MAX: usize = 500;

/// The characters that end a line or change how the text around them is shown.
const NOT_SHOWN: &[RangeInclusive<char>] = &[
    '\u{0}'..='\u{1f}',
    '\u{7f}'..='\u{9f}',
    '\u{2028}'..='\u{2029}',
    '\u{61c}'..='\u{61c}',
    '\u{200e}'..='\u{200f}',
    '\u{202a}'..='\u{202e}',
    '\u{2066}'..='\u{2069}',
];

/// Takes the doorbell line of a node and how many letters it has not opened; returns the line when
/// it can be shown as one line, else one that names the number alone.
pub fn in_one_line(ring: Option<&str>, unopened: i64) -> String {
    let hidden = |c: char| NOT_SHOWN.iter().any(|range| range.contains(&c));
    ring.filter(|text| {
        !is_blank(text) && text.chars().count() <= SHOWN_MAX && !text.contains(hidden)
    })
    .map_or_else(
        || fill(RING_FALLBACK, &[("unread", &unopened.to_string())]),
        String::from,
    )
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
    fn a_line_that_cannot_be_shown_is_replaced() {
        let longest = "x".repeat(SHOWN_MAX);
        for shown in ["x", "한글 🐳", "\u{feff}", &longest] {
            assert_eq!(in_one_line(Some(shown), 2), shown);
        }
        for text in [
            "", " ", "a\nb", "\u{85}", "\u{202e}", "\u{2028}", "\u{61c}", "\u{200f}",
        ] {
            assert_eq!(in_one_line(Some(text), 2), "[dm/tac] 2 unread", "{text:?}");
        }
        assert_eq!(in_one_line(Some(&(longest + "x")), 0), "[dm/tac] 0 unread");
        assert_eq!(in_one_line(None, 0), "[dm/tac] 0 unread");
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
        assert_eq!(catalogue["wait.ring_fallback"], RING_FALLBACK);
    }
}
