//! Text rules shared by settings, paths, tac names, the log and what the commands print.

use crate::unicode_14::category;
use icu_properties::props::GeneralCategory;

/// Whether Python's `str.isspace` counts `c` as white space.
fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Whether `s` holds nothing but white space.
pub fn is_blank(s: &str) -> bool {
    s.chars().all(is_space)
}

/// `s` without white space at its start.
pub fn strip_start(s: &str) -> &str {
    s.trim_start_matches(is_space)
}

/// `s` without white space at its end.
pub fn strip_end(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// `s` without white space at both ends.
pub fn strip(s: &str) -> &str {
    strip_end(strip_start(s))
}

/// Takes text; returns its lines the way Python's `str.splitlines` cuts them.
pub fn lines(text: &str) -> Vec<&str> {
    const CUTS: &str = "\n\r\u{b}\u{c}\u{1c}\u{1d}\u{1e}\u{85}\u{2028}\u{2029}";
    let mut lines = Vec::new();
    let (mut start, mut chars) = (0, text.char_indices().peekable());
    while let Some((i, c)) = chars.next() {
        if !CUTS.contains(c) {
            continue;
        }
        lines.push(&text[start..i]);
        start = i + c.len_utf8();
        if c == '\r' && chars.peek().is_some_and(|(_, next)| *next == '\n') {
            chars.next();
            start += 1;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Whether `c` is a control character, a line or paragraph separator, or a mark that changes the
/// direction of text.
pub fn is_hidden(c: char) -> bool {
    c.is_control()
        || matches!(
            c,
            '\u{2028}' | '\u{2029}' | '\u{61c}' | '\u{200e}' | '\u{200f}'
        )
        || ('\u{202a}'..='\u{202e}').contains(&c)
        || ('\u{2066}'..='\u{2069}').contains(&c)
}

/// The number of a character as `\u{XXXX}`.
pub fn numbered(c: char) -> String {
    format!("\\u{{{:04X}}}", u32::from(c))
}

/// Takes text from outside and how many characters of it to keep; returns it for one line of a log:
/// hidden characters written as `\u{XXXX}`, and `…` where the rest was cut.
pub fn one_line(text: &str, most: usize) -> String {
    let mut line = String::new();
    for c in text.chars().take(most) {
        match c {
            '\\' => line.push_str("\\\\"),
            c if is_hidden(c) => line.push_str(&numbered(c)),
            c => line.push(c),
        }
    }
    if text.chars().nth(most).is_some() {
        line.push('…');
    }
    line
}

/// Whether Python's `str.isprintable` counts `c` as printable.
fn is_printable(c: char) -> bool {
    c == ' '
        || !matches!(
            category(c),
            GeneralCategory::Control
                | GeneralCategory::Format
                | GeneralCategory::Surrogate
                | GeneralCategory::PrivateUse
                | GeneralCategory::Unassigned
                | GeneralCategory::LineSeparator
                | GeneralCategory::ParagraphSeparator
                | GeneralCategory::SpaceSeparator
        )
}

/// Takes text; returns it as Python's `repr` writes it.
pub fn python_repr(text: &str) -> String {
    let quote = match text.contains('\'') && !text.contains('"') {
        true => '"',
        false => '\'',
    };
    let mut written = String::from(quote);
    for c in text.chars() {
        match c {
            '\n' => written.push_str("\\n"),
            '\r' => written.push_str("\\r"),
            '\t' => written.push_str("\\t"),
            c if c == '\\' || c == quote => written.extend(['\\', c]),
            c if is_printable(c) => written.push(c),
            c => written.push_str(&match u32::from(c) {
                code @ ..=0xff => format!("\\x{code:02x}"),
                code @ ..=0xffff => format!("\\u{code:04x}"),
                code => format!("\\U{code:08x}"),
            }),
        }
    }
    written.push(quote);
    written
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lines_are_cut_where_python_cuts_them() {
        assert_eq!(lines("a\nb\r\nc\rd\u{2028}e"), ["a", "b", "c", "d", "e"]);
        assert_eq!(lines("a\n\nb\n"), ["a", "", "b"]);
        assert!(lines("").is_empty());
    }

    #[test]
    fn repr_of_python() {
        for (text, want) in [
            ("a b", "'a b'"),
            ("it's", "\"it's\""),
            ("'\"", "'\\'\"'"),
            ("\\\t\u{1}\u{a0}é", "'\\\\\\t\\x01\\xa0é'"),
            ("한\u{2028}\u{ad}\u{e000}🐳", "'한\\u2028\\xad\\ue000🐳'"),
            (
                "\u{e0001}\u{105c9}\u{3000}",
                "'\\U000e0001\\U000105c9\\u3000'",
            ),
        ] {
            assert_eq!(python_repr(text), want);
        }
    }

    #[test]
    fn a_line_shows_what_is_hidden_and_where_it_was_cut() {
        for (text, want) in [
            ("한글 a", "한글 a"),
            ("a\nb\u{202e}c", "a\\u{000A}b\\u{202E}c"),
            ("\u{85}\u{2028}\u{2069}", "\\u{0085}\\u{2028}\\u{2069}"),
            ("a\\u{000A}", "a\\\\u{00…"),
            ("123456", "123456"),
            ("1234567", "123456…"),
        ] {
            assert_eq!(one_line(text, 6), want, "{text:?}");
        }
    }

    #[test]
    fn every_character_that_breaks_or_turns_a_line_is_hidden() {
        let hidden =
            "\0\n\u{1f}\u{7f}\u{85}\u{9f}\u{61c}\u{200e}\u{200f}\u{2028}\u{2029}\u{202a}\u{202b}\
                      \u{202c}\u{202d}\u{202e}\u{2066}\u{2067}\u{2068}\u{2069}";
        for c in hidden.chars() {
            assert!(is_hidden(c), "{c:?}");
        }
        for c in " ~\u{a0}\u{61b}\u{61d}\u{200d}\u{2010}\u{2027}\u{202f}\u{2065}\u{206a}".chars() {
            assert!(!is_hidden(c), "{c:?}");
        }
    }
}
