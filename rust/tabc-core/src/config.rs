//! Settings: the config file, the environment values over it and the defaults under it.

use crate::consts::{
    DEFAULT_BUS_HOST, DEFAULT_BUS_PORT, DEFAULT_DOORBELL_POLL_SEC, MAX_DOORBELL_POLL_SEC,
    MAX_PORT_DIGITS,
};
use crate::error::CoreError;
use crate::paths::is_plain_absolute;
use crate::text::strip;
use serde::de::{Deserialize, Deserializer, Error, MapAccess, Visitor};
use serde_json::value::RawValue;
use std::ffi::OsStr;
use std::fmt;
use std::io::ErrorKind;
use std::net::Ipv6Addr;
use std::path::Path;

const PORT: &str = "port";
const BUS_URL: &str = "bus_url";
const DOORBELL_POLL_SEC: &str = "doorbell_poll_sec";
const ATTACH_DIRS: &str = "attach_dirs";
const KEYS: [&str; 4] = [PORT, BUS_URL, DOORBELL_POLL_SEC, ATTACH_DIRS];

/// The checked values of a config file; `None` is a key that is not in it.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Config {
    pub port: Option<u16>,
    pub bus_url: Option<String>,
    pub doorbell_poll_sec: Option<f64>,
    pub attach_dirs: Option<Vec<String>>,
}

impl Config {
    /// Reads a config file. A missing file is an empty config; any wrong value is an error
    /// that names the file and the key.
    pub fn read(path: &Path) -> Result<Config, CoreError> {
        let wrong = |m: String| CoreError::Config(format!("{}: {m}", path.display()));
        match std::fs::read(path) {
            Ok(bytes) => Config::parse(&bytes).map_err(wrong),
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(Config::default()),
            Err(e) => Err(wrong(format!("cannot read ({e})"))),
        }
    }

    /// Takes the content of a config file; the error says which key is wrong and how.
    fn parse(bytes: &[u8]) -> Result<Config, String> {
        let text = std::str::from_utf8(bytes).map_err(|e| format!("not UTF-8 ({e})"))?;
        let Entries(entries) =
            serde_json::from_str(text).map_err(|e| format!("not a JSON object ({e})"))?;
        let unknown = entries.iter().map(|(key, _)| key.as_str());
        if let Some(key) = unknown.filter(|key| !KEYS.contains(key)).min() {
            return Err(format!("unknown key {key:?} (known: {})", KEYS.join(", ")));
        }
        if let Some((key, _)) = entries.iter().find(|(_, value)| value.get() == "null") {
            return Err(format!("{key} is null; remove the key to use the default"));
        }
        let value = |name: &str| {
            let found = entries.iter().find(|(key, _)| key == name);
            found.map(|(_, value)| value.get())
        };
        Ok(Config {
            port: value(PORT).map(port).transpose()?,
            bus_url: value(BUS_URL).map(bus_url).transpose()?,
            doorbell_poll_sec: value(DOORBELL_POLL_SEC)
                .map(|written| interval(DOORBELL_POLL_SEC, written))
                .transpose()?,
            attach_dirs: value(ATTACH_DIRS).map(attach_dirs).transpose()?,
        })
    }

    /// The port the server listens on.
    pub fn bus_port(&self) -> u16 {
        self.port.unwrap_or(DEFAULT_BUS_PORT)
    }

    /// Where clients reach the server, without a slash at the end. Takes the name and value of
    /// the environment variable that goes before the file; its value is not checked.
    pub fn bus_url(&self, name: &str, value: Option<&OsStr>) -> Result<String, CoreError> {
        Ok(match (environment(name, value)?, &self.bus_url) {
            (Some(url), _) => url.trim_end_matches('/').to_string(),
            (None, Some(url)) => url.trim_end_matches('/').to_string(),
            (None, None) => format!("http://{DEFAULT_BUS_HOST}:{}", self.bus_port()),
        })
    }

    /// Seconds between doorbell rounds. Takes the name and value of the environment variable
    /// that goes before the file; its value is checked like the one in the file.
    pub fn doorbell_poll_sec(&self, name: &str, value: Option<&OsStr>) -> Result<f64, CoreError> {
        match environment(name, value)? {
            Some(written) => interval(name, written).map_err(CoreError::Config),
            None => Ok(self.doorbell_poll_sec.unwrap_or(DEFAULT_DOORBELL_POLL_SEC)),
        }
    }

    /// The directories attachments may be copied from.
    pub fn attach_dirs(&self) -> &[String] {
        self.attach_dirs.as_deref().unwrap_or_default()
    }
}

/// The keys and written values of a JSON object, in order; a key that is there twice is an
/// error.
struct Entries(Vec<(String, Box<RawValue>)>);

impl<'de> Deserialize<'de> for Entries {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Object;
        impl<'de> Visitor<'de> for Object {
            type Value = Entries;

            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("a JSON object")
            }

            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Entries, A::Error> {
                let mut found: Vec<(String, Box<RawValue>)> = Vec::new();
                while let Some((key, value)) = map.next_entry::<String, Box<RawValue>>()? {
                    if found.iter().any(|(seen, _)| *seen == key) {
                        return Err(A::Error::custom(format!("key {key:?} appears twice")));
                    }
                    found.push((key, value));
                }
                Ok(Entries(found))
            }
        }
        deserializer.deserialize_map(Object)
    }
}

/// The value of an environment variable without white space at both ends; `None` when it is not
/// set or nothing is left.
fn environment<'a>(name: &str, value: Option<&'a OsStr>) -> Result<Option<&'a str>, CoreError> {
    let Some(value) = value else { return Ok(None) };
    let text = value
        .to_str()
        .ok_or_else(|| CoreError::Config(format!("{name} is not UTF-8")))?;
    Ok(Some(strip(text)).filter(|text| !text.is_empty()))
}

/// Takes a JSON value as it is written; returns the port.
fn port(written: &str) -> Result<u16, String> {
    let port = written.parse().ok().filter(|port| *port > 0);
    port.ok_or_else(|| format!("{PORT} must be an integer from 1 to {}", u16::MAX))
}

/// Takes a number as it is written and the name of the setting; returns the seconds.
fn interval(name: &str, written: &str) -> Result<f64, String> {
    let seconds = written.parse::<f64>().ok();
    seconds
        .filter(|sec| *sec > 0.0 && *sec <= MAX_DOORBELL_POLL_SEC)
        .ok_or_else(|| {
            format!("{name} must be a number above 0 and at most {MAX_DOORBELL_POLL_SEC}")
        })
}

/// Takes a JSON value as it is written; returns the URL as it is.
fn bus_url(written: &str) -> Result<String, String> {
    let url = serde_json::from_str::<String>(written).ok();
    url.filter(|url| is_origin(url)).ok_or_else(|| {
        format!(
            "{BUS_URL} must be a string with http:// or https://, a host and perhaps a port, \
             like http://{DEFAULT_BUS_HOST}:{DEFAULT_BUS_PORT}"
        )
    })
}

/// Whether `url` is http or https, a host, perhaps a port and perhaps one slash. The host has
/// ASCII letters, digits, `.`, `-` and `_`, or is an IPv6 address in brackets.
fn is_origin(url: &str) -> bool {
    let Some((scheme, rest)) = url.split_once("://") else {
        return false;
    };
    let rest = rest.strip_suffix('/').unwrap_or(rest);
    let (host_is_good, port) = match rest.strip_prefix('[').and_then(|r| r.split_once(']')) {
        Some((address, "")) => (address.parse::<Ipv6Addr>().is_ok(), None),
        Some((address, after)) => match after.strip_prefix(':') {
            Some(port) => (address.parse::<Ipv6Addr>().is_ok(), Some(port)),
            None => return false,
        },
        None => {
            let (host, port) = match rest.split_once(':') {
                Some((host, port)) => (host, Some(port)),
                None => (rest, None),
            };
            let allowed = |c: char| c.is_ascii_alphanumeric() || ".-_".contains(c);
            (!host.is_empty() && host.chars().all(allowed), port)
        }
    };
    let port_is_good = port.is_none_or(|port| {
        port.len() <= MAX_PORT_DIGITS
            && port.bytes().all(|b| b.is_ascii_digit())
            && port.parse::<u16>().is_ok()
    });
    ["http", "https"]
        .iter()
        .any(|s| scheme.eq_ignore_ascii_case(s))
        && host_is_good
        && port_is_good
}

/// Takes a JSON value as it is written; returns the directories as they are.
fn attach_dirs(written: &str) -> Result<Vec<String>, String> {
    let dirs = serde_json::from_str::<Vec<String>>(written).ok();
    let good = |dir: &String| is_plain_absolute(dir) && !dir.chars().any(|c| c.is_ascii_control());
    dirs.filter(|dirs| dirs.iter().all(good)).ok_or_else(|| {
        format!(
            "{ATTACH_DIRS} must be a list of absolute folder paths with no . or .. part, no \
             doubled or trailing slash and no control character"
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_wrong_value_is_named() {
        for (text, name) in [
            (r#"{"port": 1.0}"#, PORT),
            (r#"{"port": null}"#, "port is null"),
            (r#"{"bus_url": "http://h?"}"#, BUS_URL),
            (r#"{"doorbell_poll_sec": 1e309}"#, DOORBELL_POLL_SEC),
            (r#"{"doorbell_poll_sec": "2"}"#, DOORBELL_POLL_SEC),
            (r#"{"attach_dirs": ["/a/"]}"#, ATTACH_DIRS),
            (r#"{"port": 1, "prot": 1}"#, "prot"),
            (r#"{"port": 1, "port": 1}"#, PORT),
        ] {
            let problem = Config::parse(text.as_bytes()).unwrap_err();
            assert!(problem.contains(name), "{text}: {problem}");
        }
    }

    #[test]
    fn the_environment_goes_before_the_file() {
        let config = Config::parse(br#"{"bus_url": "http://file/", "port": 9}"#).unwrap();
        let env = |v: &'static str| Some(OsStr::new(v));
        assert_eq!(
            config.bus_url("X", env(" http://env// ")).unwrap(),
            "http://env"
        );
        assert_eq!(config.bus_url("X", env(" ")).unwrap(), "http://file");
        assert_eq!(config.doorbell_poll_sec("X", env("5")).unwrap(), 5.0);
        assert!(config.doorbell_poll_sec("X", env("0")).is_err());
        let port_only = Config::parse(br#"{"port": 9}"#).unwrap();
        assert_eq!(port_only.bus_url("X", None).unwrap(), "http://127.0.0.1:9");
    }
}
