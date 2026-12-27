//! JSON values as Python prints them.

use serde_json::Value;
use tabc_core::text::python_repr;

/// Whether Python counts the value as true.
pub fn is_true(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
    }
}

/// The value as Python's `str` writes it.
pub fn text(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        other => repr(other),
    }
}

/// The value as Python's `repr` writes it.
fn repr(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(n) => match n.as_f64().filter(|_| n.is_f64()) {
            Some(number) => float(number),
            None => n.to_string(),
        },
        Value::String(s) => python_repr(s),
        Value::Array(items) => {
            let items: Vec<String> = items.iter().map(repr).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(fields) => {
            let field = |(name, value): (&String, &Value)| {
                format!("{}: {}", python_repr(name), repr(value))
            };
            let fields: Vec<String> = fields.iter().map(field).collect();
            format!("{{{}}}", fields.join(", "))
        }
    }
}

/// A number with a point as Python's `repr` writes it.
fn float(number: f64) -> String {
    let written = format!("{number:e}");
    let (digits, exponent) = written.split_once('e').unwrap_or((&written, "0"));
    match exponent.parse().unwrap_or(0) {
        -4..=15 => format!("{number:?}"),
        exponent if exponent < 0 => format!("{digits}e-{:02}", -exponent),
        exponent => format!("{digits}e+{exponent:02}"),
    }
}

/// Takes the fields of a flat object; returns it as Python's `json.dumps` writes it, in ASCII.
pub fn json_line(fields: &[(&str, Value)]) -> String {
    let field =
        |(name, value): &(&str, Value)| format!("\"{name}\": {}", ascii(&value.to_string()));
    let fields: Vec<String> = fields.iter().map(field).collect();
    format!("{{{}}}", fields.join(", "))
}

/// Takes JSON; returns it with every character outside ASCII written as `\uXXXX`.
fn ascii(json: &str) -> String {
    let mut written = String::new();
    for c in json.chars() {
        match c {
            ' '..='~' => written.push(c),
            c => {
                let mut units = [0; 2];
                for unit in c.encode_utf16(&mut units) {
                    written += &format!("\\u{unit:04x}");
                }
            }
        }
    }
    written
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_value_is_written_as_python_writes_it() {
        let value = json!({"a": null, "b": [true, 1, "it's"], "c": {}, "d": "값\n"});
        assert_eq!(
            text(&value),
            "{'a': None, 'b': [True, 1, \"it's\"], 'c': {}, 'd': '값\\n'}"
        );
        assert_eq!(text(&json!("값\n")), "값\n");
        let numbers = json!([1.0, -0.0, 0.1, 1e15, 1e16, 1.5e300, 0.0001, 0.00001, 12e-9]);
        assert_eq!(
            text(&numbers),
            "[1.0, -0.0, 0.1, 1000000000000000.0, 1e+16, 1.5e+300, 0.0001, 1e-05, 1.2e-08]"
        );
    }

    #[test]
    fn a_json_line_is_ascii() {
        let line = json_line(&[("a", json!("값🐳\u{7f}\n\"")), ("b", json!(0))]);
        assert_eq!(line, r#"{"a": "\uac12\ud83d\udc33\u007f\n\"", "b": 0}"#);
    }
}
