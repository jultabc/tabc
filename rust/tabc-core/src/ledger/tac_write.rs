//! Changing tacs: making, naming, closing and linking them, and their members. The node that signed
//! a change is in the columns that say who made it.

use super::nodes::{standing, Standing};
use super::{tac_read, tacs, Writer};
use crate::clock;
use crate::refusal::{never, Refusal, Stopped};
use crate::tac_name;
use rusqlite::{params, Connection, OptionalExtension, TransactionBehavior};
use serde_json::json;

/// What a node that is no member may not do, in the message of its refusal.
const CHANGE: &str = "change";

/// A tac to make: a new UUID, its name as it was asked for, and its description.
pub struct NewTac<'a> {
    pub id: &'a str,
    pub name: &'a str,
    pub label: Option<&'a str>,
}

fn sentence<T>(text: impl Into<String>) -> Result<T, Stopped> {
    Err(Stopped::Sentence(text.into()))
}

impl Writer {
    /// Runs one change of the node `signer` in a transaction that holds the write lock from its
    /// start. A change that is refused leaves every row as it was.
    fn change(
        &mut self,
        signer: &str,
        change: impl FnOnce(&Connection) -> Result<String, Stopped>,
    ) -> Result<String, Stopped> {
        let tx = self
            .connection()
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        match standing(&tx, signer)? {
            Standing::Unregistered => return sentence(format!("unregistered node: {signer}")),
            Standing::Removed => {
                return sentence(format!(
                    "a removed node cannot change a tac: {signer} (restore it first)"
                ))
            }
            Standing::Active => {}
        }
        let done = change(&tx)?;
        tx.commit()?;
        Ok(done)
    }

    /// Makes a tac with `signer` as its first member; returns the sentence that says so.
    pub fn create_tac(&mut self, signer: &str, new: &NewTac) -> Result<String, Stopped> {
        self.change(signer, |con| {
            if new.name.is_empty() {
                return sentence("tac_id is required");
            }
            let name = checked(new.name)?;
            converted(con)?;
            let key = free_key(con, name, None)?;
            let now = clock::now_iso();
            let label = new.label.filter(|label| !label.is_empty());
            con.execute(
                "INSERT INTO tacs (tac_id, label, name, name_key, created_at, created_by) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![new.id, label, name, key, now, signer],
            )?;
            add(con, new.id, signer, signer)?;
            let label = label.map_or(String::new(), |label| format!(" ({label})"));
            Ok(format!("created tac {}: {name}{label}", new.id))
        })
    }

    /// Makes `node` a member; one that already is stays as it was.
    pub fn add_tac_member(
        &mut self,
        signer: &str,
        tac: &str,
        node: &str,
    ) -> Result<String, Stopped> {
        self.change(signer, |con| {
            if tac.is_empty() || node.is_empty() {
                return sentence("tac_id and node are required");
            }
            if !exists(con, tac)? {
                let text = format!("no such tac: {tac} (create it first)");
                return Err(tacs::missing(tac, text).into());
            }
            member(con, tac, signer)?;
            match standing(con, node)? {
                Standing::Unregistered => return sentence(format!("unregistered node: {node}")),
                Standing::Removed => {
                    return sentence(format!(
                        "a removed node cannot be added: {node} (restore it first)"
                    ))
                }
                Standing::Active => add(con, tac, node, signer)?,
            }
            Ok(format!("{tac} ← {node}"))
        })
    }

    /// Ends the membership of `node`, which must have one. A tac that is not there has no members,
    /// whatever rows are left of it.
    pub fn remove_tac_member(
        &mut self,
        signer: &str,
        tac: &str,
        node: &str,
    ) -> Result<String, Stopped> {
        self.change(signer, |con| {
            if tac.is_empty() || node.is_empty() {
                return sentence("tac_id and node are required");
            }
            let none = format!("{node} is not a member of {tac}");
            if tacs::state(con, tac)?.is_none() {
                return sentence(none);
            }
            member(con, tac, signer)?;
            let gone = con.execute(
                "DELETE FROM tac_members WHERE tac_id = ?1 AND member_node_id = ?2",
                [tac, node],
            )?;
            match gone {
                0 => sentence(none),
                _ => Ok(format!("{tac} ⊟ {node}")),
            }
        })
    }

    /// Gives a tac another name and notes the one it had. `name` is `None` where it was null.
    pub fn rename_tac(
        &mut self,
        signer: &str,
        tac: &str,
        name: Option<&str>,
    ) -> Result<String, Stopped> {
        self.change(signer, |con| {
            converted(con)?;
            let state = tacs::state(con, tac)?;
            let name = match name {
                Some(name) => checked(name)?,
                None => return Err(name_invalid(None, tac_name::NO_NAME).into()),
            };
            let Some(state) = state else {
                return Err(tacs::missing(tac, format!("no such tac: {tac}")).into());
            };
            member(con, tac, signer)?;
            let key = free_key(con, name, Some(tac))?;
            con.execute(
                "UPDATE tacs SET name = ?2, name_key = ?3 WHERE tac_id = ?1",
                [tac, name, &key],
            )?;
            if state.name.as_deref() != Some(name) {
                con.execute(
                    "INSERT INTO tac_name_changes \
                        (tac_id, old_name, new_name, changed_by, changed_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5)",
                    params![tac, state.name, name, signer, clock::now_iso()],
                )?;
            }
            Ok(format!("renamed tac {tac}: {name}"))
        })
    }

    /// Closes a tac for good, with what came of it.
    pub fn close_tac(
        &mut self,
        signer: &str,
        tac: &str,
        summary: Option<&str>,
    ) -> Result<String, Stopped> {
        self.change(signer, |con| {
            if tac.is_empty() {
                return sentence("tac_id is required");
            }
            if tacs::state(con, tac)?.is_none() {
                return sentence(format!("no such tac: {tac}"));
            }
            member(con, tac, signer)?;
            let closed = con.execute(
                "UPDATE tacs SET closed_at = ?2, close_summary = ?3, closed_by = ?4 \
                  WHERE tac_id = ?1 AND closed_at IS NULL",
                params![tac, clock::now_iso(), summary, signer],
            )?;
            if closed == 0 {
                return sentence(format!("tac already closed: {tac} — it cannot reopen"));
            }
            let said = summary.filter(|summary| !summary.is_empty());
            let said = said.map_or(String::new(), |summary| format!(" — {summary}"));
            Ok(format!("closed tac: {tac}{said}"))
        })
    }

    /// Notes that the tac `child` continues from the tac `parent`; a link that is there stays.
    pub fn link_tacs(
        &mut self,
        signer: &str,
        child: &str,
        parent: &str,
    ) -> Result<String, Stopped> {
        self.change(signer, |con| {
            if child.is_empty() || parent.is_empty() {
                return sentence("both child and parent tac are required");
            }
            if child == parent {
                return sentence("a tac cannot link to itself");
            }
            for (tac, part) in [(child, "child"), (parent, "parent")] {
                if !exists(con, tac)? {
                    return sentence(format!("no such tac ({part}): {tac}"));
                }
            }
            member(con, child, signer)?;
            member(con, parent, signer)?;
            con.execute(
                "INSERT INTO tac_links (child_tac, parent_tac, linked_at, linked_by) \
                 VALUES (?1, ?2, ?3, ?4) ON CONFLICT (child_tac, parent_tac) DO NOTHING",
                params![child, parent, clock::now_iso(), signer],
            )?;
            Ok(format!("linked: {child} continues from {parent}"))
        })
    }
}

fn exists(con: &Connection, tac: &str) -> rusqlite::Result<bool> {
    con.query_row(
        "SELECT EXISTS (SELECT 1 FROM tacs WHERE tac_id = ?1)",
        [tac],
        |r| r.get(0),
    )
}

/// Refuses a node that is no member of a tac.
fn member(con: &Connection, tac: &str, node: &str) -> Result<(), Stopped> {
    match tacs::is_member(con, tac, node)? {
        true => Ok(()),
        false => Err(tacs::not_member(tac, CHANGE).into()),
    }
}

fn add(con: &Connection, tac: &str, node: &str, by: &str) -> rusqlite::Result<()> {
    con.execute(
        "INSERT INTO tac_members (tac_id, member_node_id, added_at, added_by) \
         VALUES (?1, ?2, ?3, ?4) ON CONFLICT (tac_id, member_node_id) DO NOTHING",
        params![tac, node, clock::now_iso(), by],
    )?;
    Ok(())
}

/// Takes the name asked for; returns it as it is stored.
fn checked(asked: &str) -> Result<&str, Stopped> {
    tac_name::check(asked).map_err(|why| name_invalid(Some(asked), why).into())
}

/// Refuses a ledger with a tac that lacks a name, its key or an id that is a UUID.
fn converted(con: &Connection) -> Result<(), Stopped> {
    if tac_read::not_converted(con)? == 0 {
        return Ok(());
    }
    Err(Box::new(Refusal {
        error: "this ledger still holds tacs without a UUID; run the tac migration first"
            .to_string(),
        code: "TAC_NOT_CONVERTED",
        message: "this ledger still holds tacs without a UUID; run tabus.tac_migration, then retry"
            .to_string(),
        details: json!({"field": "tac"}),
        retry: "after_condition",
        internal: None,
    })
    .into())
}

/// Takes a name; returns the key it is compared by. Refuses the name of a node, and one that a
/// tac other than `own` has.
fn free_key(con: &Connection, name: &str, own: Option<&str>) -> Result<String, Stopped> {
    if standing(con, name)? != Standing::Unregistered {
        let why = format!("name collision: '{name}' is a node name, and a tac cannot share one");
        return Err(name_invalid(Some(name), &why).into());
    }
    let key = tac_name::key(name);
    let holder: Option<String> = con
        .query_row("SELECT tac_id FROM tacs WHERE name_key = ?1", [&key], |r| {
            r.get(0)
        })
        .optional()?;
    match holder {
        Some(holder) if own != Some(holder.as_str()) => Err(never(
            format!("tac name already taken: {name}"),
            "TAC_NAME_TAKEN",
            "another tac holds this name",
            json!({"field": "name", "name": name, "held_as": "name", "tac_id": holder}),
        )
        .into()),
        _ => Ok(key),
    }
}

fn name_invalid(name: Option<&str>, why: &str) -> Box<Refusal> {
    never(
        why.to_string(),
        "TAC_NAME_INVALID",
        why,
        json!({"field": "name", "name": name}),
    )
}
