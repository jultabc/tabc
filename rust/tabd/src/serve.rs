//! Taking connections: one thread and one request for each.

use crate::answer::Answer;
use crate::limits::SOCKET_IDLE;
use crate::log;
use crate::request::{self, NotRead};
use crate::routes::{self, Server};
use std::net::{IpAddr, Shutdown, TcpListener, TcpStream};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

/// How long to wait after a connection could not be taken, such as when no file is left to open.
const AFTER_FAILURE: Duration = Duration::from_millis(100);

/// Serves until the process ends.
pub fn forever(listener: &TcpListener, server: Server) -> ! {
    let server = Arc::new(server);
    loop {
        let taken = listener.accept().and_then(|(stream, from)| {
            let server = Arc::clone(&server);
            thread::Builder::new().spawn(move || connection(stream, from.ip(), &server))
        });
        if let Err(e) = taken {
            log::line(format_args!("connection not taken: {e}"));
            thread::sleep(AFTER_FAILURE);
        }
    }
}

fn connection(mut stream: TcpStream, from: IpAddr, server: &Server) {
    let (asked, answer) = match request::read(&mut stream, from, SOCKET_IDLE) {
        Err(NotRead::Dropped(why)) => {
            if let Some(why) = why {
                log::line(format_args!("{from} request not read: {why}"));
            }
            return;
        }
        Err(NotRead::Refused(answer)) => ("-".to_string(), answer),
        Ok(request) => {
            let asked = format!("{} {}", request.method, request.path());
            // A panic is answered like any other failure and ends this request only.
            let done = catch_unwind(AssertUnwindSafe(|| routes::answer(server, &request)));
            (asked, done.unwrap_or_else(|_| Answer::internal()))
        }
    };
    log::line(format_args!(
        "{from} \"{}\" {}",
        asked.escape_debug(),
        answer.status
    ));
    if let Err(e) = answer
        .write_to(&mut stream)
        .and_then(|()| stream.shutdown(Shutdown::Write))
    {
        log::line(format_args!("{from} answer not delivered: {e}"));
    }
}
