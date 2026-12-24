//! Reading one HTTP request from a connection, within the limits.

use crate::answer::Answer;
use crate::length;
use crate::limits::{BODY_READ, DRAIN, DRAIN_MAX_BYTES, MAX_HEADERS, MAX_LINE_BYTES, READ_BYTES};
use crate::log;
use serde_json::json;
use std::io::{self, Read};
use std::net::{IpAddr, TcpStream};
use std::time::{Duration, Instant};
use tabc_core::fields::Fields;

const METHODS: &[&str] = &["GET", "POST"];

/// `target` is the path with its query, as it was sent; it is ASCII. Header names are matched
/// without case. `from_loopback`: whether the other end of the connection is on this machine.
#[derive(Debug)]
pub struct Request {
    pub method: String,
    pub target: String,
    headers: Vec<(String, Vec<u8>)>,
    pub body: Vec<u8>,
    pub from_loopback: bool,
}

/// Why there is no request to handle.
#[derive(Debug)]
pub enum NotRead {
    /// The connection ended or stayed silent; nothing is answered. Says why; None is a connection
    /// that the other end closed without sending anything.
    Dropped(Option<String>),
    /// The request is refused with this answer.
    Refused(Answer),
}

impl From<io::Error> for NotRead {
    fn from(e: io::Error) -> NotRead {
        NotRead::Dropped(Some(match waited(&e) {
            true => "no more came in time".to_string(),
            false => e.to_string(),
        }))
    }
}

impl From<Answer> for NotRead {
    fn from(answer: Answer) -> NotRead {
        NotRead::Refused(answer)
    }
}

impl Request {
    /// The path without its query.
    pub fn path(&self) -> &str {
        self.target
            .split_once('?')
            .map_or(&self.target, |(path, _)| path)
    }

    /// The query after the path, without its `?`; "" when there is none.
    pub fn query(&self) -> &str {
        self.target.split_once('?').map_or("", |(_, query)| query)
    }

    /// The fields of the body; none when it is no JSON object, which the log notes unless the
    /// body is empty.
    pub fn fields(&self) -> Fields {
        Fields::read(&self.body).unwrap_or_else(|why| {
            if !self.body.is_empty() {
                log::line(format_args!(
                    "{} {}: the body is {why}; no field was read",
                    self.method,
                    self.path()
                ));
            }
            Fields::default()
        })
    }

    /// The first value of a header as text, each byte one character; "" when it is missing.
    pub fn header(&self, name: &str) -> String {
        let value = self.values(name).next().unwrap_or_default();
        value.iter().map(|b| char::from(*b)).collect()
    }

    fn values<'a>(&'a self, name: &'a str) -> impl Iterator<Item = &'a [u8]> {
        self.headers
            .iter()
            .filter(move |(n, _)| n.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_slice())
    }
}

/// Reads what comes within `limit`. Where that limit cannot be set, reads only what is already
/// there, and fails at once when there is nothing.
fn read_within(stream: &mut TcpStream, limit: Duration, chunk: &mut [u8]) -> io::Result<usize> {
    let Err(unset) = stream.set_read_timeout(Some(limit)) else {
        return stream.read(chunk);
    };
    stream.set_nonblocking(true)?;
    let came = stream.read(chunk);
    stream.set_nonblocking(false)?;
    came.map_err(|e| match waited(&e) {
        true => io::Error::other(format!("no more is there and no wait can be set: {unset}")),
        false => e,
    })
}

/// Takes a connection, the address of its other end and how long one read may wait; reads one
/// whole request: head, then a body of the declared length.
pub fn read(stream: &mut TcpStream, from: IpAddr, idle: Duration) -> Result<Request, NotRead> {
    let (mut request, rest) = read_head(stream, idle)?;
    request.from_loopback = from.is_loopback();
    if !METHODS.contains(&request.method.as_str()) {
        let text = format!("Unsupported method ('{}')", request.method);
        return Err(Answer::sentence(501, &text).into());
    }
    let declared = {
        let values: Vec<&[u8]> = request.values("Content-Length").collect();
        length::declared(&values)
    };
    match declared {
        Ok(size) => {
            request.body = read_body(stream, rest, size as usize, idle)?;
            Ok(request)
        }
        Err(refused) => {
            if let Some(size) = refused.declared.filter(|n| *n <= DRAIN_MAX_BYTES) {
                discard(stream, size.saturating_sub(rest.len() as u64), idle);
            }
            Err(refused.answer.into())
        }
    }
}

/// Reads up to the end of the headers; returns the request without a body, and the bytes that
/// came after the headers.
fn read_head(stream: &mut TcpStream, idle: Duration) -> Result<(Request, Vec<u8>), NotRead> {
    let mut head = Head::default();
    let mut chunk = vec![0; READ_BYTES];
    let size = loop {
        let n = read_within(stream, idle, &mut chunk)?;
        if n == 0 {
            let began = !head.bytes.is_empty();
            return Err(NotRead::Dropped(
                began.then(|| "it ended within its head".to_string()),
            ));
        }
        if let Some(size) = head.add(&chunk[..n])? {
            break size;
        }
    };
    let rest = head.bytes.split_off(size);
    Ok((parse(&head.bytes)?, rest))
}

/// The bytes of a head as they come. Each byte is looked at once.
#[derive(Default)]
struct Head {
    bytes: Vec<u8>,
    looked_at: usize,
    line_start: usize,
    lines: usize,
}

impl Head {
    /// Takes the bytes that came next; returns the size of the head once its end is there.
    fn add(&mut self, more: &[u8]) -> Result<Option<usize>, NotRead> {
        self.bytes.extend_from_slice(more);
        while let Some(i) = self.bytes[self.looked_at..]
            .iter()
            .position(|b| *b == b'\n')
        {
            let end = self.looked_at + i + 1;
            self.line_limit(end)?;
            let blank = matches!(&self.bytes[self.line_start..end], b"\n" | b"\r\n");
            match (blank, self.lines) {
                (true, 0) => return Err(NotRead::Dropped(Some("no request line".to_string()))),
                (true, _) => return Ok(Some(end)),
                _ => self.lines += 1,
            }
            if self.lines > 1 + MAX_HEADERS {
                return Err(Answer::sentence(431, "Too many headers").into());
            }
            self.looked_at = end;
            self.line_start = end;
        }
        self.looked_at = self.bytes.len();
        self.line_limit(self.looked_at)?;
        Ok(None)
    }

    /// Refuses the line that has come up to `end` when it is too long: 414 for the request
    /// line, 431 for a header.
    fn line_limit(&self, end: usize) -> Result<(), Answer> {
        match self.lines {
            _ if end - self.line_start <= MAX_LINE_BYTES => Ok(()),
            0 => Err(Answer::phrase(414)),
            _ => Err(Answer::sentence(431, "Line too long")),
        }
    }
}

/// Takes a whole head; returns the request without a body.
fn parse(head: &[u8]) -> Result<Request, Answer> {
    let mut headers = [httparse::EMPTY_HEADER; MAX_HEADERS];
    let mut found = httparse::Request::new(&mut headers);
    match found.parse(head) {
        Ok(httparse::Status::Complete(_)) if !found.path.unwrap_or_default().is_ascii() => Err(
            Answer::sentence(400, "Bad request syntax (target is not ASCII)"),
        ),
        Ok(httparse::Status::Complete(_)) => Ok(Request {
            method: found.method.unwrap_or_default().to_string(),
            target: one_leading_slash(found.path.unwrap_or_default()),
            headers: found
                .headers
                .iter()
                .map(|h| (h.name.to_string(), h.value.to_vec()))
                .collect(),
            body: Vec::new(),
            from_loopback: false,
        }),
        Ok(httparse::Status::Partial) => Err(Answer::sentence(400, "Bad request syntax")),
        Err(e) => Err(Answer::sentence(400, &format!("Bad request syntax ({e})"))),
    }
}

/// A target that starts with several slashes keeps one of them.
fn one_leading_slash(target: &str) -> String {
    if target.starts_with("//") {
        format!("/{}", target.trim_start_matches('/'))
    } else {
        target.to_string()
    }
}

/// Reads until the body has `size` bytes; `body` holds those that have already come.
fn read_body(
    stream: &mut TcpStream,
    mut body: Vec<u8>,
    size: usize,
    idle: Duration,
) -> Result<Vec<u8>, NotRead> {
    let deadline = Instant::now() + BODY_READ;
    let mut chunk = vec![0; READ_BYTES];
    body.truncate(size);
    while body.len() < size {
        let Some(wait) = time_left(deadline, idle) else {
            return Err(too_slow().into());
        };
        let most = (size - body.len()).min(READ_BYTES);
        match read_within(stream, wait, &mut chunk[..most]) {
            Ok(0) => return Err(short(body.len(), size).into()),
            Ok(n) => body.extend_from_slice(&chunk[..n]),
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) if waited(&e) && time_left(deadline, idle).is_none() => {
                return Err(too_slow().into())
            }
            Err(e) => return Err(e.into()),
        }
    }
    Ok(body)
}

/// Reads and drops up to `left` bytes, for at most `DRAIN`.
fn discard(stream: &mut TcpStream, mut left: u64, idle: Duration) {
    let deadline = Instant::now() + DRAIN;
    let mut chunk = vec![0; READ_BYTES];
    while left > 0 {
        let Some(wait) = time_left(deadline, idle) else {
            return;
        };
        let most = left.min(READ_BYTES as u64) as usize;
        match read_within(stream, wait, &mut chunk[..most]) {
            Ok(0) | Err(_) => return,
            Ok(n) => left -= n as u64,
        }
    }
}

/// How long the next read may wait: `idle`, less when the deadline is nearer, `None` once it has
/// passed.
fn time_left(deadline: Instant, idle: Duration) -> Option<Duration> {
    let left = deadline.checked_duration_since(Instant::now())?;
    (!left.is_zero()).then(|| left.min(idle))
}

fn waited(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
    )
}

fn too_slow() -> Answer {
    let limit = BODY_READ.as_secs();
    Answer::refusal(
        408,
        "request body took too long",
        "REQUEST_TIMEOUT",
        &format!("the request body did not arrive within {limit} seconds"),
        json!({"limit": limit, "unit": "seconds"}),
        "as_is",
    )
}

fn short(came: usize, declared: usize) -> Answer {
    Answer::refusal(
        400,
        "request body is shorter than Content-Length",
        "REQUEST_INCOMPLETE",
        &format!("the request body ended after {came} of {declared} declared bytes"),
        json!({"bytes": came, "declared": declared, "unit": "bytes"}),
        "as_is",
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::limits::SOCKET_IDLE;
    use std::io::Write;
    use std::net::TcpListener;

    /// What `Head` says of these bytes when they come in pieces of `size`.
    fn added(bytes: &[u8], size: usize) -> Result<Option<usize>, u16> {
        let mut head = Head::default();
        for piece in bytes.chunks(size) {
            match head.add(piece) {
                Ok(None) => {}
                Ok(end) => return Ok(end),
                Err(NotRead::Refused(answer)) => return Err(answer.status),
                Err(NotRead::Dropped(_)) => return Err(0),
            }
        }
        Ok(None)
    }

    #[test]
    fn a_head_ends_or_is_refused_at_the_same_place_in_any_pieces() {
        let first = b"GET / HTTP/1.1\r\n";
        let long = vec![b'a'; MAX_LINE_BYTES + 1];
        let many = |n: usize| [first.as_slice(), &b"a: b\r\n".repeat(n), b"\r\nbody"].concat();
        let whole = |n: usize| Ok(Some(first.len() + 6 * n + 2));
        let cases = [
            (many(0), whole(0)),
            (many(MAX_HEADERS), whole(MAX_HEADERS)),
            (many(MAX_HEADERS + 1), Err(431)),
            (long.clone(), Err(414)),
            ([first.as_slice(), &long].concat(), Err(431)),
            ([&many(0), long.as_slice()].concat(), whole(0)),
            (b"GET / HTTP/1.1\n\n".to_vec(), Ok(Some(16))),
            (first.to_vec(), Ok(None)),
            (b"\r\nGET / HTTP/1.1\r\n\r\n".to_vec(), Err(0)),
        ];
        for (bytes, want) in cases {
            for size in [1, 7, READ_BYTES] {
                assert_eq!(added(&bytes, size), want, "{} in {size}", bytes.len());
            }
        }
    }

    /// What `read` says when no wait can be set (a wait of zero is refused) on a connection that
    /// stays open after these bytes.
    fn read_without_waiting(bytes: &str) -> Result<Request, NotRead> {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let mut client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (mut stream, from) = listener.accept().unwrap();
        client.write_all(bytes.as_bytes()).unwrap();
        let mut there = vec![0; bytes.len()];
        stream.set_read_timeout(Some(SOCKET_IDLE)).unwrap();
        let began = Instant::now();
        while stream.peek(&mut there).unwrap() < bytes.len() {
            assert!(began.elapsed() < SOCKET_IDLE, "the bytes did not come");
        }
        read(&mut stream, from.ip(), Duration::ZERO)
    }

    #[test]
    fn what_is_there_is_read_where_no_wait_can_be_set() {
        let head = |size: u64| format!("POST /send HTTP/1.1\r\nContent-Length: {size}\r\n\r\n");
        let whole = read_without_waiting(&(head(4) + "body")).unwrap();
        assert_eq!(
            (whole.body.as_slice(), whole.from_loopback),
            (&b"body"[..], true)
        );

        let began = Instant::now();
        for part in ["POST /send HTTP/1.1\r\n".to_string(), head(4) + "bo"] {
            match read_without_waiting(&part) {
                Err(NotRead::Dropped(Some(why))) => {
                    assert!(why.contains("no wait can be set"), "{why}")
                }
                other => panic!("{part:?}: {:?}", other.map(|r| r.body)),
            }
        }
        let refused = read_without_waiting(&head(DRAIN_MAX_BYTES));
        assert!(matches!(refused, Err(NotRead::Refused(answer)) if answer.status == 413));
        assert!(began.elapsed() < SOCKET_IDLE);
    }

    #[test]
    fn a_wait_that_ends_is_told_from_other_failures() {
        let why = |kind| match NotRead::from(io::Error::from(kind)) {
            NotRead::Dropped(why) => why.unwrap(),
            NotRead::Refused(_) => panic!("refused"),
        };
        assert_eq!(why(io::ErrorKind::WouldBlock), "no more came in time");
        assert_eq!(why(io::ErrorKind::TimedOut), "no more came in time");
        assert_eq!(why(io::ErrorKind::ConnectionReset), "connection reset");
    }

    #[test]
    fn one_slash_is_kept() {
        assert_eq!(one_leading_slash("//who?a=//b"), "/who?a=//b");
        assert_eq!(one_leading_slash("/who"), "/who");
    }
}
