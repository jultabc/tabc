//! JSON text in the form Python's `json.dumps` writes it, which is how the ledger keeps it.

/// The most lists and objects that may be inside one another.
pub const DEEPEST: usize = 500;

/// The JSON text of `written`, which must be valid JSON, as Python writes the value it reads from
/// it; `None` when it is nested deeper than `DEEPEST`.
pub fn dumps(written: &str) -> Option<String> {
    Reader { rest: written }.value(DEEPEST)
}

/// What is left of a valid JSON text.
struct Reader<'a> {
    rest: &'a str,
}

impl<'a> Reader<'a> {
    /// The next byte after white space; it stays there.
    fn peek(&mut self) -> u8 {
        self.rest = self.rest.trim_start();
        self.rest.as_bytes()[0]
    }

    /// Takes so many bytes away.
    fn take(&mut self, size: usize) -> &'a str {
        let (taken, rest) = self.rest.split_at(size);
        self.rest = rest;
        taken
    }

    fn value(&mut self, deeper: usize) -> Option<String> {
        match self.peek() {
            b'"' => Some(string(&self.units())),
            b'[' => self.array(deeper.checked_sub(1)?),
            b'{' => self.object(deeper.checked_sub(1)?),
            _ => {
                let end = self
                    .rest
                    .find(|c: char| c.is_ascii_whitespace() || ",]}".contains(c))
                    .unwrap_or(self.rest.len());
                Some(plain(self.take(end)))
            }
        }
    }

    /// Reads the parts of a list or an object up to the byte that ends it.
    fn parts(&mut self, end: u8, mut part: impl FnMut(&mut Self) -> Option<()>) -> Option<()> {
        self.take(1);
        while self.peek() != end {
            part(self)?;
            if self.peek() == b',' {
                self.take(1);
            }
        }
        self.take(1);
        Some(())
    }

    fn array(&mut self, deeper: usize) -> Option<String> {
        let mut items = Vec::new();
        self.parts(b']', |reader| {
            items.push(reader.value(deeper)?);
            Some(())
        })?;
        Some(format!("[{}]", items.join(", ")))
    }

    /// Of a name that comes twice the first place and the last value count.
    fn object(&mut self, deeper: usize) -> Option<String> {
        let mut names = std::collections::HashMap::new();
        let mut fields: Vec<(String, String)> = Vec::new();
        self.parts(b'}', |reader| {
            let name = string(&reader.units());
            reader.peek();
            reader.take(1);
            let value = reader.value(deeper)?;
            let place = *names.entry(name.clone()).or_insert(fields.len());
            match fields.get_mut(place) {
                Some(field) => field.1 = value,
                None => fields.push((name, value)),
            }
            Some(())
        })?;
        let fields: Vec<String> = fields.iter().map(|(n, v)| format!("{n}: {v}")).collect();
        Some(format!("{{{}}}", fields.join(", ")))
    }

    /// Reads a string; returns its UTF-16 units, where half of a surrogate pair may be alone.
    fn units(&mut self) -> Vec<u16> {
        self.peek();
        self.take(1);
        let mut units = Vec::new();
        loop {
            let plain = self.rest.find(['"', '\\']).unwrap_or(self.rest.len());
            units.extend(self.take(plain).encode_utf16());
            if self.take(1) == "\"" {
                return units;
            }
            units.push(match self.take(1) {
                "b" => 0x08,
                "f" => 0x0c,
                "n" => 0x0a,
                "r" => 0x0d,
                "t" => 0x09,
                "u" => u16::from_str_radix(self.take(4), 16).unwrap_or_default(),
                same => u16::from(same.as_bytes()[0]),
            });
        }
    }
}

fn string(units: &[u16]) -> String {
    let mut text = String::from("\"");
    for unit in units {
        match unit {
            0x22 => text.push_str("\\\""),
            0x5c => text.push_str("\\\\"),
            0x08 => text.push_str("\\b"),
            0x0c => text.push_str("\\f"),
            0x0a => text.push_str("\\n"),
            0x0d => text.push_str("\\r"),
            0x09 => text.push_str("\\t"),
            0x20..=0x7e => text.push(char::from(*unit as u8)),
            other => text.push_str(&format!("\\u{other:04x}")),
        }
    }
    text.push('"');
    text
}

/// Takes a number, `true`, `false` or `null`. A number without a fraction or an exponent keeps its
/// digits; any other is the nearest double.
fn plain(written: &str) -> String {
    let number = written.starts_with(|c: char| c == '-' || c.is_ascii_digit());
    if !number {
        return written.to_string();
    }
    if !written.contains(['.', 'e', 'E']) {
        return if written == "-0" { "0" } else { written }.to_string();
    }
    double(written.parse().unwrap_or(f64::NAN))
}

/// The powers of ten from which and up to which Python writes a double without an exponent.
const WITHOUT_EXPONENT: std::ops::Range<f64> = 1e-4..1e16;

/// A double as Python's `repr` writes it.
fn double(value: f64) -> String {
    if value.is_infinite() {
        return if value > 0.0 { "Infinity" } else { "-Infinity" }.to_string();
    }
    if value == 0.0 || WITHOUT_EXPONENT.contains(&value.abs()) {
        return format!("{value:?}");
    }
    let text = format!("{value:e}");
    let (digits, exponent) = text.split_once('e').unwrap_or((&text, "0"));
    let (sign, size) = match exponent.strip_prefix('-') {
        Some(size) => ('-', size),
        None => ('+', exponent),
    };
    format!("{digits}e{sign}{size:0>2}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn written_as_python_writes_it() {
        for (written, want) in [
            (r#" { "b" : [ 1 , 2.50 , {} , [ ] ] , "a" : null } "#, r#"{"b": [1, 2.5, {}, []], "a": null}"#),
            (r#"{"a": 1, "b": 2, "\u0061": 3}"#, r#"{"a": 3, "b": 2}"#),
            ("\"é🐳\u{7f}\\/\\ud83d\\\"\\\\\\n\"", r#""\u00e9\ud83d\udc33\u007f/\ud83d\"\\\n""#),
            ("[-0, -0.0, 0e5, 1E5, 1e15, 1e16, 0.0001, 0.00001, 1.5e-7, 1e999, -1e999, 1e100]",
             "[0, -0.0, 0.0, 100000.0, 1000000000000000.0, 1e+16, 0.0001, 1e-05, 1.5e-07, Infinity, -Infinity, 1e+100]"),
            ("123456789012345678901234567890", "123456789012345678901234567890"),
            ("true", "true"),
        ] {
            assert_eq!(dumps(written).unwrap(), want);
        }
    }

    #[test]
    fn too_deep() {
        let nested = |depth: usize| "[".repeat(depth) + &"]".repeat(depth);
        assert_eq!(dumps(&nested(DEEPEST)).unwrap(), nested(DEEPEST));
        assert_eq!(dumps(&nested(DEEPEST + 1)), None);
    }
}
