//! Reading one HTTP request from a connection, within the limits.

use crate::answer::Answer;
use crate::length;
use crate::limits::{
    BODY_READ, DRAIN, DRAIN_MAX_BYTES, MAX_HEADERS, MAX_LINE_BYTES, READ_BYTES, SOCKET_IDLE,
};
use serde_json::json;
use std::io::{self, Read};
use std::net::TcpStream;
use std::time::{Duration, Instant};

const METHODS: &[&str] = &["GET", "POST"];

/// `target` is the path with its query, as it was sent; it is ASCII. Header names are matched without case.
#[derive(Debug)]
pub struct Request {
    pub method: String,
    pub target: String,
    headers: Vec<(String, Vec<u8>)>,
    pub body: Vec<u8>,
}

/// Why there is no request to handle.
#[derive(Debug)]
pub enum NotRead {
    /// The connection ended or stayed silent; nothing is answered.
    Dropped,
    /// The request is refused with this answer.
    Refused(Answer),
}

impl From<io::Error> for NotRead {
    fn from(_: io::Error) -> NotRead {
        NotRead::Dropped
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

/// Reads one whole request: head, then a body of the declared length.
pub fn read(stream: &mut TcpStream) -> Result<Request, NotRead> {
    stream.set_read_timeout(Some(SOCKET_IDLE))?;
    let (mut request, rest) = read_head(stream)?;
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
            request.body = read_body(stream, rest, size as usize)?;
            Ok(request)
        }
        Err(refused) => {
            if let Some(size) = refused.declared.filter(|n| *n <= DRAIN_MAX_BYTES) {
                discard(stream, size.saturating_sub(rest.len() as u64));
            }
            Err(refused.answer.into())
        }
    }
}

/// Reads up to the end of the headers; returns the request without a body, and the bytes that
/// came after the headers.
fn read_head(stream: &mut TcpStream) -> Result<(Request, Vec<u8>), NotRead> {
    let mut head = Head::default();
    let mut chunk = vec![0; READ_BYTES];
    let size = loop {
        let n = stream.read(&mut chunk)?;
        if n == 0 {
            return Err(NotRead::Dropped);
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
                (true, 0) => return Err(NotRead::Dropped),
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
            0 => Err(Answer::sentence(414, "Request-URI Too Long")),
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
fn read_body(stream: &mut TcpStream, mut body: Vec<u8>, size: usize) -> Result<Vec<u8>, NotRead> {
    let deadline = Instant::now() + BODY_READ;
    let mut chunk = vec![0; READ_BYTES];
    body.truncate(size);
    while body.len() < size {
        let Some(wait) = time_left(deadline) else {
            return Err(too_slow().into());
        };
        stream.set_read_timeout(Some(wait))?;
        let most = (size - body.len()).min(READ_BYTES);
        match stream.read(&mut chunk[..most]) {
            Ok(0) => return Err(short(body.len(), size).into()),
            Ok(n) => body.extend_from_slice(&chunk[..n]),
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) if waited(&e) && time_left(deadline).is_none() => return Err(too_slow().into()),
            Err(e) => return Err(e.into()),
        }
    }
    Ok(body)
}

/// Reads and drops up to `left` bytes, for at most `DRAIN`.
fn discard(stream: &mut TcpStream, mut left: u64) {
    let deadline = Instant::now() + DRAIN;
    let mut chunk = vec![0; READ_BYTES];
    while left > 0 {
        let Some(wait) = time_left(deadline) else {
            return;
        };
        if stream.set_read_timeout(Some(wait)).is_err() {
            return;
        }
        let most = left.min(READ_BYTES as u64) as usize;
        match stream.read(&mut chunk[..most]) {
            Ok(0) | Err(_) => return,
            Ok(n) => left -= n as u64,
        }
    }
}

/// How long the next read may wait: `SOCKET_IDLE`, less when the deadline is nearer, `None`
/// once it has passed.
fn time_left(deadline: Instant) -> Option<Duration> {
    let left = deadline.checked_duration_since(Instant::now())?;
    (!left.is_zero()).then(|| left.min(SOCKET_IDLE))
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

    /// What `Head` says of these bytes when they come in pieces of `size`.
    fn added(bytes: &[u8], size: usize) -> Result<Option<usize>, u16> {
        let mut head = Head::default();
        for piece in bytes.chunks(size) {
            match head.add(piece) {
                Ok(None) => {}
                Ok(end) => return Ok(end),
                Err(NotRead::Refused(answer)) => return Err(answer.status),
                Err(NotRead::Dropped) => return Err(0),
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

    #[test]
    fn one_slash_is_kept() {
        assert_eq!(one_leading_slash("//who?a=//b"), "/who?a=//b");
        assert_eq!(one_leading_slash("/who"), "/who");
    }
}
