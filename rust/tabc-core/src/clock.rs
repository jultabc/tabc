//! The time on this machine's clock, written as the ledger writes it.

use crate::error::CoreError;
use std::time::{SystemTime, UNIX_EPOCH};

const SECONDS_PER_DAY: i64 = 86_400;

/// How many seconds the clocks of Seoul are ahead of UTC.
const SEOUL_AHEAD: i64 = 9 * 3600;

/// The years a stored time can have.
const YEARS: std::ops::RangeInclusive<i64> = 1..=9999;

/// Takes a time; returns it in whole seconds since 1970, negative before that.
pub fn seconds(at: SystemTime) -> i64 {
    match at.duration_since(UNIX_EPOCH) {
        Ok(after) => after.as_secs() as i64,
        Err(before) => -(before.duration().as_secs() as i64),
    }
}

/// The time now in whole seconds since 1970.
pub fn now() -> i64 {
    seconds(SystemTime::now())
}

/// Takes seconds since 1970; returns how many seconds that moment is from now, negative when it
/// has passed.
pub fn seconds_until(moment: i64) -> f64 {
    let since = match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(after) => after.as_secs_f64(),
        Err(before) => -before.duration().as_secs_f64(),
    };
    moment as f64 - since
}

/// The time so many seconds from now, or `None` past the last year that is written.
pub fn iso_after(seconds: i64) -> Option<String> {
    let moment = now().checked_add(seconds)?;
    is_writable(moment).then(|| iso_utc(moment))
}

/// Whether the year of a moment is one that is written with four digits.
pub fn is_writable(moment: i64) -> bool {
    YEARS.contains(&date_of(moment.div_euclid(SECONDS_PER_DAY)).0)
}

/// The time now: `YYYY-MM-DDTHH:MM:SS+00:00` in UTC.
pub fn now_iso() -> String {
    iso_utc(now())
}

/// The time now in Seoul, as the ledger of the doorbell has it.
pub fn now_iso_seoul() -> String {
    iso_utc(now() + SEOUL_AHEAD).replace("+00:00", "+09:00")
}

/// Takes seconds since 1970; returns that time as `YYYY-MM-DDTHH:MM:SS+00:00` in UTC.
pub fn iso_utc(seconds: i64) -> String {
    let (days, rest) = (
        seconds.div_euclid(SECONDS_PER_DAY),
        seconds.rem_euclid(SECONDS_PER_DAY),
    );
    let (year, month, day) = date_of(days);
    let (hour, minute, second) = (rest / 3600, rest % 3600 / 60, rest % 60);
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}+00:00")
}

/// Takes seconds since 1970; returns that time as `YYYY-MM-DDTHH:MM:SS.mmmZ` in UTC.
pub fn iso_millis(seconds: f64) -> String {
    let millis = (seconds * 1000.0).floor() as i64;
    let whole = iso_utc(millis.div_euclid(1000)).replace("+00:00", "");
    format!("{whole}.{:03}Z", millis.rem_euclid(1000))
}

/// Takes days since 1970-01-01; returns the year, month and day of that date.
pub fn date_of(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let day_of_era = z.rem_euclid(146_097);
    let year_of_era =
        (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let shifted_month = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * shifted_month + 2) / 5 + 1;
    let month = if shifted_month < 10 {
        shifted_month + 3
    } else {
        shifted_month - 9
    };
    (year_of_era + era * 400 + i64::from(month <= 2), month, day)
}

/// Takes a year, a month and a day; returns the days from 1970-01-01 to that date, or `None` when
/// there is no such date.
pub fn days_of(year: i64, month: i64, day: i64) -> Option<i64> {
    let shifted_year = year - i64::from(month <= 2);
    let era = shifted_year.div_euclid(400);
    let year_of_era = shifted_year.rem_euclid(400);
    let shifted_month = (month + 9).rem_euclid(12);
    let day_of_year = (153 * shifted_month + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    let days = era * 146_097 + day_of_era - 719_468;
    (date_of(days) == (year, month, day)).then_some(days)
}

/// The date now in the time zone of this machine, as `YYYYMMDD`.
pub fn local_day() -> Result<String, CoreError> {
    let con = rusqlite::Connection::open_in_memory()?;
    Ok(
        con.query_row("SELECT strftime('%Y%m%d', 'now', 'localtime')", [], |r| {
            r.get(0)
        })?,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn seconds_become_a_date_and_time() {
        for (seconds, want) in [
            (0, "1970-01-01T00:00:00+00:00"),
            (951_782_400, "2000-02-29T00:00:00+00:00"),
            (1_800_000_000, "2027-01-15T08:00:00+00:00"),
            (4_102_444_799, "2099-12-31T23:59:59+00:00"),
            (-1, "1969-12-31T23:59:59+00:00"),
        ] {
            assert_eq!(iso_utc(seconds), want, "{seconds}");
        }
    }

    #[test]
    fn a_date_and_its_days_lead_to_each_other() {
        for days in (-800_000..3_000_000).step_by(97) {
            let (year, month, day) = date_of(days);
            assert_eq!(days_of(year, month, day), Some(days));
        }
        for (year, month, day) in [(2030, 2, 29), (2030, 13, 1), (2030, 0, 1), (2030, 1, 0)] {
            assert_eq!(days_of(year, month, day), None);
        }
    }
}
