//! What is to wait in the queue of a thread now.

use super::CallError;
use crate::doorbell::{Trouble, LETTERS};
use std::path::Path;
use tabc_core::canonical::hex_sha256;
use tabc_core::codex_receipts::{written, Highs};
use tabc_core::ledger::{bell, CodexNode};
use tabc_core::ring::ring_text;
use tabc_core::ring_ledger::Mode;

/// What a refusal to take our text away is remembered by.
pub const DELETION: &str = "delete";

/// Why nothing is done with a thread in this round.
#[derive(Debug)]
pub enum Stop {
    /// It cannot be told whom the mail of a node is from.
    Paused(String, Option<Trouble>),
    /// The thread belongs to another state directory.
    NotOwner,
    Call(CallError),
    Broken(Trouble),
}

impl From<CallError> for Stop {
    fn from(e: CallError) -> Stop {
        Stop::Call(e)
    }
}

/// The mail at one moment.
pub struct Mail<'a> {
    pub letters: &'a Path,
    pub mode: Mode,
    pub nodes: Vec<CodexNode>,
}

/// The text without its tag, when one is to wait, and how far it tells of each node.
pub struct Wanted {
    pub body: Option<String>,
    pub highs: Highs,
}

impl Wanted {
    pub fn nothing() -> Wanted {
        Wanted {
            body: None,
            highs: Highs::new(),
        }
    }

    /// What a refusal of it is remembered by.
    pub fn key(&self) -> String {
        match &self.body {
            None => DELETION.to_string(),
            Some(body) => hex_sha256(&format!("{body}\n{}", written(&self.highs))),
        }
    }
}

impl Mail<'_> {
    /// The nodes that are to be told in a thread.
    pub fn nodes_of<'m>(&'m self, thread: &'m str) -> impl Iterator<Item = &'m CodexNode> {
        self.nodes.iter().filter(move |one| one.thread == thread)
    }

    /// Whether the bell of a node may ring in a thread.
    pub fn is_eligible(&self, node: &str, thread: &str) -> bool {
        let mut nodes = self.nodes_of(thread);
        nodes.any(|one| one.node == node && may_ring(one))
    }

    /// The number of unread letters of a node, as far as they may be told.
    pub fn unread(&self, node: &str) -> usize {
        let one = self.nodes.iter().find(|one| one.node == node);
        one.map_or(0, open_letters)
    }

    /// Why the mail of a thread with nothing to tell is not told.
    pub fn why_silent(&self, thread: &str) -> &'static str {
        let is_shadow = self.mode == Mode::Shadow;
        if is_shadow && self.nodes_of(thread).any(|one| open_letters(one) > 0) {
            return "shadow";
        }
        match self.nodes_of(thread).any(|one| one.is_quiet) {
            true => "snoozed",
            false => "no_mail",
        }
    }

    pub fn wanted(&self, thread: &str) -> Result<Wanted, Stop> {
        let mut lines = Vec::new();
        let mut highs = Highs::new();
        for one in self.nodes_of(thread) {
            let node = &one.node;
            let high = one.unread.last().filter(|_| may_ring(one));
            let is_loud = self.mode == Mode::Live || one.has_broadcast;
            let Some(high) = high.filter(|_| is_loud) else {
                continue;
            };
            let (senders, _) = bell(self.letters, node).map_err(|fault| {
                let why = format!("sender lookup failed for {node}");
                Stop::Paused(why, Some(Trouble::with(LETTERS)(fault)))
            })?;
            let read = || Stop::Paused(format!("the mail of {node} is read"), None);
            let line = ring_text(&senders).ok_or_else(read)?;
            lines.push(format!("{node}: {line}"));
            highs.insert(node.clone(), *high);
        }
        let body = (!lines.is_empty()).then(|| lines.join("\n"));
        Ok(Wanted { body, highs })
    }
}

fn may_ring(one: &CodexNode) -> bool {
    one.enter && !one.is_quiet && !one.is_removed
}

fn open_letters(one: &CodexNode) -> usize {
    match one.is_quiet || one.is_removed {
        true => 0,
        false => one.unread.len(),
    }
}
