//! One session with the app-server of Codex: the queue of a thread, and its turns.

use super::frames::Socket;
use super::{CallError, Unavailable};
use serde_json::{json, Map, Value};
use std::ops::ControlFlow::{self, Break, Continue};
use std::path::Path;
use std::time::{Duration, Instant};

const NAME: &str = "tabc-doorbell";
const NAME_VERSION: &str = "1";

const TURNS_IN_PAGE: u32 = 20;
const PAGES_MOST: usize = 50;

/// The kind of an input that is text, and of an item of a turn that the user wrote.
const TEXT: &str = "text";
const USER_MESSAGE: &str = "userMessage";

/// What a turn says of its items when they are left out.
const NOT_LOADED: &str = "notLoaded";

/// How long things may take.
#[derive(Clone, Copy)]
pub struct Limits {
    pub connect: Duration,
    pub call: Duration,
    /// All calls of a session together.
    pub session: Duration,
}

pub const LIMITS: Limits = Limits {
    connect: Duration::from_secs(5),
    call: Duration::from_secs(15),
    session: Duration::from_secs(30),
};

/// Something that waits in the queue of a thread.
#[derive(Debug, Clone, PartialEq)]
pub struct Item {
    pub id: String,
    /// The id its sender gave it.
    pub client_id: String,
    pub text: String,
}

/// A turn of a thread, with what the user wrote in it.
#[derive(Debug, Clone, PartialEq)]
pub struct Turn {
    /// In seconds since 1970, when it is told.
    pub started_at: Option<f64>,
    pub messages: Vec<Message>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Message {
    pub client_id: String,
    /// `None` when it is anything but one text.
    pub text: Option<String>,
}

pub struct Server {
    socket: Socket,
    limits: Limits,
    /// When the session ends.
    until: Instant,
    calls: u64,
}

impl Server {
    pub fn open(path: &Path, limits: Limits) -> Result<Server, CallError> {
        let now = Instant::now();
        let mut server = Server {
            socket: Socket::open(path, now + limits.connect)?,
            limits,
            until: now + limits.session,
            calls: 0,
        };
        let who = json!({
            "clientInfo": {"name": NAME, "version": NAME_VERSION},
            "capabilities": {"experimentalApi": true},
        });
        server.call("initialize", who)?;
        server.send(json!({"jsonrpc": "2.0", "method": "initialized"}))?;
        Ok(server)
    }

    /// Everything that waits in the queue of a thread.
    pub fn queue(&mut self, thread: &str) -> Result<Vec<Item>, CallError> {
        let mut items = Vec::new();
        self.pages("thread/queue/list", json!({"threadId": thread}), |raw| {
            items.push(item(&raw)?);
            Ok(Continue::<()>(()))
        })?;
        Ok(items)
    }

    /// Puts a text at the end of the queue; returns the id it has there.
    pub fn add(&mut self, thread: &str, client_id: &str, text: &str) -> Result<String, CallError> {
        let asked = json!({
            "threadId": thread, "clientUserMessageId": client_id, "input": input(text),
        });
        let result = self.call("thread/queue/add", asked)?;
        let added = item(&result["queuedSubmission"])?;
        match added.client_id == client_id {
            true => Ok(added.id),
            false => Err(Unavailable::BadShape.into()),
        }
    }

    /// Puts another text in place of one that waits.
    pub fn update(&mut self, thread: &str, id: &str, text: &str) -> Result<(), CallError> {
        let asked = json!({
            "threadId": thread, "queuedSubmissionId": id, "input": input(text),
        });
        let result = self.call("thread/queue/update", asked)?;
        match item(&result["queuedSubmission"])?.id == id {
            true => Ok(()),
            false => Err(Unavailable::BadShape.into()),
        }
    }

    /// Takes one out of the queue; returns whether the server says that it did.
    pub fn delete(&mut self, thread: &str, id: &str) -> Result<bool, CallError> {
        let asked = json!({"threadId": thread, "queuedSubmissionId": id});
        let result = self.call("thread/queue/delete", asked)?;
        let is_deleted = object(&result)?.get("deleted").and_then(Value::as_bool);
        Ok(is_deleted.ok_or(Unavailable::BadShape)?)
    }

    /// Has the server load a thread, without the turns it had.
    pub fn resume(&mut self, thread: &str) -> Result<(), CallError> {
        let asked = json!({"threadId": thread, "excludeTurns": true});
        let result = self.call("thread/resume", asked)?;
        object(&result)?;
        Ok(())
    }

    /// Shows the turns of a thread, the newest first, until `look` breaks; returns what it broke
    /// with. Only the pages that are needed are read.
    pub fn turns<T>(
        &mut self,
        thread: &str,
        mut look: impl FnMut(Turn) -> ControlFlow<T>,
    ) -> Result<Option<T>, CallError> {
        let asked = json!({"threadId": thread, "limit": TURNS_IN_PAGE, "sortDirection": "desc"});
        self.pages("thread/turns/list", asked, |raw| Ok(look(turn(&raw)?)))
    }

    /// Shows each entry of a list that comes in pages until `look` breaks.
    fn pages<T>(
        &mut self,
        method: &str,
        mut asked: Value,
        mut look: impl FnMut(Value) -> Result<ControlFlow<T>, Unavailable>,
    ) -> Result<Option<T>, CallError> {
        let mut seen = Vec::new();
        for _ in 0..PAGES_MOST {
            let mut result = self.call(method, asked.clone())?;
            object(&result)?;
            objects(&result["data"])?;
            let next = text_or_none(&result["nextCursor"])?;
            if let Value::Array(entries) = result["data"].take() {
                for entry in entries {
                    if let Break(found) = look(entry)? {
                        return Ok(Some(found));
                    }
                }
            }
            if next.is_empty() {
                return Ok(None);
            }
            if seen.contains(&next) {
                break;
            }
            asked["cursor"] = next.as_str().into();
            seen.push(next);
        }
        Err(Unavailable::PageLimit.into())
    }

    fn send(&mut self, message: Value) -> Result<(), Unavailable> {
        self.socket.send(&message.to_string())
    }

    /// Sends a request; returns the result in its answer. Whatever else comes is passed over, also
    /// what the server asks under the same number.
    fn call(&mut self, method: &str, params: Value) -> Result<Value, CallError> {
        self.calls += 1;
        let id = self.calls;
        self.socket
            .end_at(self.until.min(Instant::now() + self.limits.call));
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))?;
        loop {
            let message = self.socket.receive()?;
            let message = serde_json::from_slice(&message).map_err(|_| Unavailable::BadShape)?;
            let Value::Object(mut answer) = message else {
                continue;
            };
            let is_asked = answer.contains_key("method");
            if is_asked || answer.get("id").and_then(Value::as_u64) != Some(id) {
                continue;
            }
            return match (answer.remove("result"), answer.remove("error")) {
                (Some(result), None) => Ok(result),
                (None, Some(error)) => Err(refusal(&error)?),
                _ => Err(Unavailable::BadShape.into()),
            };
        }
    }
}

fn input(text: &str) -> Value {
    json!([{"type": TEXT, "text": text}])
}

fn object(raw: &Value) -> Result<&Map<String, Value>, Unavailable> {
    raw.as_object().ok_or(Unavailable::BadShape)
}

/// The refusal in an answer: a code and words.
fn refusal(raw: &Value) -> Result<CallError, Unavailable> {
    Ok(CallError::Refused {
        code: raw["code"].as_i64().ok_or(Unavailable::BadShape)?,
        message: text(&raw["message"])?,
    })
}

fn objects(raw: &Value) -> Result<&[Value], Unavailable> {
    match raw {
        Value::Array(all) if all.iter().all(Value::is_object) => Ok(all),
        _ => Err(Unavailable::BadShape),
    }
}

fn text(raw: &Value) -> Result<String, Unavailable> {
    raw.as_str()
        .map(str::to_string)
        .ok_or(Unavailable::BadShape)
}

/// A text; none is an empty one.
fn text_or_none(raw: &Value) -> Result<String, Unavailable> {
    match raw {
        Value::Null => Ok(String::new()),
        told => text(told),
    }
}

/// A list of things that each tell their kind, with that. A kind that is not known is none of
/// ours; without one the thing is misshapen.
fn kinds<'a>(raw: &'a Value) -> Result<Vec<(&'a str, &'a Value)>, Unavailable> {
    let with_kind = |one: &'a Value| Some((one["type"].as_str()?, one));
    let all = objects(raw)?.iter().map(with_kind);
    all.collect::<Option<_>>().ok_or(Unavailable::BadShape)
}

fn item(raw: &Value) -> Result<Item, Unavailable> {
    object(raw)?;
    let id = text(&raw["id"])?;
    if id.is_empty() {
        return Err(Unavailable::BadShape);
    }
    let texts = texts(&raw["input"])?;
    Ok(Item {
        id,
        client_id: text(&raw["clientUserMessageId"])?,
        text: texts.into_iter().flatten().collect(),
    })
}

/// The texts of an input; `None` for each part that is anything else.
fn texts(raw: &Value) -> Result<Vec<Option<String>>, Unavailable> {
    let part = |(kind, part): (&str, &Value)| match kind {
        TEXT => text(&part["text"]).map(Some),
        _ => Ok(None),
    };
    kinds(raw)?.into_iter().map(part).collect()
}

fn turn(raw: &Value) -> Result<Turn, Unavailable> {
    if raw["itemsView"] == NOT_LOADED {
        return Err(Unavailable::BadShape);
    }
    let items = kinds(&raw["items"])?.into_iter();
    let written = items.filter(|(kind, _)| *kind == USER_MESSAGE);
    let messages = written
        .map(|(_, item)| message(item))
        .collect::<Result<_, _>>()?;
    let started_at = match &raw["startedAt"] {
        Value::Null => None,
        told => Some(told.as_f64().ok_or(Unavailable::BadShape)?),
    };
    Ok(Turn {
        started_at,
        messages,
    })
}

fn message(raw: &Value) -> Result<Message, Unavailable> {
    let mut texts = texts(&raw["content"])?;
    let only = texts.pop().filter(|_| texts.is_empty());
    Ok(Message {
        client_id: text_or_none(&raw["clientId"])?,
        text: only.flatten(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::sync::mpsc::{channel, Receiver};
    use std::{env, fs, process, thread};

    const SWITCHED: &str = "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n";
    const WHOLE_TEXT: u8 = 0x81;
    const PART_OF_TEXT: u8 = 0x01;
    const LAST_PART: u8 = 0x80;
    const PING: u8 = 0x89;
    const PONG: u8 = 0x8a;
    const CLOSE: u8 = 0x88;

    fn frame(first: u8, bytes: &[u8]) -> Vec<u8> {
        let mut frame = vec![first];
        match bytes.len() {
            short @ ..126 => frame.push(short as u8),
            length @ ..65_536 => {
                frame.push(126);
                frame.extend((length as u16).to_be_bytes());
            }
            length => {
                frame.push(127);
                frame.extend((length as u64).to_be_bytes());
            }
        }
        frame.extend(bytes);
        frame
    }

    fn answer(id: &Value, what: Value) -> Vec<u8> {
        let mut answer = what;
        answer["id"] = id.clone();
        frame(WHOLE_TEXT, answer.to_string().as_bytes())
    }

    /// The first byte of a frame of the client, and its bytes; `None` when it is gone.
    fn received(stream: &mut UnixStream) -> Option<(u8, Vec<u8>)> {
        let mut two = [0; 2];
        stream.read_exact(&mut two).ok()?;
        assert_ne!(two[1] & 0x80, 0, "a client masks its frames");
        let size = match two[1] & 0x7f {
            126 => 2,
            127 => 8,
            short => {
                return Some((two[0], unmasked(stream, short.into())?));
            }
        };
        let mut length = [0; 8];
        stream.read_exact(&mut length[8 - size..]).ok()?;
        Some((two[0], unmasked(stream, u64::from_be_bytes(length))?))
    }

    fn unmasked(stream: &mut UnixStream, length: u64) -> Option<Vec<u8>> {
        let mut mask = [0; 4];
        stream.read_exact(&mut mask).ok()?;
        let mut bytes = vec![0; length as usize];
        stream.read_exact(&mut bytes).ok()?;
        let mask = mask.into_iter().cycle();
        Some(bytes.iter().zip(mask).map(|(b, m)| b ^ m).collect())
    }

    /// The first byte of a frame and what is in it.
    type Frame = (u8, Vec<u8>);

    /// Opens a session with a server that answers each request after the first with the bytes
    /// `answers` makes, and closes when there are none. Also returns every frame that came.
    fn session(
        name: &str,
        head: &'static str,
        limits: Limits,
        mut answers: impl FnMut(&Value) -> Vec<Vec<u8>> + Send + 'static,
    ) -> (Result<Server, CallError>, Receiver<Frame>) {
        let path = env::temp_dir().join(format!("tabd-{name}-{}.sock", process::id()));
        let _ = fs::remove_file(&path);
        let listener = UnixListener::bind(&path).unwrap();
        let (tell, told) = channel();
        thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut asked = Vec::new();
            while !asked.ends_with(b"\r\n\r\n") {
                let mut byte = [0];
                stream.read_exact(&mut byte).unwrap();
                asked.extend(byte);
            }
            let _ = stream.write_all(head.as_bytes());
            while let Some((first, bytes)) = received(&mut stream) {
                let message = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
                let _ = tell.send((first, bytes));
                let Some(id) = message.get("id") else {
                    continue;
                };
                let frames = match message["method"] == "initialize" {
                    true => vec![answer(id, json!({"result": {}}))],
                    false => answers(&message),
                };
                for frame in &frames {
                    let _ = stream.write_all(frame);
                }
                if frames.is_empty() {
                    return;
                }
            }
        });
        let server = Server::open(&path, limits);
        fs::remove_file(&path).unwrap();
        (server, told)
    }

    /// A session whose server gives every request the same answer.
    fn with(name: &str, what: Value) -> Server {
        let answers = move |asked: &Value| vec![answer(&asked["id"], what.clone())];
        session(name, SWITCHED, LIMITS, answers).0.unwrap()
    }

    fn unavailable<T>(why: Unavailable) -> Result<T, CallError> {
        Err(why.into())
    }

    #[test]
    fn every_call_asks_and_understands() {
        let answers = |asked: &Value| {
            let is_second = asked["params"]["cursor"] == "2";
            let result = match asked["method"].as_str().unwrap() {
                "thread/queue/list" if is_second => {
                    json!({"data": [{"id": "b", "clientUserMessageId": "", "input": []}]})
                }
                "thread/queue/list" => json!({"nextCursor": "2", "data": [{
                    "id": "a", "clientUserMessageId": "tabc-1",
                    "input": [{"type": "text", "text": "x"}, {"type": "image"}, {"type": "text", "text": "y"}],
                }]}),
                "thread/queue/add" => {
                    json!({"queuedSubmission": {"id": "new", "clientUserMessageId": "tabc-2", "input": []}})
                }
                "thread/queue/delete" => json!({"deleted": false}),
                "thread/resume" => json!({}),
                _ => {
                    let error = json!({"error": {"code": -32600, "message": "not found"}});
                    return vec![answer(&asked["id"], error)];
                }
            };
            vec![answer(&asked["id"], json!({"result": result}))]
        };
        let (server, told) = session("calls", SWITCHED, LIMITS, answers);
        let mut server = server.unwrap();
        let queue = server.queue("T").unwrap();
        let found: Vec<_> = queue
            .iter()
            .map(|item| (&*item.id, &*item.client_id, &*item.text))
            .collect();
        assert_eq!(found, [("a", "tabc-1", "xy"), ("b", "", "")]);
        assert_eq!(server.add("T", "tabc-2", "hi"), Ok("new".into()));
        assert_eq!(server.delete("T", "a"), Ok(false));
        assert_eq!(server.resume("T"), Ok(()));
        let refused = server.update("T", "a", "x").unwrap_err();
        assert_eq!(refused.to_string(), "refused -32600");
        drop(server);

        let told: Vec<_> = told.iter().collect();
        assert_eq!(told.last().unwrap().0, CLOSE);
        let told: Vec<Value> = told[..told.len() - 1]
            .iter()
            .map(|(_, bytes)| serde_json::from_slice(bytes).unwrap())
            .collect();
        let asked: Vec<_> = told
            .iter()
            .map(|message| {
                (
                    message["method"].as_str().unwrap(),
                    message["params"].clone(),
                )
            })
            .collect();
        let text = json!([{"type": "text", "text": "hi"}]);
        let expected = [
            (
                "initialize",
                json!({
                    "clientInfo": {"name": "tabc-doorbell", "version": "1"},
                    "capabilities": {"experimentalApi": true},
                }),
            ),
            ("initialized", Value::Null),
            ("thread/queue/list", json!({"threadId": "T"})),
            ("thread/queue/list", json!({"threadId": "T", "cursor": "2"})),
            (
                "thread/queue/add",
                json!({"threadId": "T", "clientUserMessageId": "tabc-2", "input": text}),
            ),
            (
                "thread/queue/delete",
                json!({"threadId": "T", "queuedSubmissionId": "a"}),
            ),
            (
                "thread/resume",
                json!({"threadId": "T", "excludeTurns": true}),
            ),
            (
                "thread/queue/update",
                json!({
                    "threadId": "T", "queuedSubmissionId": "a", "input": [{"type": "text", "text": "x"}],
                }),
            ),
        ];
        assert_eq!(asked, expected);
    }

    #[test]
    fn turns_are_read_only_as_far_as_needed() {
        let answers = |asked: &Value| {
            let result = match asked["params"]["cursor"].as_str() {
                None => json!({"nextCursor": "2", "data": [{"startedAt": 3, "items": [
                    {"type": "agentMessage", "clientId": 5},
                    {"type": "userMessage", "clientId": "one", "content": [{"type": "text", "text": "x"}]},
                    {"type": "userMessage", "clientId": "two", "content": [{"type": "text", "text": "y"}, {"type": "image"}]},
                ]}]}),
                Some(_) => json!({"data": [{"startedAt": 2.5, "items": []}, {"items": []}]}),
            };
            vec![answer(&asked["id"], json!({"result": result}))]
        };
        let (server, told) = session("turns", SWITCHED, LIMITS, answers);
        let mut server = server.unwrap();
        let first = server.turns("T", Break).unwrap().unwrap();
        let message = |client_id: &str, text: Option<&str>| Message {
            client_id: client_id.into(),
            text: text.map(Into::into),
        };
        let messages = vec![message("one", Some("x")), message("two", None)];
        assert_eq!(
            first,
            Turn {
                started_at: Some(3.0),
                messages
            }
        );
        assert_eq!(told.try_iter().count(), 3);
        let mut starts = Vec::new();
        let all = server.turns("T", |turn| {
            starts.push(turn.started_at);
            Continue::<()>(())
        });
        assert_eq!((all, starts), (Ok(None), vec![Some(3.0), Some(2.5), None]));
    }

    #[test]
    fn an_answer_may_come_in_parts_and_among_others() {
        let long = "x".repeat(70_000);
        let sent = long.clone();
        let answers = move |asked: &Value| {
            let whole = json!({"id": asked["id"], "result": {"data": [{"id": &sent, "clientUserMessageId": "", "input": []}]}}).to_string();
            let (one, two) = whole.as_bytes().split_at(10);
            vec![
                frame(PING, b"p"),
                answer(&json!(999), json!({"result": {}})),
                frame(WHOLE_TEXT, br#"{"method": "thread/status"}"#),
                frame(PART_OF_TEXT, one),
                frame(PONG, b""),
                frame(LAST_PART, two),
            ]
        };
        let (server, told) = session("parts", SWITCHED, LIMITS, answers);
        assert_eq!(server.unwrap().queue("T").unwrap()[0].id, long);
        assert!(told.iter().any(|frame| frame == (PONG, b"p".to_vec())));
    }

    #[test]
    fn what_the_server_asks_under_the_number_of_a_call_is_no_answer() {
        let answers = |asked: &Value| {
            let approval = json!({"method": "item/commandExecution/requestApproval", "params": {}});
            let both = json!({"method": "thread/status", "result": "no answer"});
            vec![
                answer(&asked["id"], approval.clone()),
                answer(&json!("1"), approval.clone()),
                answer(&asked["id"], approval),
                answer(&asked["id"], both),
                answer(&asked["id"], json!({"result": {}})),
            ]
        };
        let (server, _told) = session("number", SWITCHED, LIMITS, answers);
        assert_eq!(server.unwrap().resume("T"), Ok(()));
    }

    #[test]
    fn a_server_that_is_not_there_or_goes_away_is_unavailable() {
        let nowhere = Server::open(Path::new("/nowhere/codex.sock"), LIMITS);
        assert_eq!(nowhere.err(), Some(Unavailable::ConnectFailed.into()));
        let short = Limits {
            connect: Duration::from_millis(300),
            ..LIMITS
        };
        let refused = "HTTP/1.1 403 Forbidden\r\n\r\n";
        for (n, head, limits, why) in [
            (0, refused, LIMITS, Unavailable::ConnectFailed),
            (1, "HTTP/1.1 101 Switch", short, Unavailable::Timeout),
        ] {
            let (server, _told) = session(&format!("head{n}"), head, limits, |_| vec![]);
            assert_eq!(server.err(), Some(why.into()), "{head}");
        }
        for (n, last) in [
            None,
            Some(frame(CLOSE, b"")),
            Some(vec![WHOLE_TEXT, 9, b'{']),
        ]
        .into_iter()
        .enumerate()
        {
            let mut last = Some(last);
            let answers = move |_: &Value| last.take().flatten().into_iter().collect();
            let (server, _told) = session(&format!("gone{n}"), SWITCHED, LIMITS, answers);
            let mut server = server.unwrap();
            if n == 2 {
                server.limits.call = Duration::from_millis(300);
                assert_eq!(server.queue("T"), unavailable(Unavailable::Timeout));
            } else {
                assert_eq!(server.queue("T"), unavailable(Unavailable::ConnectFailed));
            }
        }
    }

    #[test]
    fn a_call_and_a_session_end_in_time_whatever_else_comes() {
        let short = Duration::from_millis(400);
        for n in 0..2 {
            let path = env::temp_dir().join(format!("tabd-slow{n}-{}.sock", process::id()));
            let _ = fs::remove_file(&path);
            let listener = UnixListener::bind(&path).unwrap();
            thread::spawn(move || {
                let (mut stream, _) = listener.accept().unwrap();
                let mut room = [0; 4096];
                let _ = stream.read(&mut room);
                let _ = stream.write_all(SWITCHED.as_bytes());
                let _ = stream.write_all(&answer(&json!(1), json!({"result": {}})));
                while stream.write_all(&frame(WHOLE_TEXT, b"{}")).is_ok() {
                    thread::sleep(Duration::from_millis(50));
                }
            });
            let opened = Instant::now();
            let mut server = Server::open(&path, LIMITS).unwrap();
            fs::remove_file(&path).unwrap();
            let begun = Instant::now();
            assert!((opened..=begun).contains(&(server.until - LIMITS.session)));
            match n {
                0 => server.limits.call = short,
                _ => server.until = begun + short,
            }
            assert_eq!(server.queue("T"), unavailable(Unavailable::Timeout));
            assert!(begun.elapsed() < LIMITS.call, "{n}");
        }
    }

    #[test]
    fn a_list_that_does_not_end_is_given_up() {
        let same = json!({"result": {"data": [], "nextCursor": "1"}});
        let mut server = with("same", same);
        assert_eq!(server.queue("T"), unavailable(Unavailable::PageLimit));
        assert_eq!(server.calls, 3);

        let mut page = 0;
        let answers = move |asked: &Value| {
            page += 1;
            let result = json!({"data": [], "nextCursor": page.to_string()});
            vec![answer(&asked["id"], json!({"result": result}))]
        };
        let mut server = session("endless", SWITCHED, LIMITS, answers).0.unwrap();
        assert_eq!(server.queue("T"), unavailable(Unavailable::PageLimit));
        assert_eq!(server.calls as usize, 1 + PAGES_MOST);
    }

    /// The value with each part of it left out, and with each of another kind in its place; with
    /// the names of the way to that part.
    fn misshapen(value: &Value) -> Vec<(String, Value)> {
        let others = [
            json!(null),
            json!(5),
            json!("?"),
            json!(true),
            json!({}),
            json!([]),
        ];
        let is_same_kind =
            |a: &Value, b: &Value| std::mem::discriminant(a) == std::mem::discriminant(b);
        let mut ways: Vec<String> = vec![String::new()];
        let mut at = 0;
        while at < ways.len() {
            let way = ways[at].clone();
            match value.pointer(&way).unwrap() {
                Value::Object(all) => ways.extend(all.keys().map(|key| format!("{way}/{key}"))),
                Value::Array(all) => ways.extend((0..all.len()).map(|n| format!("{way}/{n}"))),
                _ => {}
            }
            at += 1;
        }
        let mut found = Vec::new();
        for way in ways {
            let part = value.pointer(&way).unwrap();
            for other in others.iter().filter(|other| !is_same_kind(part, other)) {
                let mut changed = value.clone();
                *changed.pointer_mut(&way).unwrap() = other.clone();
                found.push((format!("{way} = {other}"), changed));
            }
            let (above, key) = way.rsplit_once('/').unwrap_or_default();
            let mut changed = value.clone();
            if let Some(Value::Object(all)) = changed.pointer_mut(above) {
                if all.remove(key).is_some() {
                    found.push((format!("{way} left out"), changed));
                }
            }
        }
        found
    }

    /// The parts that may be nothing: what is told of them, and not that they are misshapen.
    const MAY_BE_NOTHING: [&str; 2] = ["/clientId", "/startedAt"];

    #[test]
    fn no_part_of_an_answer_can_be_misshapen_and_change_what_is_understood() {
        let input = json!([{"type": "text", "text": "a"}, {"type": "image", "url": "u"}]);
        let waits = json!({"id": "a", "clientUserMessageId": "c", "input": input});
        let message = json!({"type": "userMessage", "id": "m", "clientId": "c",
            "content": [{"type": "text", "text": "a"}]});
        let two = json!({"type": "userMessage", "id": "n", "clientId": "d", "content": input});
        let turn = json!({"id": "t", "status": "completed", "itemsView": "summary",
            "startedAt": 5, "items": [message, two, {"type": "reasoning", "id": "r"}]});
        type Read = fn(&Value) -> Result<String, CallError>;
        let reads: [(&str, Value, Read); 4] = [
            ("item", waits, |raw| Ok(format!("{:?}", item(raw)?))),
            ("turn", turn, |raw| Ok(format!("{:?}", super::turn(raw)?))),
            ("refusal", json!({"code": -32600, "message": "x"}), |raw| {
                Ok(format!("{:?}", refusal(raw)?))
            }),
            ("texts", input, |raw| Ok(format!("{:?}", texts(raw)?))),
        ];
        let mut tried = 0;
        for (name, good, read) in reads {
            let understood = read(&good).unwrap();
            for (how, changed) in misshapen(&good) {
                tried += 1;
                let is_nothing = |part: &&str| {
                    how.ends_with(&format!("{part} left out"))
                        || how.ends_with(&format!("{part} = null"))
                };
                if MAY_BE_NOTHING.iter().any(is_nothing) {
                    assert!(read(&changed).is_ok(), "{name}{how}");
                    continue;
                }
                let is_right = match read(&changed) {
                    Err(e) => e == Unavailable::BadShape.into(),
                    Ok(now) => now == understood,
                };
                assert!(is_right, "{name}{how}: {:?}", read(&changed));
            }
        }
        assert!(tried > 150, "{tried}");
        let left_out = json!({"id": "t", "itemsView": "notLoaded", "items": []});
        assert_eq!(super::turn(&left_out).err(), Some(Unavailable::BadShape));
    }

    #[test]
    fn an_answer_of_another_shape_is_not_understood() {
        let bad = Some(CallError::from(Unavailable::BadShape));
        let whole = json!({"id": "a", "clientUserMessageId": "c", "input": []});
        let good = json!({"data": [], "queuedSubmission": whole, "deleted": true});
        let results = [
            json!({}),
            json!({"error": null}),
            json!({"error": {}}),
            json!({"error": "no"}),
            json!({"error": {"message": "unknown"}}),
            json!({"error": {"code": -32600}}),
            json!({"error": {"code": "-32600", "message": "x"}}),
            json!({"error": {"code": -32600, "message": 5}}),
            json!({"error": {"code": -32600, "message": "x"}, "result": good}),
            json!({"error": null, "result": good}),
            json!({"result": null}),
            json!({"result": {}}),
            json!({"result": {"data": null, "queuedSubmission": {"id": "a"}, "deleted": null}}),
            json!({"result": {"data": [{"id": "a", "input": []}], "queuedSubmission": {"id": "b", "clientUserMessageId": "d", "input": []}}}),
            json!({"result": []}),
            json!({"result": {"data": "x", "queuedSubmission": null, "deleted": 1}}),
            json!({"result": {"data": [[]], "queuedSubmission": {"id": ""}}}),
            json!({"result": {"data": [{"id": 5, "startedAt": "x"}], "queuedSubmission": {"id": 5}}}),
            json!({"result": {"data": [], "nextCursor": 5, "queuedSubmission": {"id": "a", "input": 5}}}),
        ];
        for (n, result) in results.into_iter().enumerate() {
            let mut server = with(&format!("shape{n}"), result.clone());
            assert_eq!(server.queue("T").err(), bad, "queue of {result}");
            let turns = server.turns("T", |_| Continue::<()>(()));
            assert_eq!(turns.err(), bad, "turns of {result}");
            assert_eq!(server.add("T", "c", "x").err(), bad, "add of {result}");
            assert_eq!(
                server.update("T", "a", "x").err(),
                bad,
                "update of {result}"
            );
            assert_eq!(server.delete("T", "a").err(), bad, "delete of {result}");
        }
    }
}
