//! What the person who runs a server may do with its nodes and with a tac nobody is left in.
//! `by` is who did it, as it is stored.

use super::nodes::{standing, Standing};
use super::receive::is_removed;
use super::tac_write::{add, addable, exists, sentence};
use super::{tacs, Writer};
use crate::consts::PUBLIC_KEY_LEN;
use crate::refusal::Stopped;
use crate::{base58, clock};
use rusqlite::{params, Connection};

/// How many characters of a key a sentence shows.
const KEY_SHOWN: usize = 12;

/// What a purge did: its sentence, and how many memberships went with the node.
#[derive(Debug)]
pub struct Purged {
    pub sentence: String,
    pub memberships_dropped: usize,
}

/// How many rows name a node: letters it sent, deliveries to it, and routes.
struct History {
    sent: i64,
    received: i64,
    routes: i64,
}

impl Writer {
    /// Shuts a node out; every row about it stays.
    pub fn disable_node(&mut self, node: &str, by: &str) -> Result<String, Stopped> {
        let tx = self.begin()?;
        registered(&tx, node)?;
        let History { sent, received, .. } = history(&tx, node)?;
        tx.execute(
            "INSERT INTO removed_nodes (node_id, removed_at) VALUES (?1, ?2) \
             ON CONFLICT (node_id) DO UPDATE SET removed_at = excluded.removed_at",
            [node, &clock::now_iso()],
        )?;
        note_removal(&tx, node, by, "soft")?;
        tx.commit()?;
        Ok(format!(
            "removed {node}: blocked from who, send, register, beat, pull, and notifications. \
             History kept (sent {sent} / received {received}). by={by}. \
             Undo with tabd admin enable --node {node}."
        ))
    }

    /// Lets a node that was shut out in again; one that was not stays as it was.
    pub fn enable_node(&mut self, node: &str, by: &str) -> Result<String, Stopped> {
        let tx = self.begin()?;
        named(node)?;
        if !is_removed(&tx, node)? {
            return match standing(&tx, node)? {
                Standing::Unregistered => sentence(format!(
                    "unregistered node: {node} — purged, or never registered"
                )),
                _ => Ok(format!("already active: {node} — it was not removed")),
            };
        }
        tx.execute("DELETE FROM removed_nodes WHERE node_id = ?1", [node])?;
        note_removal(&tx, node, by, "restore")?;
        tx.commit()?;
        Ok(format!(
            "restored {node}: active again across who, send, register, beat, pull, and \
             notifications. by={by}"
        ))
    }

    /// Deletes a node that never had a letter or a route, with its memberships.
    pub fn purge_node(&mut self, node: &str, by: &str) -> Result<Purged, Stopped> {
        let tx = self.begin()?;
        registered(&tx, node)?;
        let History {
            sent,
            received,
            routes,
        } = history(&tx, node)?;
        if sent + received + routes > 0 {
            return sentence(format!(
                "purge refused: {node} has history (sent {sent} / received {received} / routes \
                 {routes}). Purge is only for a node with none. To hide it instead, use tabd admin \
                 disable."
            ));
        }
        for sql in [
            "DELETE FROM removed_nodes WHERE node_id = ?1",
            "DELETE FROM mailbox_opens WHERE node = ?1",
            "DELETE FROM nodes WHERE node_id = ?1",
        ] {
            tx.execute(sql, [node])?;
        }
        let memberships_dropped = drop_memberships(&tx, node)?;
        note_removal(&tx, node, by, "purge")?;
        tx.commit()?;
        Ok(Purged {
            sentence: format!(
                "purged {node}: node and mailbox records. No history existed. by={by}"
            ),
            memberships_dropped,
        })
    }

    /// Replaces the public key of a node, and notes the one it had.
    pub fn rotate_key(&mut self, node: &str, key: &str, by: &str) -> Result<String, Stopped> {
        if key.is_empty() {
            return sentence("new_pubkey is required");
        }
        match base58::decode(key) {
            Ok(bytes) if bytes.len() == PUBLIC_KEY_LEN => {}
            Ok(_) => {
                return sentence(format!(
                    "new_pubkey is not a valid node key (must be base58 of {PUBLIC_KEY_LEN} bytes)"
                ))
            }
            Err(_) => return sentence("new_pubkey is not valid base58"),
        }
        let tx = self.begin()?;
        if standing(&tx, node)? == Standing::Unregistered {
            return sentence(format!("unregistered node: {node} (nothing to rotate)"));
        }
        let old: Option<String> = tx.query_row(
            "SELECT node_pubkey FROM nodes WHERE node_id = ?1",
            [node],
            |r| r.get(0),
        )?;
        if old.as_deref() == Some(key) {
            return sentence("new_pubkey is the same as the current key — nothing to rotate");
        }
        tx.execute(
            "UPDATE nodes SET node_pubkey = ?2 WHERE node_id = ?1",
            [node, key],
        )?;
        tx.execute(
            "INSERT INTO key_rotations (node_id, old_pubkey, new_pubkey, rotated_by, at) \
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![node, old, key, by, clock::now_iso()],
        )?;
        tx.commit()?;
        let shown = |key: &str| key.chars().take(KEY_SHOWN).collect::<String>();
        let old = old.filter(|old| !old.is_empty());
        Ok(format!(
            "rotated {node}: pubkey {}… → {}… by {by}",
            shown(old.as_deref().unwrap_or("(none)")),
            shown(key)
        ))
    }

    /// Makes `node` a member of a tac that has none.
    pub fn add_first_member(&mut self, tac: &str, node: &str, by: &str) -> Result<String, Stopped> {
        let tx = self.begin()?;
        if tac.is_empty() || node.is_empty() {
            return sentence("tac_id and node are required");
        }
        if !exists(&tx, tac)? {
            return Err(tacs::missing(tac, format!("no such tac: {tac}")).into());
        }
        let members = tacs::members(&tx, tac)?.len();
        if members > 0 {
            return sentence(format!(
                "{tac} has {members} active member(s); ask one of them to add {node}"
            ));
        }
        addable(&tx, node)?;
        add(&tx, tac, node, by)?;
        tx.commit()?;
        Ok(format!("{tac} ← {node}"))
    }
}

fn named(node: &str) -> Result<(), Stopped> {
    match node.is_empty() {
        true => sentence("node is required"),
        false => Ok(()),
    }
}

/// Refuses a name without a row in the nodes table.
fn registered(con: &Connection, node: &str) -> Result<(), Stopped> {
    named(node)?;
    match standing(con, node)? {
        Standing::Unregistered => sentence(format!("unregistered node: {node}")),
        _ => Ok(()),
    }
}

fn history(con: &Connection, node: &str) -> rusqlite::Result<History> {
    con.query_row(
        "SELECT (SELECT count(*) FROM messages WHERE sender_id = ?1), \
                (SELECT count(*) FROM deliveries WHERE recipient_id = ?1), \
                (SELECT count(*) FROM tab_routes WHERE node_id = ?1)",
        [node],
        |r| {
            Ok(History {
                sent: r.get(0)?,
                received: r.get(1)?,
                routes: r.get(2)?,
            })
        },
    )
}

fn note_removal(con: &Connection, node: &str, by: &str, mode: &str) -> rusqlite::Result<usize> {
    con.execute(
        "INSERT INTO removals (node_id, removed_by, at, mode) VALUES (?1, ?2, ?3, ?4)",
        [node, by, &clock::now_iso(), mode],
    )
}

/// Ends every membership under this name; returns how many there were.
pub(super) fn drop_memberships(con: &Connection, node: &str) -> rusqlite::Result<usize> {
    con.execute("DELETE FROM tac_members WHERE member_node_id = ?1", [node])
}
