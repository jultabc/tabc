//! Reading tacs: the list, finding one by its name or its content, and what was sent to one.

use super::read::{Rows, Snapshot};
use super::tacs::{self, active_member};
use super::write::Writer;
use crate::error::CoreError;
use crate::refusal::Stopped;
use crate::states::{sql_list, INJECTED, UNOPENED};
use crate::tac_name;
use rusqlite::functions::FunctionFlags;
use rusqlite::{named_params, params, Connection};
use serde_json::{json, Value};

/// Most tacs `Snapshot::tac_named` gives whose name only holds the text.
const SIMILAR_MOST: usize = 20;

/// The SQL function that is `tac_name::key`; of NULL it is "".
const FOLD: &str = "tabc_fold";

/// The order of the hits of a search.
const NEWEST_FIRST: &str = "at DESC, tac_id, kind, id";

/// The tac with a name, and those whose name holds that text.
pub struct Named {
    pub exact: Option<Value>,
    pub similar: Vec<Value>,
}

/// What to look for in tacs: the text, one tac or all of them, and how many hits to give.
pub struct TacSearch<'a> {
    pub text: &'a str,
    pub tac: Option<&'a str>,
    pub limit: i64,
}

/// A tac by its id, its name and the key stored for that name.
struct Identity {
    id: String,
    name: Option<String>,
    key: Option<String>,
}

fn identities(con: &Connection) -> rusqlite::Result<Vec<Identity>> {
    con.prepare("SELECT tac_id, name, name_key FROM tacs")?
        .query_map([], |r| {
            Ok(Identity {
                id: r.get(0)?,
                name: r.get(1)?,
                key: r.get(2)?,
            })
        })?
        .collect()
}

/// Makes `FOLD` known to the SQL of this connection.
fn add_fold(con: &Connection) -> rusqlite::Result<()> {
    con.create_scalar_function(
        FOLD,
        1,
        FunctionFlags::SQLITE_UTF8 | FunctionFlags::SQLITE_DETERMINISTIC,
        |call| {
            let text: Option<String> = call.get(0)?;
            Ok(tac_name::key(&text.unwrap_or_default()))
        },
    )
}

/// How many tacs lack a name, its key or an id that is a UUID.
pub(super) fn not_converted(con: &Connection) -> rusqlite::Result<usize> {
    let whole = |tac: &Identity| tac.name.is_some() && tac.key.is_some() && tacs::is_uuid(&tac.id);
    Ok(identities(con)?.iter().filter(|t| !whole(t)).count())
}

impl Snapshot<'_> {
    /// Every tac with the number of its members, ordered by id, as JSON objects.
    pub fn tacs(&self) -> Result<Vec<Value>, CoreError> {
        self.select(
            &format!(
                "SELECT tac_id, name, label, created_at, created_by, \
                        (SELECT count(*) FROM tac_members m \
                          WHERE m.tac_id = g.tac_id AND {}) AS member_count \
                   FROM tacs g ORDER BY tac_id",
                active_member()
            ),
            [],
        )?
        .objects()
    }

    /// How many tacs lack a name, its key or an id that is a UUID.
    pub fn tacs_not_converted(&self) -> Result<usize, CoreError> {
        Ok(not_converted(self.connection())?)
    }

    /// The tacs whose stored key is not the one of their name, as JSON objects. Their own name
    /// does not find them.
    pub fn tac_key_mismatches(&self) -> Result<Vec<Value>, CoreError> {
        let wrong = |tac: Identity| {
            let name = tac.name?;
            (tac.key.as_ref() != Some(&tac_name::key(&name)))
                .then(|| json!({"tac_id": tac.id, "name": name, "stored_key": tac.key}))
        };
        Ok(identities(self.connection())?
            .into_iter()
            .filter_map(wrong)
            .collect())
    }

    /// Takes text; returns the tac whose name it is, and up to `SIMILAR_MOST` others whose name
    /// holds it, ordered by name. Closed tacs are among them.
    pub fn tac_named(&self, text: &str) -> Result<Named, CoreError> {
        let key = tac_name::key(text);
        let columns = "SELECT tac_id, name, label, closed_at FROM tacs";
        let exact = self
            .select(&format!("{columns} WHERE name_key = ?1"), [&key])?
            .objects()?;
        let similar = self.select(
            &format!(
                "{columns} WHERE instr(name_key, ?1) > 0 AND name_key != ?1 \
                 ORDER BY name LIMIT ?2"
            ),
            params![key, SIMILAR_MOST as i64],
        )?;
        Ok(Named {
            exact: exact.into_iter().next(),
            similar: similar.objects()?,
        })
    }

    /// Finds text in the tacs `node` is a member of: in their id, name, label and closing
    /// summary, and in the letters sent to them. Case and composition do not matter. Returns
    /// the hits as JSON objects, newest first.
    pub fn search_tacs(&self, node: &str, wanted: &TacSearch) -> Result<Vec<Value>, CoreError> {
        let con = self.connection();
        let member = active_member();
        add_fold(con)?;
        self.select(
            &format!(
                "WITH visible AS ( \
                   SELECT * FROM tacs t \
                    WHERE (:tac IS NULL OR t.tac_id = :tac) \
                      AND EXISTS (SELECT 1 FROM tac_members m \
                           WHERE m.tac_id = t.tac_id AND member_node_id = :node \
                             AND {member})), \
                 hits AS ( \
                   SELECT 'tac' AS kind, tac_id, NULL AS id, \
                          coalesce(label, name, tac_id) AS subject, \
                          coalesce(closed_at, created_at) AS at \
                     FROM visible \
                    WHERE instr({FOLD}(tac_id), :text) > 0 \
                       OR instr(coalesce(name_key, ''), :text) > 0 \
                       OR instr({FOLD}(label), :text) > 0 \
                       OR instr({FOLD}(close_summary), :text) > 0 \
                   UNION ALL \
                   SELECT 'message', m.tac_id, m.id, m.subject, m.accepted_at \
                     FROM messages m JOIN visible t ON t.tac_id = m.tac_id \
                    WHERE instr({FOLD}(m.subject), :text) > 0 \
                       OR instr({FOLD}(m.body), :text) > 0), \
                 newest AS (SELECT * FROM hits ORDER BY {NEWEST_FIRST} LIMIT :limit) \
                 SELECT kind, tac_id, id, subject, \
                        CASE kind \
                          WHEN 'tac' THEN (SELECT close_summary FROM tacs t \
                                            WHERE t.tac_id = newest.tac_id) \
                          ELSE (SELECT body FROM messages m WHERE m.id = newest.id) \
                        END AS body, at \
                   FROM newest ORDER BY {NEWEST_FIRST}"
            ),
            named_params! {
                ":tac": wanted.tac,
                ":node": node,
                ":text": tac_name::key(wanted.text),
                ":limit": wanted.limit,
            },
        )?
        .objects()
    }

    /// Takes a node, a tac id and how many letters to give; returns the tac as a JSON object:
    /// its members, its latest letters, its links and how it was closed. A tac that is not there
    /// has `exists` false. Stops for text that is no tac id and for a node that is no member.
    pub fn tac_view(&self, node: &str, tac: &str, limit: i64) -> Result<Value, Stopped> {
        view(self.connection(), node, tac, limit)
    }
}

impl Writer {
    /// `Snapshot::tac_view`, and in the same transaction the letters it returns become opened
    /// for `node` when they were not. `marked_read` is how many did.
    pub fn tac_catch_up(&mut self, node: &str, tac: &str, limit: i64) -> Result<Value, Stopped> {
        let tx = self.begin()?;
        let mut seen = view(&tx, node, tac, limit)?;
        let mut marked = 0;
        {
            let mut mark = tx.prepare(&format!(
                "UPDATE deliveries SET state = '{INJECTED}' \
                  WHERE recipient_id = ?1 AND message_id = ?2 AND state IN ({})",
                sql_list(UNOPENED)
            ))?;
            for letter in seen["messages"].as_array().into_iter().flatten() {
                marked += mark.execute(params![node, letter["id"].as_str()])?;
            }
        }
        tx.commit()?;
        seen["marked_read"] = json!(marked);
        Ok(seen)
    }
}

fn view(con: &Connection, node: &str, tac: &str, limit: i64) -> Result<Value, Stopped> {
    let Some(state) = tacs::state(con, tac)? else {
        return Ok(json!({
            "tac": tac, "name": null, "exists": false, "marked_read": 0, "members": [],
            "messages": [], "links": {"parents": [], "children": []},
            "closed_at": null, "close_summary": null,
        }));
    };
    if !tacs::is_member(con, tac, node)? {
        let text = "a node may read only a tac it belongs to";
        return Err(Stopped::Sentence(text.to_string()));
    }
    let letters = Rows::of(
        con,
        "SELECT id, sender_id, subject, body, accepted_at, priority FROM messages \
          WHERE tac_id = ?1 ORDER BY accepted_at DESC, rowid DESC LIMIT ?2",
        params![tac, limit],
    )?;
    Ok(json!({
        "tac": tac,
        "name": state.name,
        "exists": true,
        "marked_read": 0,
        "members": tacs::members(con, tac)?,
        "messages": letters.objects()?,
        "links": {
            "parents": linked(con, "parent_tac", "child_tac", tac)?,
            "children": linked(con, "child_tac", "parent_tac", tac)?,
        },
        "closed_at": state.closed_at,
        "close_summary": state.close_summary,
    }))
}

/// The tacs in column `wanted` of the links whose column `given` is `tac`, oldest link first.
fn linked(con: &Connection, wanted: &str, given: &str, tac: &str) -> rusqlite::Result<Vec<String>> {
    con.prepare(&format!(
        "SELECT {wanted} FROM tac_links WHERE {given} = ?1 ORDER BY linked_at"
    ))?
    .query_map([tac], |r| r.get(0))?
    .collect()
}
