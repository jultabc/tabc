//! What a tac id is, who the members of a tac are, and whether a node may send to it.

use super::nodes::REMOVED;
use crate::letter::tac_id_invalid;
use crate::refusal::{never, Refusal, Stopped};
use crate::text::is_blank;
use rusqlite::{Connection, OptionalExtension};
use serde_json::json;

/// The code of the refusal of a node that is no member.
pub const NOT_MEMBER: &str = "TAC_NOT_MEMBER";

/// Lengths of the groups of a UUID.
const UUID_GROUPS: [usize; 5] = [8, 4, 4, 4, 12];

/// The SQL condition that holds for a row of `tac_members` whose node is registered and not
/// removed. Only such a node is a member.
pub(super) fn active_member() -> String {
    format!("(member_node_id IN (SELECT node_id FROM nodes) AND member_node_id NOT IN {REMOVED})")
}

/// Whether `text` is a UUID in lowercase with hyphens.
pub(super) fn is_uuid(text: &str) -> bool {
    let groups: Vec<&str> = text.split('-').collect();
    groups.iter().map(|g| g.len()).eq(UUID_GROUPS)
        && groups
            .concat()
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Refuses a tac that is not written as an id, that does not exist, that `sender` is no member
/// of, or that is closed.
pub(super) fn check(con: &Connection, sender: &str, tac: &str) -> Result<(), Stopped> {
    let Some(state) = state(con, tac)? else {
        return Err(missing(tac, format!("no such tac: {tac}")).into());
    };
    if !is_member(con, tac, sender)? {
        return Err(not_member(tac, "send to").into());
    }
    match state.closed_at.filter(|at| !at.is_empty()) {
        Some(at) => Err(Stopped::Sentence(format!(
            "tac '{tac}' was closed ({at}) and accepts no sends. Open a new tac and link it."
        ))),
        None => Ok(()),
    }
}

/// The name of a tac, and when and how it was closed.
pub(super) struct State {
    pub name: Option<String>,
    pub closed_at: Option<String>,
    pub close_summary: Option<String>,
}

/// Takes the text a tac is named by; returns its state, or `None` for an id no tac has. Refuses
/// text that is no id.
pub(super) fn state(con: &Connection, tac: &str) -> Result<Option<State>, Stopped> {
    if is_blank(tac) {
        return Err(tac_id_invalid().into());
    }
    let found = con
        .query_row(
            "SELECT name, closed_at, close_summary FROM tacs WHERE tac_id = ?1",
            [tac],
            |r| {
                Ok(State {
                    name: r.get(0)?,
                    closed_at: r.get(1)?,
                    close_summary: r.get(2)?,
                })
            },
        )
        .optional()?;
    if found.is_none() && !is_uuid(tac) {
        return Err(tac_id_invalid().into());
    }
    Ok(found)
}

/// Whether `node` is a member of the tac with the id `tac`.
pub(super) fn is_member(con: &Connection, tac: &str, node: &str) -> rusqlite::Result<bool> {
    con.query_row(
        &format!(
            "SELECT EXISTS (SELECT 1 FROM tac_members \
              WHERE tac_id = ?1 AND member_node_id = ?2 AND {})",
            active_member()
        ),
        [tac, node],
        |r| r.get(0),
    )
}

/// The members of a tac, only registered nodes that are not removed, ordered by name.
pub(super) fn members(con: &Connection, tac: &str) -> rusqlite::Result<Vec<String>> {
    con.prepare(&format!(
        "SELECT member_node_id FROM tac_members WHERE tac_id = ?1 \
          AND {} ORDER BY member_node_id",
        active_member()
    ))?
    .query_map([tac], |r| r.get(0))?
    .collect()
}

/// The refusal of an id no tac has, with its sentence.
pub(super) fn missing(tac: &str, sentence: String) -> Box<Refusal> {
    never(
        sentence,
        "TAC_NOT_FOUND",
        "no tac carries this identifier, name or previous identifier",
        json!({"field": "tac", "given": tac}),
    )
}

/// The refusal of a node that is no member of a tac and wanted to `act` it.
pub(super) fn not_member(tac: &str, act: &str) -> Box<Refusal> {
    Box::new(Refusal {
        error: format!("not a member of tac {tac}"),
        code: NOT_MEMBER,
        message: format!("only a member may {act} a tac; ask a member to add this node"),
        details: json!({"field": "tac", "tac": tac}),
        retry: "after_condition",
        internal: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_canonical_spelling_is_a_uuid() {
        assert!(is_uuid("0a1b2c3d-0000-4000-8000-0123456789ab"));
        for text in [
            "",
            "topic",
            "0A1B2C3D-0000-4000-8000-0123456789AB",
            "0a1b2c3d000040008000 0123456789ab",
            "0a1b2c3d-0000-4000-8000-0123456789a",
            "{0a1b2c3d-0000-4000-8000-0123456789ab}",
            "0a1b2c3g-0000-4000-8000-0123456789ab",
        ] {
            assert!(!is_uuid(text), "{text}");
        }
    }
}
