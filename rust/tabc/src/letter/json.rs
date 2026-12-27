//! JSON read strictly: a key only once in an object, numbers of a known size, and only characters
//! that UTF-8 can write.

use super::rules::quoted;
use serde_json::{Map, Number, Value};
use std::iter::Peekable;
use std::str::Chars;

/// The characters JSON allows between its parts.
pub const BLANKS: [char; 4] = [' ', '\t', '\r', '\n'];

const MAX_NUMBER_CHARS: usize = 32;
/// The largest whole number a 64-bit float holds with all before it.
const MAX_WHOLE: i64 = (1 << 53) - 1;

/// The words that Python's JSON takes for numbers.
const NO_NUMBERS: [&str; 3] = ["NaN", "Infinity", "-Infinity"];

/// Reads the brackets, keys and texts of an object, also of a broken one. Returns the texts of
/// every `format` of the outermost object, and how deep brackets stand in brackets. Of anything
/// else than an object: nothing and 0.
pub fn outline(text: &str) -> (Vec<String>, usize) {
    let mut formats = Vec::new();
    let (mut depth, mut deepest) = (0_i64, 0);
    let (mut key, mut after_colon) = (None, false);
    if !text.trim_start_matches(BLANKS).starts_with('{') {
        return (formats, 0);
    }
    let mut at = 0;
    while let Some(b) = text.as_bytes().get(at) {
        match b {
            b'"' => {
                let end = closing_quote(text, at);
                let string = text.get(at..=end).unwrap_or_default();
                at = end;
                if depth == 1 {
                    let string = string_alone(string);
                    match (after_colon, key.as_deref(), string) {
                        (true, Some("format"), Some(format)) => formats.push(format),
                        (true, _, _) => {}
                        (false, _, string) => key = string,
                    }
                    if after_colon {
                        (key, after_colon) = (None, false);
                    }
                }
            }
            b'{' | b'[' => {
                depth += 1;
                deepest = deepest.max(depth);
                after_colon &= depth != 2;
            }
            b'}' | b']' => depth -= 1,
            b':' if depth == 1 => after_colon = true,
            b',' if depth == 1 => (key, after_colon) = (None, false),
            _ => {}
        }
        at += 1;
    }
    (formats, usize::try_from(deepest).unwrap_or(0))
}

/// Where the text that starts with the quote at `at` has its last one; past the end when it has
/// none.
fn closing_quote(text: &str, at: usize) -> usize {
    let mut is_escaped = false;
    let inner = text.bytes().enumerate().skip(at + 1);
    for (i, b) in inner {
        match b {
            _ if is_escaped => is_escaped = false,
            b'\\' => is_escaped = true,
            b'"' => return i,
            _ => {}
        }
    }
    text.len()
}

/// Takes one JSON string with its quotes; `None` when it is none.
fn string_alone(text: &str) -> Option<String> {
    let mut reader = Reader::new(text);
    let string = reader.string().ok()?;
    reader.rest.next().is_none().then_some(string)
}

/// Reads JSON whose brackets do not stand too deep; the error is a sentence.
pub fn parse(text: &str) -> Result<Value, String> {
    let mut reader = Reader::new(text);
    let value = reader.value()?;
    reader.blanks();
    if reader.rest.peek().is_some() {
        return Err(reader.wrong());
    }
    match reader.has_half_character {
        true => Err("lone surrogate".to_string()),
        false => Ok(value),
    }
}

struct Reader<'a> {
    rest: Peekable<Chars<'a>>,
    /// How many characters were read.
    at: usize,
    /// Whether an escape named half of a UTF-16 pair without the other half.
    has_half_character: bool,
}

impl<'a> Reader<'a> {
    fn new(text: &'a str) -> Reader<'a> {
        Reader {
            rest: text.chars().peekable(),
            at: 0,
            has_half_character: false,
        }
    }

    fn wrong(&self) -> String {
        format!("not JSON: character {} does not fit", self.at + 1)
    }

    fn next(&mut self) -> Result<char, String> {
        let c = self.rest.next().ok_or_else(|| self.wrong())?;
        self.at += 1;
        Ok(c)
    }

    /// Takes the next character when it is this one.
    fn takes(&mut self, wanted: char) -> bool {
        let is_it = self.rest.next_if_eq(&wanted).is_some();
        self.at += usize::from(is_it);
        is_it
    }

    fn need(&mut self, wanted: char) -> Result<(), String> {
        match self.takes(wanted) {
            true => Ok(()),
            false => Err(self.wrong()),
        }
    }

    fn blanks(&mut self) {
        while BLANKS.into_iter().any(|blank| self.takes(blank)) {}
    }

    /// Whether the rest starts with this word, which is then taken.
    fn takes_word(&mut self, word: &str) -> bool {
        let is_it = self.rest.clone().take(word.len()).eq(word.chars());
        if is_it {
            self.at += word.len();
            self.rest.nth(word.len() - 1);
        }
        is_it
    }

    fn value(&mut self) -> Result<Value, String> {
        self.blanks();
        for (word, value) in [
            ("null", Value::Null),
            ("true", Value::Bool(true)),
            ("false", Value::Bool(false)),
        ] {
            if self.takes_word(word) {
                return Ok(value);
            }
        }
        if let Some(word) = NO_NUMBERS.into_iter().find(|word| self.takes_word(word)) {
            return Err(format!("non-standard number {word}"));
        }
        match self.rest.peek() {
            Some('"') => self.string().map(Value::String),
            Some('{') => self.object(),
            Some('[') => self.list(),
            _ => self.number(),
        }
    }

    fn list(&mut self) -> Result<Value, String> {
        self.need('[')?;
        let mut items = Vec::new();
        self.blanks();
        while !self.takes(']') {
            if !items.is_empty() {
                self.need(',')?;
            }
            items.push(self.value()?);
            self.blanks();
        }
        Ok(Value::Array(items))
    }

    fn object(&mut self) -> Result<Value, String> {
        self.need('{')?;
        let mut fields = Map::new();
        let mut twice = None;
        let mut is_first = true;
        self.blanks();
        while !self.takes('}') {
            if !is_first {
                self.need(',')?;
                self.blanks();
            }
            is_first = false;
            let key = self.string()?;
            self.blanks();
            self.need(':')?;
            let value = self.value()?;
            if fields.contains_key(&key) {
                twice = twice.or(Some(key));
            } else {
                fields.insert(key, value);
            }
            self.blanks();
        }
        match twice {
            Some(key) => Err(format!("duplicate key {}", quoted(&key))),
            None => Ok(Value::Object(fields)),
        }
    }

    fn string(&mut self) -> Result<String, String> {
        self.need('"')?;
        let mut units = Vec::new();
        loop {
            match self.next()? {
                '"' => break,
                '\\' => units.push(self.escape()?),
                c if c < ' ' => return Err(self.wrong()),
                c => units.extend(c.encode_utf16(&mut [0; 2]).iter()),
            }
        }
        let read = String::from_utf16(&units);
        self.has_half_character |= read.is_err();
        Ok(read.unwrap_or_else(|_| String::from_utf16_lossy(&units)))
    }

    /// Takes what follows a backslash; returns the unit of UTF-16 it stands for.
    fn escape(&mut self) -> Result<u16, String> {
        let c = match self.next()? {
            c @ ('"' | '\\' | '/') => c,
            'b' => '\u{8}',
            'f' => '\u{c}',
            'n' => '\n',
            'r' => '\r',
            't' => '\t',
            'u' => {
                let mut unit = 0;
                for _ in 0..4 {
                    let digit = self.next()?.to_digit(16).ok_or_else(|| self.wrong())?;
                    unit = unit << 4 | digit as u16;
                }
                return Ok(unit);
            }
            _ => return Err(self.wrong()),
        };
        Ok(c as u16)
    }

    /// Takes a number: a whole one stays whole.
    fn number(&mut self) -> Result<Value, String> {
        let text: String = self
            .rest
            .clone()
            .take_while(|c| "+-.0123456789eE".contains(*c))
            .collect();
        let (size, is_whole) = number_size(&text).ok_or_else(|| self.wrong())?;
        let text = &text[..size];
        self.at += size;
        self.rest.nth(size - 1);
        if size > MAX_NUMBER_CHARS {
            return Err("number too long".to_string());
        }
        if is_whole {
            let number = text.parse::<i64>().ok();
            let number = number.filter(|n| (-MAX_WHOLE..=MAX_WHOLE).contains(n));
            return number
                .map(Value::from)
                .ok_or("integer out of range".to_string());
        }
        let number = text.parse().ok().and_then(Number::from_f64);
        number
            .map(Value::Number)
            .ok_or("number out of range".to_string())
    }
}

/// How many characters at the start are one JSON number, and whether it is a whole one: without a
/// point and without an exponent. `None` when there is no number.
fn number_size(text: &str) -> Option<(usize, bool)> {
    let digits = |from: usize| {
        let rest = text.as_bytes().get(from..).unwrap_or_default();
        rest.iter().take_while(|b| b.is_ascii_digit()).count()
    };
    let has = |at: usize, marks: &[u8]| text.as_bytes().get(at).is_some_and(|b| marks.contains(b));
    let start = usize::from(has(0, b"-"));
    let whole = match has(start, b"0") {
        true => 1,
        false => digits(start),
    };
    if whole == 0 {
        return None;
    }
    let mut end = start + whole;
    if has(end, b".") && digits(end + 1) > 0 {
        end += 1 + digits(end + 1);
    }
    if has(end, b"eE") {
        let sign = usize::from(has(end + 1, b"+-"));
        let size = digits(end + 1 + sign);
        end += if size > 0 { 1 + sign + size } else { 0 };
    }
    Some((end, end == start + whole))
}
