//! Text rules shared by settings, paths, tac names and the log.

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

/// Whether `c` is a control character, a line or paragraph separator, or a mark that changes the
/// direction of text.
fn is_hidden(c: char) -> bool {
    c.is_control()
        || matches!(
            c,
            '\u{2028}' | '\u{2029}' | '\u{61c}' | '\u{200e}' | '\u{200f}'
        )
        || ('\u{202a}'..='\u{202e}').contains(&c)
        || ('\u{2066}'..='\u{2069}').contains(&c)
}

/// Takes text from outside and how many characters of it to keep; returns it for one line of a log:
/// hidden characters written as `\u{XXXX}`, and `…` where the rest was cut.
pub fn one_line(text: &str, most: usize) -> String {
    let mut line = String::new();
    for c in text.chars().take(most) {
        match c {
            '\\' => line.push_str("\\\\"),
            c if is_hidden(c) => line.push_str(&format!("\\u{{{:04X}}}", u32::from(c))),
            c => line.push(c),
        }
    }
    if text.chars().nth(most).is_some() {
        line.push('…');
    }
    line
}

/// Takes text of characters up to U+00FF; returns it as Python's `repr` writes it.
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
            c if c.is_control() || matches!(c, '\u{a0}' | '\u{ad}') => {
                written.push_str(&format!("\\x{:02x}", u32::from(c)))
            }
            c => written.push(c),
        }
    }
    written.push(quote);
    written
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repr_of_python() {
        for (text, want) in [
            ("a b", "'a b'"),
            ("it's", "\"it's\""),
            ("'\"", "'\\'\"'"),
            ("\\\t\u{1}\u{a0}é", "'\\\\\\t\\x01\\xa0é'"),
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
