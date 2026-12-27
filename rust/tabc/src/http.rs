//! One HTTP request on a connection of its own.

use std::error::Error;
use std::fmt;
use std::io::{self, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;
use tabc_core::system;

/// How long one step of a request waits: connecting, or one read or write.
const STEP: Duration = Duration::from_secs(40);

/// The kind of an answer that came whole and is JSON, but no object.
pub const NO_OBJECT: &str = "NoObject";

/// The kinds of an answer that came whole and cannot be read as JSON.
pub const NO_UTF_8: &str = "UnicodeDecodeError";
pub const NO_JSON: &str = "JSONDecodeError";

/// The kind of a request that did not get to the server.
pub const UNREACHED: &str = "URLError";

const READ_BYTES: usize = 64 * 1024;
const MAX_HEADERS: usize = 100;
const DEFAULT_PORT: u16 = 80;

/// Why there is no answer. `kind` is the name Python's client has for it.
#[derive(Debug)]
pub struct NoAnswer {
    pub kind: &'static str,
    pub why: String,
}

impl NoAnswer {
    pub fn new(kind: &'static str, why: impl Into<String>) -> NoAnswer {
        NoAnswer {
            kind,
            why: why.into(),
        }
    }

    /// The request did not get to the server.
    fn unreached(e: &io::Error) -> NoAnswer {
        let why = match e.raw_os_error() {
            Some(number) => {
                format!("[Errno {number}] {}", system::why(e))
            }
            None => e.to_string(),
        };
        NoAnswer::new(UNREACHED, format!("<urlopen error {why}>"))
    }

    /// The answer did not come.
    fn unread(e: &io::Error) -> NoAnswer {
        match e.kind() {
            io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut => {
                NoAnswer::new("TimeoutError", "timed out")
            }
            io::ErrorKind::ConnectionReset => {
                NoAnswer::new("ConnectionResetError", "Connection reset by peer")
            }
            _ => NoAnswer::new("OSError", e.to_string()),
        }
    }
}

impl fmt::Display for NoAnswer {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.kind, self.why)
    }
}

impl Error for NoAnswer {}

/// Where the server is.
#[derive(Debug, PartialEq)]
pub struct Address {
    pub host: String,
    pub port: u16,
}

impl Address {
    /// Takes `http://`, a host or an IPv6 address in brackets, and perhaps a port.
    pub fn read(url: &str) -> Result<Address, String> {
        let wrong = |why: &str| Err(format!("{url} {why}"));
        let rest = match url.split_once("://") {
            Some((scheme, rest)) if scheme.eq_ignore_ascii_case("http") => rest,
            Some((scheme, _)) if scheme.eq_ignore_ascii_case("https") => {
                return wrong("is an https address; tabd answers http only");
            }
            _ => return wrong("does not start with http://"),
        };
        let (host, port) = match rest.strip_prefix('[').and_then(|r| r.split_once(']')) {
            Some((host, "")) => (host, None),
            Some((host, after)) => (host, after.strip_prefix(':').or(Some(after))),
            None => match rest.split_once(':') {
                Some((host, port)) => (host, Some(port)),
                None => (rest, None),
            },
        };
        let port = port.filter(|port| !port.is_empty());
        let port = port.map_or(Ok(DEFAULT_PORT), str::parse);
        let is_plain = |c: char| c.is_ascii_graphic() && !"/?#@[]".contains(c);
        match port {
            Ok(port) if port > 0 && !host.is_empty() && host.chars().all(is_plain) => Ok(Address {
                host: host.to_string(),
                port,
            }),
            _ => wrong("is not http:// with a host and perhaps a port"),
        }
    }

    /// As a `Host` header has it.
    fn written(&self) -> String {
        match self.host.contains(':') {
            true => format!("[{}]:{}", self.host, self.port),
            false => format!("{}:{}", self.host, self.port),
        }
    }

    /// Connects to the first of its addresses that answers.
    fn connect(&self) -> io::Result<TcpStream> {
        let mut last = io::Error::other("the host has no address");
        for address in (self.host.as_str(), self.port).to_socket_addrs()? {
            match TcpStream::connect_timeout(&address, STEP) {
                Ok(stream) => return Ok(stream),
                Err(e) => last = e,
            }
        }
        Err(last)
    }
}

/// `target` is the path with its query.
pub struct Request<'a> {
    pub method: &'a str,
    pub target: &'a str,
    pub headers: &'a [(&'a str, &'a str)],
    pub body: Option<&'a str>,
}

/// Sends a request; returns the status and the body of the answer. Nothing is sent twice.
pub fn send(address: &Address, request: &Request) -> Result<(u16, Vec<u8>), NoAnswer> {
    if !request.target.bytes().all(|b| b.is_ascii_graphic()) {
        let why = "the path would hold a character that no path can";
        return Err(NoAnswer::new("InvalidURL", why));
    }
    let mut head = format!("{} {} HTTP/1.1\r\n", request.method, request.target);
    head += &format!("Host: {}\r\nConnection: close\r\n", address.written());
    for (name, value) in request.headers {
        head += &format!("{name}: {value}\r\n");
    }
    if let Some(body) = request.body {
        head += &format!("Content-Length: {}\r\n", body.len());
    }
    head += "\r\n";
    head += request.body.unwrap_or_default();
    let sent = || {
        let mut stream = address.connect()?;
        stream.set_read_timeout(Some(STEP))?;
        stream.set_write_timeout(Some(STEP))?;
        stream.write_all(head.as_bytes())?;
        Ok(stream)
    };
    answer(&mut sent().map_err(|e| NoAnswer::unreached(&e))?)
}

/// The text as a value in a query.
pub fn encoded(text: &str) -> String {
    let mut written = String::new();
    for b in text.bytes() {
        match b {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'_' | b'.' | b'-' | b'~' => {
                written.push(char::from(b));
            }
            b' ' => written.push('+'),
            b => written += &format!("%{b:02X}"),
        }
    }
    written
}

/// What the head of an answer says: its size, the status and the length of the body.
struct Head {
    size: usize,
    status: u16,
    length: Option<usize>,
}

/// Reads one answer.
fn answer(stream: &mut impl Read) -> Result<(u16, Vec<u8>), NoAnswer> {
    let mut bytes = Vec::new();
    let head = loop {
        if let Some(head) = head(&bytes)? {
            break head;
        }
        if more(stream, &mut bytes)? == 0 {
            return Err(NoAnswer::new(
                "RemoteDisconnected",
                "Remote end closed connection without response",
            ));
        }
    };
    let mut body = bytes.split_off(head.size);
    while head.length.is_none_or(|length| body.len() < length) {
        if more(stream, &mut body)? > 0 {
            continue;
        }
        match head.length {
            None => break,
            Some(length) => {
                let why = format!("{} bytes of {length} came", body.len());
                return Err(NoAnswer::new("IncompleteRead", why));
            }
        }
    }
    body.truncate(head.length.unwrap_or(body.len()));
    Ok((head.status, body))
}

/// Adds what comes next to `bytes`; returns how much, 0 at the end.
fn more(stream: &mut impl Read, bytes: &mut Vec<u8>) -> Result<usize, NoAnswer> {
    let mut chunk = vec![0; READ_BYTES];
    let size = loop {
        match stream.read(&mut chunk) {
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            read => break read.map_err(|e| NoAnswer::unread(&e))?,
        }
    };
    bytes.extend_from_slice(&chunk[..size]);
    Ok(size)
}

/// The head at the start of `bytes`; `None` when it has not come whole.
fn head(bytes: &[u8]) -> Result<Option<Head>, NoAnswer> {
    let wrong = |why: String| NoAnswer::new("BadStatusLine", why);
    let mut headers = [httparse::EMPTY_HEADER; MAX_HEADERS];
    let mut parsed = httparse::Response::new(&mut headers);
    let size = match parsed.parse(bytes) {
        Ok(httparse::Status::Complete(size)) => size,
        Ok(httparse::Status::Partial) => return Ok(None),
        Err(e) => return Err(wrong(format!("no HTTP answer: {e}"))),
    };
    let value = |name: &str| {
        let mut found = parsed
            .headers
            .iter()
            .filter(|h| h.name.eq_ignore_ascii_case(name));
        found
            .next()
            .map(|h| String::from_utf8_lossy(h.value).trim().to_string())
    };
    if let Some(coding) = value("Transfer-Encoding") {
        return Err(wrong(format!(
            "the answer is in a form that is not read: {coding}"
        )));
    }
    let length = value("Content-Length").map(|text| text.parse());
    Ok(Some(Head {
        size,
        status: parsed.code.unwrap_or_default(),
        length: length
            .transpose()
            .map_err(|_| wrong("its length is no number".to_string()))?,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_address_is_http_a_host_and_a_port() {
        for (url, host, port) in [
            ("http://127.0.0.1:8765", "127.0.0.1", 8765),
            ("HTTP://a-b.local", "a-b.local", 80),
            ("http://[::1]:9", "::1", 9),
            ("http://[::1]", "::1", 80),
        ] {
            let host = host.to_string();
            assert_eq!(Address::read(url), Ok(Address { host, port }), "{url}");
        }
        for url in [
            "",
            "127.0.0.1:8765",
            "https://a",
            "ftp://a",
            "http://",
            "http://:1",
            "http://a:0",
            "http://a:65536",
            "http://a:x",
            "http://a/b",
            "http://u@a",
            "http://a b",
            "http://[::1]9x",
        ] {
            assert!(Address::read(url).is_err(), "{url}");
        }
    }

    #[test]
    fn an_answer_is_whole_or_none() {
        let read = |text: &str| answer(&mut text.as_bytes()).map_err(|e| e.kind);
        let ok = |status, body: &str| Ok((status, body.as_bytes().to_vec()));
        assert_eq!(
            read("HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}x"),
            ok(200, "{}")
        );
        assert_eq!(read("HTTP/1.0 404 Not Found\r\n\r\n{}"), ok(404, "{}"));
        assert_eq!(read(""), Err("RemoteDisconnected"));
        assert_eq!(read("HTTP/1.1 200 OK\r\nConte"), Err("RemoteDisconnected"));
        assert_eq!(
            read("HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n{}"),
            Err("IncompleteRead")
        );
        assert_eq!(
            read("HTTP/1.1 200 OK\r\nContent-Length: x\r\n\r\n"),
            Err("BadStatusLine")
        );
        assert_eq!(read("junk\r\n\r\n"), Err("BadStatusLine"));
        let coded = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n";
        assert_eq!(read(coded), Err("BadStatusLine"));
    }
}
