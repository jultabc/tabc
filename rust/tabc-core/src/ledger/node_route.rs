//! The route of a node: the terminal its bell rings on. A terminal has one node on an installation.

use super::register::{sentence, NotRegistered, Registration};
use rusqlite::{params, Connection, ErrorCode, OptionalExtension};

/// The adapters of routes that lead to a terminal, for `IN`.
const TERMINAL_ADAPTERS: &str = "('iterm2', 'tmux')";

/// A terminal on one installation: how to reach it, which one it is, and the installation. A part
/// that is not known is `None`, never "".
#[derive(Debug, Default, Clone, Copy)]
pub struct Route<'a> {
    pub adapter: Option<&'a str>,
    pub target: Option<&'a str>,
    pub host: Option<&'a str>,
}

impl<'a> Route<'a> {
    pub(super) fn parts(&self) -> [Option<&'a str>; 3] {
        [self.adapter, self.target, self.host]
    }

    pub(super) fn whole(&self) -> Option<[&'a str; 3]> {
        Some([self.adapter?, self.target?, self.host?])
    }
}

/// The route a node has after its registration.
#[derive(Debug, PartialEq)]
pub struct ActiveRoute {
    pub verified: bool,
    pub auto_enter: bool,
}

/// A route a node may have: whether its bell presses Enter, and the nodes that lose it.
pub(super) struct Claim {
    pub(super) auto_enter: bool,
    pub(super) owners: Vec<String>,
}

pub(super) fn claim(
    con: &Connection,
    asked: &Registration,
    [adapter, target, host]: [&str; 3],
) -> Result<Claim, NotRegistered> {
    // Its own route: whether it is this one and active, its proof, and its setting.
    let own: Option<(bool, bool, bool)> = con
        .query_row(
            "SELECT revoked_at IS NULL AND adapter = ?2 AND target = ?3 AND host_id IS ?4, \
             provenance_verified, auto_enter FROM tab_routes WHERE node_id = ?1",
            [asked.node, adapter, target, host],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    if own.is_some_and(|(same, verified, _)| verified && !same) && !asked.route_verified {
        return sentence(
            "a previously verified terminal route can be replaced only by a client with current \
             TTY proof",
        );
    }
    let owners = con
        .prepare(
            "SELECT node_id FROM tab_routes \
             WHERE host_id IS ?1 AND target = ?2 AND node_id != ?3 AND revoked_at IS NULL",
        )?
        .query_map([host, target, asked.node], |r| r.get(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    if !owners.is_empty() && !asked.take_route {
        return sentence(format!(
            "route is already owned by another node on this pane: {}. \
             Register from a different pane, or pass --take-route to move it.",
            owners.join(", ")
        ));
    }
    let kept = own.is_some_and(|(same, _, auto_enter)| same && auto_enter);
    Ok(Claim {
        auto_enter: asked.auto_enter.unwrap_or(kept),
        owners,
    })
}

/// Gives the node its route and ends that of its owners. An old ledger allows one node per
/// terminal on all installations together; there a node of another one keeps it.
pub(super) fn write_route(
    con: &Connection,
    asked: &Registration,
    claim: &Claim,
    [adapter, target, host]: [&str; 3],
    now: &str,
) -> Result<(), NotRegistered> {
    con.execute(
        "UPDATE tab_routes SET revoked_at = ?1 \
         WHERE host_id IS ?2 AND target = ?3 AND node_id != ?4 AND revoked_at IS NULL",
        [now, host, target, asked.node],
    )?;
    let written = con.execute(
        "INSERT INTO tab_routes (node_id, adapter, target, host_id, registered_at, last_seen_at, \
         auto_enter, provenance_verified, revoked_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?5, ?6, ?7, NULL) \
         ON CONFLICT(node_id) DO UPDATE SET \
         adapter = excluded.adapter, target = excluded.target, host_id = excluded.host_id, \
         last_seen_at = excluded.last_seen_at, \
         provenance_verified = MAX(tab_routes.provenance_verified, excluded.provenance_verified), \
         auto_enter = excluded.auto_enter, revoked_at = NULL",
        params![
            asked.node,
            adapter,
            target,
            host,
            now,
            claim.auto_enter,
            asked.route_verified
        ],
    );
    let failed = match written {
        Ok(_) => return Ok(()),
        Err(e) => e,
    };
    if failed.sqlite_error_code() != Some(ErrorCode::ConstraintViolation) {
        return Err(failed.into());
    }
    let other: Option<String> = con
        .query_row(
            "SELECT node_id FROM tab_routes \
             WHERE target = ?1 AND node_id != ?2 AND revoked_at IS NULL",
            [target, asked.node],
            |r| r.get(0),
        )
        .optional()?;
    match other {
        None => Err(failed.into()),
        Some(node) => sentence(format!(
            "this ledger allows one node per terminal target, and a node of another host has it: \
             {node}"
        )),
    }
}

/// What a registration that names no whole route did to the route the node had.
pub(super) struct Ended {
    pub(super) reclaimed: usize,
    pub(super) released: Option<Vec<String>>,
    pub(super) auto_enter_off: usize,
}

pub(super) fn without_route(
    con: &Connection,
    asked: &Registration,
    now: &str,
) -> rusqlite::Result<Ended> {
    let reclaimed = match asked.program {
        false => 0,
        true => con.execute(
            "UPDATE tab_routes SET revoked_at = ?1 WHERE node_id = ?2 AND revoked_at IS NULL",
            [now, asked.node],
        )?,
    };
    let released = match asked.release_host.filter(|_| asked.release_route) {
        None => None,
        Some(host) => {
            let mut statement = con.prepare(&format!(
                "UPDATE tab_routes SET revoked_at = ?1 WHERE node_id = ?2 AND host_id IS ?3 \
                 AND adapter IN {TERMINAL_ADAPTERS} AND revoked_at IS NULL RETURNING adapter"
            ))?;
            let adapters = statement.query_map([now, asked.node, host], |r| r.get(0))?;
            Some(adapters.collect::<rusqlite::Result<_>>()?)
        }
    };
    let auto_enter_off = match asked.route.whole().is_none() && asked.auto_enter == Some(false) {
        false => 0,
        true => con.execute(
            "UPDATE tab_routes SET auto_enter = 0 \
             WHERE node_id = ?1 AND auto_enter != 0 AND revoked_at IS NULL",
            [asked.node],
        )?,
    };
    Ok(Ended {
        reclaimed,
        released,
        auto_enter_off,
    })
}

pub(super) fn active_route(con: &Connection, node: &str) -> rusqlite::Result<Option<ActiveRoute>> {
    con.query_row(
        "SELECT provenance_verified, auto_enter FROM tab_routes \
         WHERE node_id = ?1 AND revoked_at IS NULL",
        [node],
        |r| {
            Ok(ActiveRoute {
                verified: r.get(0)?,
                auto_enter: r.get(1)?,
            })
        },
    )
    .optional()
}
