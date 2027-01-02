//! Messages over a websocket on a local socket, as its client.

use super::Unavailable;
use std::io::{self, BufRead, BufReader, ErrorKind, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::{Duration, Instant};
use tabc_core::random;

const HEAD_MOST: u64 = 65_536;
const FRAME_MOST: u64 = 16 * 1024 * 1024;

/// The first line of the answer of a server that goes on as a websocket.
const SWITCHED: &str = "HTTP/1.1 101";

/// Of the first byte of a frame: it is the last of its message, and its kind.
const LAST: u8 = 0x80;
const KIND: u8 = 0x0f;

/// Of the second byte: the bytes are masked, and the length or how long the length is.
const MASKED: u8 = 0x80;
const LENGTH: u8 = 0x7f;
const IN_2_BYTES: u8 = 126;
const IN_8_BYTES: u8 = 127;

const MORE: u8 = 0x0;
const TEXT: u8 = 0x1;
const BINARY: u8 = 0x2;
const CLOSE: u8 = 0x8;
const PING: u8 = 0x9;
const PONG: u8 = 0xa;

/// A socket whose reads and writes all end at one moment.
struct Timed {
    stream: UnixStream,
    until: Instant,
}

impl Timed {
    fn left(&self) -> io::Result<Option<Duration>> {
        match self.until.saturating_duration_since(Instant::now()) {
            Duration::ZERO => Err(ErrorKind::TimedOut.into()),
            left => Ok(Some(left)),
        }
    }
}

impl Read for Timed {
    fn read(&mut self, room: &mut [u8]) -> io::Result<usize> {
        self.stream.set_read_timeout(self.left()?)?;
        self.stream.read(room)
    }
}

impl Write for Timed {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.stream.set_write_timeout(self.left()?)?;
        self.stream.write(bytes)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

impl From<io::Error> for Unavailable {
    fn from(e: io::Error) -> Unavailable {
        match e.kind() {
            ErrorKind::TimedOut | ErrorKind::WouldBlock => Unavailable::Timeout,
            _ => Unavailable::ConnectFailed,
        }
    }
}

pub struct Socket(BufReader<Timed>);

impl Socket {
    /// Connects, and goes on as a websocket.
    pub fn open(path: &Path, until: Instant) -> Result<Socket, Unavailable> {
        let stream = UnixStream::connect(path)?;
        let mut socket = Socket(BufReader::new(Timed { stream, until }));
        // Sixteen bytes in base 64, ten of them random.
        let key = format!("{}AA==", random::hexadecimal::<10>()?);
        let asked = format!(
            "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\
             Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        );
        socket.0.get_mut().write_all(asked.as_bytes())?;
        match socket.head()?.starts_with(SWITCHED.as_bytes()) {
            true => Ok(socket),
            false => Err(Unavailable::ConnectFailed),
        }
    }

    /// The first line of the head of the answer; what follows the head is still to be read.
    fn head(&mut self) -> Result<Vec<u8>, Unavailable> {
        let mut head = (&mut self.0).take(HEAD_MOST);
        let mut first = None;
        loop {
            let mut line = Vec::new();
            head.read_until(b'\n', &mut line)?;
            match line.as_slice() {
                b"\r\n" => return Ok(first.unwrap_or_default()),
                [.., b'\n'] => first.get_or_insert(line),
                _ if head.limit() == 0 => return Err(Unavailable::BadShape),
                _ => return Err(Unavailable::ConnectFailed),
            };
        }
    }

    /// From now on everything ends at this moment.
    pub fn end_at(&mut self, until: Instant) {
        self.0.get_mut().until = until;
    }

    pub fn send(&mut self, text: &str) -> Result<(), Unavailable> {
        self.send_frame(TEXT, text.as_bytes())
    }

    fn send_frame(&mut self, kind: u8, bytes: &[u8]) -> Result<(), Unavailable> {
        let mut frame = vec![LAST | kind];
        let length = bytes.len();
        if length < IN_2_BYTES.into() {
            frame.push(MASKED | length as u8);
        } else if let Ok(length) = u16::try_from(length) {
            frame.push(MASKED | IN_2_BYTES);
            frame.extend(length.to_be_bytes());
        } else {
            frame.push(MASKED | IN_8_BYTES);
            frame.extend((length as u64).to_be_bytes());
        }
        let mask = random::bytes()?;
        frame.extend(mask);
        frame.extend(masked(bytes, mask));
        Ok(self.0.get_mut().write_all(&frame)?)
    }

    /// The next whole message.
    pub fn receive(&mut self) -> Result<Vec<u8>, Unavailable> {
        let mut message = Vec::new();
        loop {
            let (first, bytes) = self.frame()?;
            match first & KIND {
                PING => self.send_frame(PONG, &bytes)?,
                PONG => {}
                CLOSE => return Err(Unavailable::ConnectFailed),
                TEXT | BINARY | MORE => {
                    message.extend(bytes);
                    if first & LAST != 0 {
                        return Ok(message);
                    }
                }
                _ => return Err(Unavailable::BadShape),
            }
        }
    }

    /// The first byte of a frame, and its bytes.
    fn frame(&mut self) -> Result<(u8, Vec<u8>), Unavailable> {
        let [first, second] = self.bytes()?;
        let length = match second & LENGTH {
            IN_2_BYTES => u16::from_be_bytes(self.bytes()?).into(),
            IN_8_BYTES => u64::from_be_bytes(self.bytes()?),
            length => length.into(),
        };
        if length > FRAME_MOST {
            return Err(Unavailable::BadShape);
        }
        let mask = match second & MASKED {
            0 => [0; 4],
            _ => self.bytes()?,
        };
        let mut bytes = Vec::new();
        (&mut self.0).take(length).read_to_end(&mut bytes)?;
        match bytes.len() as u64 == length {
            true => Ok((first, masked(&bytes, mask).collect())),
            false => Err(Unavailable::ConnectFailed),
        }
    }

    fn bytes<const SIZE: usize>(&mut self) -> Result<[u8; SIZE], Unavailable> {
        let mut bytes = [0; SIZE];
        self.0.read_exact(&mut bytes)?;
        Ok(bytes)
    }
}

impl Drop for Socket {
    /// Says goodbye; the server learns of the end also without it.
    fn drop(&mut self) {
        let _ = self.send_frame(CLOSE, &[]);
    }
}

fn masked(bytes: &[u8], mask: [u8; 4]) -> impl Iterator<Item = u8> + '_ {
    bytes
        .iter()
        .zip(mask.into_iter().cycle())
        .map(|(b, m)| b ^ m)
}
