//! The time a message expires, as a sender writes it.

use crate::clock;

const MINUTE: i64 = 60;
const HOUR: i64 = 60 * MINUTE;

/// Takes a time as `moment` reads it; returns it in UTC without its fraction, as the ledger writes
/// times. `None` for any other text.
pub fn in_utc(text: &str) -> Option<String> {
    moment(text).map(clock::iso_utc)
}

/// Takes `YYYY-MM-DD`, `T` or a blank, `HH:MM` or `HH:MM:SS` with or without a fraction, and `Z`
/// or `+HH:MM` or `-HH:MM`; returns that moment in whole seconds since 1970. `None` for any
/// other text, and for a year outside 1 to 9999.
pub fn moment(text: &str) -> Option<i64> {
    let mut rest = text.as_bytes();
    let year = digits(&mut rest, 4)?;
    let month = after(&mut rest, b"-", 2)?;
    let day = after(&mut rest, b"-", 2)?;
    let hour = after(&mut rest, b"T ", 2)?;
    let minute = after(&mut rest, b":", 2)?;
    let mut second = 0;
    if rest.first() == Some(&b':') {
        second = after(&mut rest, b":", 2)?;
        if rest.first() == Some(&b'.') {
            let size = rest[1..].iter().take_while(|b| b.is_ascii_digit()).count();
            rest = rest[1 + size..].into();
            (size > 0).then_some(())?;
        }
    }
    let offset = match rest {
        b"Z" => 0,
        _ => {
            let sign = if rest.first() == Some(&b'-') { -1 } else { 1 };
            let hours = after(&mut rest, b"+-", 2)?;
            let minutes = after(&mut rest, b":", 2)?;
            (rest.is_empty() && hours < 24 && minutes < 60).then_some(())?;
            sign * (hours * HOUR + minutes * MINUTE)
        }
    };
    let days = clock::days_of(year, month, day)?;
    (hour < 24 && minute < 60 && second < 60).then_some(())?;
    let moment = days * 24 * HOUR + hour * HOUR + minute * MINUTE + second - offset;
    clock::is_writable(moment).then_some(moment)
}

/// Takes the next byte, which must be one of `marks`, and the number of `size` digits after it.
fn after(rest: &mut &[u8], marks: &[u8], size: usize) -> Option<i64> {
    let (first, more) = rest.split_first()?;
    marks.contains(first).then_some(())?;
    *rest = more;
    digits(rest, size)
}

/// Takes the next `size` bytes, all digits, as a number.
fn digits(rest: &mut &[u8], size: usize) -> Option<i64> {
    let taken = rest.get(..size)?;
    *rest = &rest[size..];
    taken.iter().try_fold(0, |value, b| {
        b.is_ascii_digit().then(|| value * 10 + i64::from(b - b'0'))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_time_with_its_zone_is_read() {
        for (text, want) in [
            ("2030-01-01T00:00:00Z", "2030-01-01T00:00:00+00:00"),
            ("2030-01-01 00:00+00:00", "2030-01-01T00:00:00+00:00"),
            ("2030-01-01T00:00:00+09:00", "2029-12-31T15:00:00+00:00"),
            (
                "2028-02-29T23:59:59.999999999-00:30",
                "2028-03-01T00:29:59+00:00",
            ),
            ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00"),
            ("9999-12-31T23:59:59Z", "9999-12-31T23:59:59+00:00"),
        ] {
            assert_eq!(in_utc(text).as_deref(), Some(want), "{text}");
        }
    }

    #[test]
    fn any_other_text_is_not() {
        for text in [
            "",
            "soon",
            "2030-01-01",
            "2030-01-01T00:00:00",
            "2030-01-01T00:00:00z",
            " 2030-01-01T00:00:00Z",
            "2030-01-01T00:00:00Z ",
            "20300101T000000Z",
            "2030-01-01x00:00:00Z",
            "2030-01-01T00:00:00,5Z",
            "2030-01-01T00:00:00.Z",
            "2030-01-01T00Z",
            "2030-01-01T00:00:00+09",
            "2030-01-01T00:00:00+09:00:30",
            "2030-01-01T00:00:00+24:00",
            "2030-01-01T00:00:00+00:60",
            "2030-01-01T24:00:00Z",
            "2030-01-01T00:60:00Z",
            "2030-01-01T00:00:60Z",
            "2030-02-29T00:00:00Z",
            "2030-13-01T00:00:00Z",
            "2030-00-01T00:00:00Z",
            "2030-01-00T00:00:00Z",
            "0000-01-01T00:00:00Z",
            "0001-01-01T00:00:00+09:00",
            "9999-12-31T23:59:59-00:01",
            "+030-01-01T00:00:00Z",
            "２030-01-01T00:00:00Z",
        ] {
            assert_eq!(in_utc(text), None, "{text}");
        }
    }
}
