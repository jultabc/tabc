//! The roster of nodes: each one's row, its unread count and when its mailbox was last opened.

use super::ledger_error;
use super::read::Snapshot;
use crate::error::CoreError;
use crate::states::{self, UNREAD};
use rusqlite::types::FromSql;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Value};
use std::collections::HashMap;

/// The ids of the removed nodes, for `IN` and `NOT IN`.
pub(super) const REMOVED: &str = "(SELECT node_id FROM removed_nodes)";

/// What the ledger has under the name of a node.
#[derive(Debug, PartialEq)]
pub(super) enum Standing {
    Unregistered,
    Removed,
    Active,
}

pub(super) fn standing(con: &Connection, node: &str) -> rusqlite::Result<Standing> {
    let removed = con
        .query_row(
            &format!("SELECT node_id IN {REMOVED} FROM nodes WHERE node_id = ?1"),
            [node],
            |r| r.get(0),
        )
        .optional()?;
    Ok(match removed {
        None => Standing::Unregistered,
        Some(true) => Standing::Removed,
        Some(false) => Standing::Active,
    })
}

impl Snapshot<'_> {
    /// Returns the nodes that are not removed, ordered by id, as JSON objects with every column
    /// of their row plus `pending` (unread deliveries to them) and `mailbox_opened_at`.
    pub fn roster(&self) -> Result<Vec<Value>, CoreError> {
        let nodes = self
            .select(
                &format!("SELECT * FROM nodes WHERE node_id NOT IN {REMOVED} ORDER BY node_id"),
                [],
            )
            .map_err(ledger_error)?;
        let pending = self.unread_counts()?;
        let opened = self.by_node::<String>("SELECT node, opened_at FROM mailbox_opens")?;
        let mut out = Vec::new();
        for mut node in nodes.objects()? {
            let id = node["node_id"].as_str().unwrap_or_default().to_string();
            node["pending"] = json!(pending.get(&id).unwrap_or(&0));
            node["mailbox_opened_at"] = json!(opened.get(&id));
            out.push(node);
        }
        Ok(out)
    }

    /// How many unread deliveries each node has; a node with none is left out.
    pub fn unread_counts(&self) -> Result<HashMap<String, i64>, CoreError> {
        self.by_node(&format!(
            "SELECT recipient_id, COUNT(*) FROM deliveries WHERE state IN ({}) \
             GROUP BY recipient_id",
            states::sql_list(UNREAD)
        ))
    }

    /// Takes a SELECT of a node id and a value; returns the values by node.
    fn by_node<T: FromSql>(&self, sql: &str) -> Result<HashMap<String, T>, CoreError> {
        let read = || -> rusqlite::Result<HashMap<String, T>> {
            let mut statement = self.connection().prepare(sql)?;
            let rows = statement.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
            rows.collect()
        };
        read().map_err(ledger_error)
    }

    /// Takes node ids; returns those that have a row in the nodes table, in the order given.
    pub fn registered(&self, names: &[String]) -> Result<Vec<String>, CoreError> {
        let read = || -> rusqlite::Result<Vec<String>> {
            let mut statement = self
                .connection()
                .prepare("SELECT 1 FROM nodes WHERE node_id = ?1")?;
            let mut found = Vec::new();
            for name in names {
                if statement
                    .query_row([name], |_| Ok(()))
                    .optional()?
                    .is_some()
                {
                    found.push(name.clone());
                }
            }
            Ok(found)
        };
        read().map_err(ledger_error)
    }
}
