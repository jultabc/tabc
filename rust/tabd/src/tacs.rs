//! The paths that read tacs: `/tacs`, `/tac_check`, `/tac_lookup`, `/tac_search` and
//! `/tac_messages`.

use crate::answer::Answer;
use crate::query;
use crate::request::Request;
use crate::routes::Server;
use serde_json::{json, Value};
use std::collections::HashMap;
use tabc_core::ledger::{Ledger, TacSearch, Writer};
use tabc_core::refusal::Stopped;
use tabc_core::text::{is_blank, strip};

/// Longest text to find a tac by, and to search tacs for, in characters.
const NAME_MOST: usize = 200;
const SEARCH_TEXT_MOST: usize = 500;

/// How many hits `/tac_search` gives when no limit is asked for, and at most.
const HITS_DEFAULT: i64 = 50;
const HITS_MOST: i64 = 200;

/// How many letters `/tac_messages` gives when no limit is asked for, and at most.
const LETTERS_DEFAULT: i64 = 50;
const LETTERS_MOST: i64 = 200;

/// `GET /tacs`: every tac, and whether all of them have a UUID for an id.
pub fn list(server: &Server, _request: &Request, _node: &str) -> Result<Answer, Answer> {
    let ledger = Ledger::open(&server.ledger)?;
    let snapshot = ledger.snapshot()?;
    let left = snapshot.tacs_not_converted()?;
    Ok(Answer::new(
        200,
        json!({
            "tacs": snapshot.tacs()?,
            "identifiers": {"converted": left == 0, "unconverted": left},
        }),
    ))
}

/// `GET /tac_check`: the tacs their own name does not find.
pub fn check(server: &Server, _request: &Request, _node: &str) -> Result<Answer, Answer> {
    let ledger = Ledger::open(&server.ledger)?;
    let mismatched = ledger.snapshot()?.tac_key_mismatches()?;
    Ok(Answer::new(200, json!({"mismatched": mismatched})))
}

/// Reads the parameters of a query, decoded; 400 when one comes twice.
fn once(request: &Request) -> Result<HashMap<String, String>, Answer> {
    query::decoded(request.query())
        .into_iter()
        .map(|(name, mut values)| match values.pop() {
            Some(value) if values.is_empty() => Ok((name, value)),
            _ => Err(Answer::sentence(400, "duplicate query parameters")),
        })
        .collect()
}

/// Reads text of 1 to `most` characters that is not blank; `what` names it in the refusal.
fn text_of<'a>(value: Option<&'a String>, most: usize, what: &str) -> Result<&'a str, Answer> {
    value
        .map(String::as_str)
        .filter(|text| !is_blank(text) && text.chars().count() <= most)
        .ok_or_else(|| Answer::sentence(400, &format!("{what} must contain 1..{most} characters")))
}

/// `GET /tac_lookup`: the tac with a name, and those whose name holds that text.
pub fn lookup(server: &Server, request: &Request, _node: &str) -> Result<Answer, Answer> {
    let params = once(request)?;
    let name = text_of(params.get("name"), NAME_MOST, "name")?;
    let ledger = Ledger::open(&server.ledger)?;
    let found = ledger.snapshot()?.tac_named(strip(name))?;
    Ok(Answer::new(
        200,
        json!({"exact": found.exact, "similar": found.similar}),
    ))
}

/// `GET /tac_search`: text in the tacs of the signing node. No delivery changes.
pub fn search(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let params = once(request)?;
    let bad_limit = || {
        Answer::sentence(
            400,
            &format!("limit must be an integer from 1 to {HITS_MOST}"),
        )
    };
    let limit = params.get("limit").map(|text| text.trim());
    let limit = query::limit(limit, HITS_DEFAULT).ok_or_else(bad_limit)?;
    let text = text_of(params.get("q"), SEARCH_TEXT_MOST, "query")?;
    if !(1..=HITS_MOST).contains(&limit) {
        return Err(bad_limit());
    }
    let wanted = TacSearch {
        text,
        tac: params.get("tac").map(String::as_str),
        limit,
    };
    let ledger = Ledger::open(&server.ledger)?;
    let hits = ledger.snapshot()?.search_tacs(node, &wanted)?;
    Ok(Answer::new(200, json!({"hits": hits})))
}

/// The answer that carries a tac, or why it is not shown.
fn shown(seen: Result<Value, Stopped>) -> Result<Value, Answer> {
    seen.map_err(|stopped| match stopped {
        Stopped::Refused(refusal) => Answer::refused(400, &refusal),
        Stopped::Sentence(text) => Answer::sentence(403, &text),
        Stopped::Ledger(e) => e.into(),
    })
}

/// `GET /tac_messages`: a tac as one of its members sees it. With `node` the letters it returns
/// become opened for that node, which must be the one that signed. Of a tac that is not there
/// nothing is written.
pub fn messages(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let query = query::plain(request.query());
    let tac = query.get("tac").copied().unwrap_or_default();
    if tac.is_empty() {
        return Err(Answer::sentence(400, "tac is required"));
    }
    let limit = query::limit(query.get("limit").copied(), LETTERS_DEFAULT)
        .map(|limit| limit.clamp(1, LETTERS_MOST))
        .ok_or_else(|| Answer::sentence(400, "limit must be an integer"))?;
    let ledger = Ledger::open(&server.ledger)?;
    let seen = shown(ledger.snapshot()?.tac_view(node, tac, limit))?;
    let seen = match query.get("node").copied() {
        None => seen,
        Some("") => return Err(Answer::sentence(400, "node is required for tac catch-up")),
        Some(other) if other != node => {
            return Err(Answer::sentence(403, "a node may catch up only itself"))
        }
        Some(_) if seen["exists"] == false => seen,
        Some(_) => shown(Writer::open(&server.ledger)?.tac_catch_up(node, tac, limit))?,
    };
    Ok(Answer::new(200, seen))
}
