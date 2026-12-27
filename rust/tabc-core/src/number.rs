//! Whole numbers as Python's `int` reads them.

/// Most digits a whole number may be written with, the zeros before it included.
const WHOLE_NUMBER_DIGITS_MAX: usize = 4300;

/// Takes text; returns the whole number it writes: an optional sign, then up to
/// `WHOLE_NUMBER_DIGITS_MAX` digits that may be joined by single `_`. A value past the range of
/// `i64` is held at its end.
pub fn whole_number(text: &str) -> Option<i64> {
    let (negative, digits) = match text.as_bytes().first()? {
        b'-' => (true, &text[1..]),
        b'+' => (false, &text[1..]),
        _ => (false, text),
    };
    let groups: Vec<&str> = digits.split('_').collect();
    let all_digits = groups
        .iter()
        .all(|group| !group.is_empty() && group.bytes().all(|b| b.is_ascii_digit()));
    let digits = groups.concat();
    if !all_digits || digits.len() > WHOLE_NUMBER_DIGITS_MAX {
        return None;
    }
    let value = digits.bytes().fold(0_i64, |value, digit| {
        value
            .saturating_mul(10)
            .saturating_add(i64::from(digit - b'0'))
    });
    Some(if negative { -value } else { value })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn whole_numbers_are_the_ones_int_reads() {
        let yes = [
            ("5", 5),
            ("+5", 5),
            ("-5", -5),
            ("0_1", 1),
            ("1_0", 10),
            ("007", 7),
        ];
        for (text, want) in yes {
            assert_eq!(whole_number(text), Some(want), "{text}");
        }
        for text in [
            "", "+", "_1", "1_", "1__0", "+_1", "1.0", "0x1", " 1", "1e2", "٣",
        ] {
            assert_eq!(whole_number(text), None, "{text}");
        }
        assert_eq!(whole_number(&"9".repeat(30)), Some(i64::MAX));
        let zeros = "0".repeat(WHOLE_NUMBER_DIGITS_MAX - 1);
        assert_eq!(whole_number(&format!("+{zeros}_1")), Some(1));
        assert_eq!(whole_number(&format!("{zeros}01")), None);
        assert_eq!(
            whole_number(&format!("-{}", "9".repeat(30))),
            Some(-i64::MAX)
        );
    }
}
