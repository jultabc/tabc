//! Text rules shared by settings and paths.

/// Whether Python's `str.isspace` counts `c` as white space.
fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `s` without white space at its start.
pub(crate) fn strip_start(s: &str) -> &str {
    s.trim_start_matches(is_space)
}

/// `s` without white space at its end.
pub(crate) fn strip_end(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// `s` without white space at both ends.
pub(crate) fn strip(s: &str) -> &str {
    strip_end(strip_start(s))
}
