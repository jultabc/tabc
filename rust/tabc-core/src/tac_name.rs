//! What makes two tac names the same name.

use icu_casemap::CaseMapper;
use icu_normalizer::ComposingNormalizer;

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
}
