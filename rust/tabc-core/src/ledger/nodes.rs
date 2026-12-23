//! The roster of nodes: each one's row, its unread count and when its mailbox was last opened.

use super::ledger_error;
use super::read::{Snapshot, Value as Stored};
use crate::error::CoreError;
use crate::states::{self, UNREAD};
use rusqlite::types::FromSql;
use rusqlite::OptionalExtension;
use serde_json::{json, Map, Number, Value};
use std::collections::HashMap;

/// The ids of the removed nodes, for `IN` and `NOT IN`.
pub(super) const REMOVED: &str = "(SELECT node_id FROM removed_nodes)";

/// Takes a stored value; returns it as JSON. A value JSON cannot hold is an error.
fn json_of(column: &str, stored: Stored) -> Result<Value, CoreError> {
    let unfit = |what: &str| CoreError::LedgerUnreadable(format!("column {column} holds {what}"));
    Ok(match stored {
        Stored::Null => Value::Null,
        Stored::Integer(n) => json!(n),
        Stored::Text(t) => json!(t),
        Stored::Real(x) => Number::from_f64(x)
            .map(Value::Number)
            .ok_or_else(|| unfit("a number"))?,
        Stored::Blob(_) => return Err(unfit("bytes")),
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
        for row in nodes.rows {
            let mut object = Map::new();
            for (column, stored) in nodes.columns.iter().zip(row) {
                object.insert(column.clone(), json_of(column, stored)?);
            }
            let id = object["node_id"].as_str().unwrap_or_default().to_string();
            object.insert("pending".into(), json!(pending.get(&id).unwrap_or(&0)));
            object.insert("mailbox_opened_at".into(), json!(opened.get(&id)));
            out.push(Value::Object(object));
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
