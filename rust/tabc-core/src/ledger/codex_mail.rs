//! What the doorbell reads of a ledger for the threads of Codex: the nodes whose bell is the queue
//! of a thread, and their unread mail.

use super::nodes::REMOVED;
use super::presence::quiet;
use super::read::read_only;
use crate::codex_thread::ADAPTER;
use crate::error::Fault;
use crate::states::{self, UNREAD};
use rusqlite::OptionalExtension;
use std::path::Path;

/// A node whose bell is the queue of a thread.
#[derive(Debug, Clone, PartialEq)]
pub struct CodexNode {
    pub node: String,
    /// The thread, as it was registered.
    pub thread: String,
    /// Whether the node is to be told there.
    pub enter: bool,
    pub is_quiet: bool,
    pub is_removed: bool,
    /// The numbers of its unread deliveries, ascending.
    pub unread: Vec<i64>,
    pub has_broadcast: bool,
}

/// Takes the path of a ledger; returns those nodes, ordered by node, all at one moment.
pub fn codex_nodes(ledger: &Path) -> Result<Vec<CodexNode>, Fault> {
    let con = read_only(ledger)?;
    let tx = con.unchecked_transaction()?;
    let mut nodes = tx
        .prepare(&format!(
            "SELECT node_id, target, auto_enter, node_id IN {REMOVED} FROM tab_routes \
              WHERE adapter = ?1 AND revoked_at IS NULL ORDER BY node_id"
        ))?
        .query_map([ADAPTER], |r| {
            Ok(CodexNode {
                node: r.get(0)?,
                thread: r.get(1)?,
                enter: r.get(2)?,
                is_quiet: false,
                is_removed: r.get(3)?,
                unread: Vec::new(),
                has_broadcast: false,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut unread = tx.prepare(&format!(
        "SELECT d.id, m.broadcast FROM deliveries d JOIN messages m ON m.id = d.message_id \
          WHERE d.recipient_id = ?1 AND d.state IN ({}) ORDER BY d.id",
        states::sql_list(UNREAD)
    ))?;
    for one in &mut nodes {
        one.is_quiet = quiet(&tx, &one.node)?.is_some();
        let mut rows = unread.query([&one.node])?;
        while let Some(row) = rows.next()? {
            one.unread.push(row.get(0)?);
            one.has_broadcast |= row.get::<_, bool>(1)?;
        }
    }
    Ok(nodes)
}

/// Takes the path of a ledger and numbers of deliveries; returns the states of those that are
/// there.
pub fn states_of(ledger: &Path, deliveries: &[i64]) -> Result<Vec<(i64, String)>, Fault> {
    let con = read_only(ledger)?;
    let mut state = con.prepare("SELECT state FROM deliveries WHERE id = ?1")?;
    let mut found = Vec::new();
    for id in deliveries {
        let state = state.query_row([id], |r| r.get(0)).optional()?;
        found.extend(state.map(|state| (*id, state)));
    }
    Ok(found)
}
