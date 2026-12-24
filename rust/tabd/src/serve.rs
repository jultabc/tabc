//! Taking connections: one thread and one request for each.

use crate::answer::Answer;
use crate::limits::SOCKET_IDLE;
use crate::log;
use crate::request::{self, NotRead};
use crate::routes::{self, Server};
use std::io;
use std::net::{IpAddr, Shutdown, TcpListener, TcpStream};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::process;
use std::sync::Arc;
use std::thread;
use std::time::Duration;
use tabc_core::consts::EXIT_TRY_AGAIN;

/// How long to wait after a connection could not be taken, such as when no file is left to open.
const AFTER_FAILURE: Duration = Duration::from_millis(100);

/// Serves until the process ends.
pub fn forever(listener: &TcpListener, server: Arc<Server>) -> ! {
    loop {
        let server = Arc::clone(&server);
        each(listener.accept(), move |(stream, from)| {
            connection(stream, from.ip(), &server)
        });
    }
}

/// Runs `answer` in a thread of its own on a connection that was taken; waits a little when none
/// was.
pub fn each<C: Send + 'static>(taken: io::Result<C>, answer: impl FnOnce(C) + Send + 'static) {
    let started = taken.and_then(|taken| thread::Builder::new().spawn(move || answer(taken)));
    if let Err(e) = started {
        log::line(format_args!("connection not taken: {e}"));
        thread::sleep(AFTER_FAILURE);
    }
}

/// Ends the server, whose ledger was moved: a write would go to a file nobody else reads.
pub fn end_moved() -> ! {
    log::line("the ledger was moved — ending");
    process::exit(EXIT_TRY_AGAIN.into());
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
    if answer.ends {
        end_moved();
    }
}
