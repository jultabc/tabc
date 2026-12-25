//! Whether a stored message may be handed out.

use crate::canonical::hex_sha256;
use crate::clock;
use crate::consts::PROTOCOL_VERSION;
use crate::expiry;

/// What is checked of a message.
pub(super) struct Envelope {
    pub schema_version: String,
    pub expires_at: Option<String>,
    pub body: String,
    pub body_hash: String,
}

impl Envelope {
    /// Whether the body is the one that was stored.
    pub fn is_whole(&self) -> bool {
        hex_sha256(&self.body) == self.body_hash
    }

    /// Why the message may not be handed out, if it may not: its rules are not known, it has
    /// expired, or its body was changed.
    pub fn fault(&self) -> Option<String> {
        if self.schema_version != PROTOCOL_VERSION {
            return Some(format!("unknown schema {}", self.schema_version));
        }
        if let Some(text) = self.expires_at.as_deref().filter(|text| !text.is_empty()) {
            match expiry::moment(text) {
                None => return Some("expiry is not a timestamp".to_string()),
                Some(moment) if clock::seconds_until(moment) < 0.0 => {
                    return Some(format!("expired {text}"));
                }
                Some(_) => {}
            }
        }
        (!self.is_whole()).then(|| "body does not match its stored hash".to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_first_fault_is_named() {
        let envelope = |schema: &str, expires: Option<&str>, body: &str| Envelope {
            schema_version: schema.to_string(),
            expires_at: expires.map(String::from),
            body: body.to_string(),
            body_hash: hex_sha256("hello"),
        };
        let known = PROTOCOL_VERSION;
        let past = "2020-01-01T00:00:00+00:00";
        for (schema, expires, body, want) in [
            (known, None, "hello", None),
            (known, Some(""), "hello", None),
            (known, Some("9999-12-31T23:59:59+00:00"), "hello", None),
            ("other", Some(past), "x", Some("unknown schema other")),
            (
                known,
                Some(past),
                "x",
                Some("expired 2020-01-01T00:00:00+00:00"),
            ),
            (known, Some("soon"), "x", Some("expiry is not a timestamp")),
            (
                known,
                None,
                "x",
                Some("body does not match its stored hash"),
            ),
        ] {
            assert_eq!(envelope(schema, expires, body).fault().as_deref(), want);
        }
    }
}
