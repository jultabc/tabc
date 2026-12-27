//! What the doorbell reads of a ledger: which nodes have unread mail, who it is from and where
//! their bell rings.

use super::inbox::{senders, UnreadSender};
use super::nodes::REMOVED;
use super::presence::quiet;
use super::read::read_only;
use crate::error::Fault;
use crate::states::{self, UNREAD};
use rusqlite::{Connection, OptionalExtension};
use std::path::Path;

/// The unread mail of one node.
#[derive(Debug, PartialEq)]
pub struct Waiting {
    pub node: String,
    pub letters: Vec<String>,
    /// The highest number of a delivery among them.
    pub highest: i64,
    pub has_broadcast: bool,
}

impl Waiting {
    /// The node, and how far its mail goes.
    pub fn until(&self) -> (&str, i64) {
        (&self.node, self.highest)
    }
}

/// Where the bell of a node rings.
#[derive(Debug, PartialEq)]
pub struct Bell {
    pub adapter: String,
    pub target: String,
    /// Whether Enter follows the line.
    pub enter: bool,
    /// When the node was last registered there.
    pub registered_at: String,
}

/// Takes the path of a ledger; returns the unread mail of every node, ordered by node. Nodes that
/// were removed or are quiet are left out.
pub fn waiting(ledger: &Path) -> Result<Vec<Waiting>, Fault> {
    let con = read_only(ledger)?;
    let mut statement = con.prepare(&format!(
        "SELECT d.recipient_id, d.message_id, d.id, m.broadcast \
           FROM deliveries d JOIN messages m ON m.id = d.message_id \
          WHERE d.state IN ({}) AND d.recipient_id NOT IN {REMOVED} \
          ORDER BY d.recipient_id, d.id",
        states::sql_list(UNREAD)
    ))?;
    let mut rows = statement.query([])?;
    let mut found: Vec<Waiting> = Vec::new();
    while let Some(row) = rows.next()? {
        let node: String = row.get(0)?;
        if found.last().is_none_or(|last| last.node != node) {
            found.push(Waiting {
                node,
                letters: Vec::new(),
                highest: 0,
                has_broadcast: false,
            });
        }
        if let Some(last) = found.last_mut() {
            last.letters.push(row.get(1)?);
            last.highest = row.get(2)?;
            last.has_broadcast |= row.get::<_, bool>(3)?;
        }
    }
    let mut loud = Vec::new();
    for one in found {
        if quiet(&con, &one.node)?.is_none() {
            loud.push(one);
        }
    }
    Ok(loud)
}

/// Takes the path of a ledger and a node; returns whom its unread mail is from, latest first, and
/// where its bell rings, both at one moment.
pub fn bell(ledger: &Path, node: &str) -> Result<(Vec<UnreadSender>, Option<Bell>), Fault> {
    let con = read_only(ledger)?;
    let tx = con.unchecked_transaction()?;
    Ok((senders(&tx, node)?, bell_of(&tx, node)?))
}

fn bell_of(con: &Connection, node: &str) -> rusqlite::Result<Option<Bell>> {
    con.query_row(
        "SELECT adapter, target, auto_enter, last_seen_at FROM tab_routes \
          WHERE node_id = ?1 AND revoked_at IS NULL",
        [node],
        |r| {
            Ok(Bell {
                adapter: r.get(0)?,
                target: r.get(1)?,
                enter: r.get(2)?,
                registered_at: r.get(3)?,
            })
        },
    )
    .optional()
}
