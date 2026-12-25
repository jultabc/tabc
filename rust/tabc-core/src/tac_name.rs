//! Which text can be the name of a tac, and what makes two of them the same name.

use crate::text::strip;
use crate::unicode_14;
use icu_casemap::CaseMapper;
use icu_normalizer::ComposingNormalizer;
use icu_properties::props::GeneralCategory;
use icu_properties::CodePointMapData;

/// Why nothing, or white space alone, is no name.
pub const NO_NAME: &str = "a tac name must be text with at least one visible character";

/// Takes text; returns the name it gives a tac, which is the text without the white space around
/// it, or why it cannot be one. A character that Unicode 14 does not have counts as unassigned.
pub fn check(text: &str) -> Result<&str, &'static str> {
    let name = strip(text);
    if name.is_empty() {
        return Err(NO_NAME);
    }
    let categories = CodePointMapData::<GeneralCategory>::new();
    let is_invisible = |c| {
        matches!(
            categories.get(c),
            GeneralCategory::Control
                | GeneralCategory::Format
                | GeneralCategory::Surrogate
                | GeneralCategory::PrivateUse
                | GeneralCategory::Unassigned
        )
    };
    if name
        .chars()
        .any(|c| is_invisible(c) || unicode_14::is_newer(c))
    {
        return Err(
            "a tac name must not contain control, format, surrogate, private-use or unassigned \
             characters",
        );
    }
    if name.chars().any(|c| c != ' ' && c.is_whitespace()) {
        return Err("a tac name must use ordinary spaces between words");
    }
    Ok(name)
}

/// Takes a name; returns what it is compared by: composed (NFC), case folded, composed again.
/// Two names are the same when these are equal. A full-width letter stays another letter.
pub fn key(name: &str) -> String {
    let nfc = ComposingNormalizer::new_nfc();
    let composed = nfc.normalize(name);
    let folded = fold(&composed);
    nfc.normalize(&folded).into_owned()
}

/// Whether folding a character needs no tables: ASCII, or a Hangul syllable, which stays as it is.
fn is_simple(c: char) -> bool {
    c.is_ascii() || ('\u{ac00}'..='\u{d7a3}').contains(&c)
}

/// Takes text; returns it with every character case folded (full folding, no language's own).
fn fold(text: &str) -> String {
    let mapper = CaseMapper::new();
    let mut folded = String::with_capacity(text.len());
    let mut rest = text;
    while !rest.is_empty() {
        let simple = rest.find(|c| !is_simple(c)).unwrap_or(rest.len());
        folded.push_str(&rest[..simple]);
        rest = &rest[simple..];
        let tables = rest.find(is_simple).unwrap_or(rest.len());
        folded.push_str(&mapper.fold_string(&rest[..tables]));
        rest = &rest[tables..];
    }
    folded.make_ascii_lowercase();
    folded
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_key_joins_case_and_composition_and_nothing_else() {
        for (one, two) in [
            ("Topic", "tOPIC"),
            ("caf\u{e9}", "CAFE\u{301}"),
            ("stra\u{df}e", "STRASSE"),
            ("\u{ac00}", "\u{1100}\u{1161}"),
            ("\u{1fd3}", "\u{390}"),
        ] {
            assert_eq!(key(one), key(two), "{one:?} {two:?}");
        }
        for (one, two) in [
            ("TEAM", "\u{ff34}\u{ff25}\u{ff21}\u{ff2d}"),
            ("a b", "a  b"),
            ("i", "\u{131}"),
        ] {
            assert_ne!(key(one), key(two), "{one:?} {two:?}");
        }
        assert_eq!(key(""), "");
    }

    #[test]
    fn a_name_is_text_that_shows_with_plain_spaces() {
        for (text, name) in [
            (" a b\u{3000}", "a b"),
            ("\u{ac00}", "\u{ac00}"),
            ("\u{1c}x", "x"),
        ] {
            assert_eq!(check(text), Ok(name), "{text:?}");
        }
        for (text, why) in [
            ("", "at least one"),
            (" \u{1f}\u{3000}", "at least one"),
            ("a\tb", "must not contain"),
            ("a\u{200b}", "must not contain"),
            ("a\u{e000}", "must not contain"),
            ("a\u{1c89}", "must not contain"),
            ("a\u{3000}b", "ordinary spaces"),
        ] {
            assert!(check(text).unwrap_err().contains(why), "{text:?}");
        }
    }
}
