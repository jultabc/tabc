//! Registering a node: its row and its key.

use super::admin::drop_memberships;
use super::node_route::{
    active_route, claim, without_route, write_route, ActiveRoute, Claim, Ended, Route,
};
use super::receive::is_removed;
use super::Writer;
use crate::clock;
use crate::consts::{PROTOCOL_VERSION, ROUTE_MADE};
use crate::error::CoreError;
use crate::key::is_safe_node_id;
use crate::text::python_repr;
use rusqlite::{params, Connection, OptionalExtension};

/// What a node asks for. `key` is the public key its request was verified with; `offered_key` is
/// the one the request names.
#[derive(Debug, Default)]
pub struct Registration<'a> {
    pub node: &'a str,
    pub key: &'a str,
    pub offered_key: Option<&'a str>,
    pub kind: &'a str,
    pub instance: &'a str,
    pub boot: &'a str,
    /// JSON text.
    pub capabilities: &'a str,
    pub email: Option<&'a str>,
    pub program: bool,
    pub route: Route<'a>,
    pub route_verified: bool,
    pub take_route: bool,
    /// `None` leaves the setting of the same route as it is.
    pub auto_enter: Option<bool>,
    pub revoke_route: bool,
    pub revoked: Route<'a>,
    pub release_route: bool,
    pub release_host: Option<&'a str>,
}

/// What a registration did.
#[derive(Debug)]
pub struct Registered {
    pub sentence: String,
    pub route: Option<ActiveRoute>,
    /// The adapters of the routes that were released, when that was asked for.
    pub released: Option<Vec<String>>,
    /// How many memberships an earlier node of this name had left; they are gone.
    pub memberships_dropped: usize,
}

/// Why a node was not registered. No row was changed.
#[derive(Debug)]
pub enum NotRegistered {
    /// The key that signed is not the key of the node.
    Key(&'static str),
    Sentence(String),
    Ledger(CoreError),
}

impl From<rusqlite::Error> for NotRegistered {
    fn from(e: rusqlite::Error) -> NotRegistered {
        NotRegistered::Ledger(e.into())
    }
}

impl From<CoreError> for NotRegistered {
    fn from(e: CoreError) -> NotRegistered {
        NotRegistered::Ledger(e)
    }
}

pub(super) fn sentence<T>(text: impl Into<String>) -> Result<T, NotRegistered> {
    Err(NotRegistered::Sentence(text.into()))
}

/// The row a node had before.
struct Known {
    key: Option<String>,
    booted: Option<String>,
    program: bool,
}

impl Writer {
    /// Registers a node, or refreshes its registration, in one transaction that holds the write
    /// lock from its start. A key that is stored is never replaced.
    pub fn register(&mut self, asked: &Registration) -> Result<Registered, NotRegistered> {
        let tx = self.begin()?;
        let known = known(&tx, asked.node)?;
        check_key(asked, known.as_ref())?;
        if !is_safe_node_id(asked.node) {
            return sentence(format!(
                "invalid node id: {} — letters, digits, dash, underscore only",
                python_repr(asked.node)
            ));
        }
        if is_removed(&tx, asked.node)? {
            return sentence(format!(
                "removed node: {} — restore it first, then register",
                asked.node
            ));
        }
        let now = clock::now_iso();
        if let Some(later) = known
            .as_ref()
            .and_then(|k| k.booted.as_ref())
            .filter(|at| **at > now)
        {
            return sentence(format!(
                "a newer instance of {} exists ({later})",
                asked.node
            ));
        }
        if let Some((_, why)) = refusals(asked).into_iter().find(|(refused, _)| *refused) {
            return sentence(why);
        }
        if asked.program && known.as_ref().is_some_and(|k| !k.program) {
            return sentence(
                "an existing agent cannot become a program; register a separate program name",
            );
        }
        let memberships_dropped = match known {
            Some(_) => 0,
            None => drop_memberships(&tx, asked.node)?,
        };
        let claim = match asked.route.whole() {
            Some(route) => Some(claim(&tx, asked, route)?),
            None => None,
        };
        write_node(&tx, asked, &now)?;
        if let (Some(claim), Some(route)) = (&claim, asked.route.whole()) {
            write_route(&tx, asked, claim, route, &now)?;
        }
        let done = without_route(&tx, asked, &now)?;
        let route = active_route(&tx, asked.node)?;
        let sentence = said(asked, claim.as_ref(), &done, route.as_ref());
        tx.commit()?;
        Ok(Registered {
            sentence,
            route,
            released: done.released,
            memberships_dropped,
        })
    }
}

fn known(con: &Connection, node: &str) -> rusqlite::Result<Option<Known>> {
    con.query_row(
        "SELECT node_pubkey, boot_at, is_program FROM nodes WHERE node_id = ?1",
        [node],
        |r| {
            Ok(Known {
                key: r.get(0)?,
                booted: r.get(1)?,
                program: r.get(2)?,
            })
        },
    )
    .optional()
}

/// The ledger may have changed since the signature was verified: the key that signed must still be
/// the one of the node, or for a new node the one it asks to be known by.
fn check_key(asked: &Registration, known: Option<&Known>) -> Result<(), NotRegistered> {
    let (key, why) = match known {
        Some(known) => (known.key.as_deref(), "another key was registered meanwhile"),
        None => (
            asked.offered_key,
            "the node is gone and the request names another key",
        ),
    };
    match key == Some(asked.key) {
        true => Ok(()),
        false => Err(NotRegistered::Key(why)),
    }
}

/// The combinations that are refused, whether each is asked for, in the order they are named.
fn refusals(asked: &Registration) -> [(bool, &'static str); 10] {
    let Route {
        adapter,
        target,
        host,
    } = asked.route;
    let on_terminal = adapter.is_some() || target.is_some();
    let any_part = on_terminal || host.is_some();
    let incomplete = asked.route.whole().is_none();
    [
        (
            asked.program
                && (on_terminal || asked.take_route || asked.revoke_route || asked.route_verified),
            "program nodes cannot claim or take terminal routes",
        ),
        (
            asked.route_verified && incomplete,
            "route_verified requires a complete terminal route",
        ),
        (
            asked.take_route && incomplete,
            "--take-route requires a complete terminal route (adapter, target, and host_id)",
        ),
        (
            asked.auto_enter == Some(true) && incomplete,
            "auto_enter requires a complete terminal route",
        ),
        (
            asked.revoke_route && asked.revoked.whole().is_none(),
            "revoke_route requires a complete rejected route \
             (revoke_adapter, revoke_target, and revoke_host_id)",
        ),
        (
            asked.revoke_route && (any_part || asked.take_route),
            "revoke_route cannot be combined with terminal route fields or take_route",
        ),
        (
            !asked.revoke_route && asked.revoked.parts().iter().any(Option::is_some),
            "rejected route fields require revoke_route=true",
        ),
        (
            asked.release_route && asked.release_host.is_none_or(str::is_empty),
            "release_terminal_route requires release_host_id",
        ),
        (
            asked.release_route
                && (asked.program || any_part || asked.revoke_route || asked.auto_enter.is_some()),
            "release_terminal_route cannot be combined with program, route fields, revoke_route, \
             or auto_enter",
        ),
        (
            !asked.release_route && asked.release_host.is_some(),
            "release_host_id requires release_terminal_route=true",
        ),
    ]
}

fn write_node(con: &Connection, asked: &Registration, now: &str) -> rusqlite::Result<usize> {
    con.execute(
        "INSERT INTO nodes (node_id, instance_id, boot_id, boot_at, kind, protocol_version, \
         capabilities, last_heartbeat_at, registered_at, owner_email, node_pubkey, is_program) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?4, ?4, ?8, ?9, ?10) \
         ON CONFLICT(node_id) DO UPDATE SET \
         instance_id = excluded.instance_id, boot_id = excluded.boot_id, \
         boot_at = excluded.boot_at, kind = excluded.kind, \
         protocol_version = excluded.protocol_version, capabilities = excluded.capabilities, \
         last_heartbeat_at = excluded.last_heartbeat_at, \
         owner_email = COALESCE(excluded.owner_email, nodes.owner_email), \
         is_program = excluded.is_program",
        params![
            asked.node,
            asked.instance,
            asked.boot,
            now,
            asked.kind,
            PROTOCOL_VERSION,
            asked.capabilities,
            asked.email,
            asked.key,
            asked.program
        ],
    )
}

/// The sentence that says what a registration did.
fn said(
    asked: &Registration,
    claim: Option<&Claim>,
    done: &Ended,
    route: Option<&ActiveRoute>,
) -> String {
    let mut text = format!("registered {} ({})", asked.node, asked.kind);
    let Route {
        adapter, target, ..
    } = asked.route;
    if let (Some(claim), Some(adapter)) = (claim, adapter) {
        let auto_enter = if claim.auto_enter { "on" } else { "off" };
        text += &format!(", {ROUTE_MADE}{adapter}, auto_enter={auto_enter}");
        if !claim.owners.is_empty() {
            text += &format!(" (took over route from: {})", claim.owners.join(", "));
        }
    } else if adapter.is_some() && target.is_some() {
        text += " — 🔴 route refused: no host_id. This client is out of date, so no notification \
                 will arrive until it is updated.";
    }
    if done.reclaimed > 0 {
        text += &format!(" (reclaimed its own old tab route: {})", done.reclaimed);
    } else if let Some(route) = route.filter(|_| asked.revoke_route) {
        let proof = if route.verified {
            "verified"
        } else {
            "unverified"
        };
        text += &format!(" (kept existing {proof} tab route)");
    }
    if done.auto_enter_off > 0 {
        text += &format!(
            " (existing route auto_enter reset to off: {})",
            done.auto_enter_off
        );
    }
    if let Some(released) = &done.released {
        let adapters = match released.is_empty() {
            true => "none".to_string(),
            false => released.join(", "),
        };
        text += &format!(" (terminal route released: {adapters})");
    }
    text
}

#[cfg(test)]
mod tests {
    use super::super::create;
    use super::super::place;
    use super::*;

    #[test]
    fn the_key_that_signed_must_still_be_the_one_of_the_node() {
        let dir = std::env::temp_dir().join(format!("tabc-core-register-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let path = dir.join("tabus.db");
        assert!(create(&path).unwrap());
        let mut writer = Writer::open(&place::tests::of(&path)).unwrap();
        let mut asked = |key, offered_key| {
            let done = writer.register(&Registration {
                node: "a",
                key,
                offered_key,
                capabilities: "{}",
                ..Registration::default()
            });
            match done {
                Ok(_) => "registered",
                Err(NotRegistered::Key(_)) => "key",
                Err(_) => "other",
            }
        };
        // Verified with the key of a row that is gone since.
        assert_eq!(asked("one", None), "key");
        assert_eq!(asked("one", Some("two")), "key");
        assert_eq!(asked("one", Some("one")), "registered");
        // Verified before another request registered the name.
        assert_eq!(asked("two", Some("two")), "key");
        assert_eq!(asked("one", Some("two")), "registered");
        drop(writer);

        let con = Connection::open(&path).unwrap();
        let key = |con: &Connection| -> Option<String> {
            con.query_row("SELECT node_pubkey FROM nodes", [], |r| r.get(0))
                .unwrap()
        };
        assert_eq!(key(&con).as_deref(), Some("one"));
        con.execute("UPDATE nodes SET node_pubkey = NULL", [])
            .unwrap();
        let mut writer = Writer::open(&place::tests::of(&path)).unwrap();
        let taken = writer.register(&Registration {
            node: "a",
            key: "two",
            offered_key: Some("two"),
            ..Registration::default()
        });
        assert!(matches!(taken, Err(NotRegistered::Key(_))));
        assert_eq!(key(&con), None);
        drop((con, writer));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
