//! A ledger as JSON text.

use serde_json::{json, Map, Value as Json};
use std::path::Path;
use tabc_core::error::CoreError;
use tabc_core::ledger::shape::{Table, TableKind};
use tabc_core::ledger::{sqlite_version, Ledger, Rows, Value};

/// Takes a ledger file; returns the SQLite version, its journal mode, shape and rows. A shadow
/// table has no rows.
pub fn ledger(path: &Path) -> Result<String, CoreError> {
    let ledger = Ledger::open_file(path)?;
    let snapshot = ledger.snapshot()?;
    let shape = snapshot.checked_shape()?;
    let mut tables = Map::new();
    for (name, table) in &shape.tables {
        let mut entry = structure(table);
        if table.kind != TableKind::Shadow {
            entry.insert("rows".into(), rows(&snapshot.rows(&shape, name)?));
        }
        tables.insert(name.clone(), Json::Object(entry));
    }
    let journal_mode = snapshot.journal_mode()?;
    let dump = json!({
        "sqlite": sqlite_version(),
        "journal_mode": journal_mode,
        "tables": tables,
    });
    Ok(dump.to_string())
}

fn structure(table: &Table) -> Map<String, Json> {
    let columns: Map<String, Json> = table
        .columns
        .iter()
        .map(|(name, c)| {
            let fields = json!([
                c.declared_type,
                c.not_null,
                c.default,
                c.primary_key,
                c.hidden
            ]);
            (name.clone(), fields)
        })
        .collect();
    let indexes: Map<String, Json> = table
        .indexes
        .iter()
        .map(|(name, i)| {
            let over: Vec<Json> = i
                .columns
                .iter()
                .map(|c| json!([c.name, c.descending, c.collation]))
                .collect();
            (name.clone(), json!([i.unique, i.origin, i.partial, over]))
        })
        .collect();
    let foreign_keys: Vec<Json> = table
        .foreign_keys
        .iter()
        .map(|k| json!([k.table, k.columns, k.on_update, k.on_delete]))
        .collect();
    let kind = match table.kind {
        TableKind::Ordinary => "table",
        TableKind::Virtual => "virtual",
        TableKind::Shadow => "shadow",
        TableKind::Unknown => "unknown",
    };
    let mut out = Map::new();
    out.insert("kind".into(), json!(kind));
    out.insert("columns".into(), Json::Object(columns));
    out.insert("indexes".into(), Json::Object(indexes));
    out.insert("foreign_keys".into(), Json::Array(foreign_keys));
    out
}

/// Each row as {column name: value}.
fn rows(found: &Rows) -> Json {
    found
        .rows
        .iter()
        .map(|row| {
            let fields = found.columns.iter().cloned().zip(row.iter().map(value));
            Json::Object(fields.collect())
        })
        .collect()
}

fn value(v: &Value) -> Json {
    match v {
        Value::Null => Json::Null,
        Value::Integer(n) => json!(n),
        Value::Real(n) => json!(n),
        Value::Text(t) => json!(t),
        Value::Blob(b) => json!({ "blob": b }),
    }
}
