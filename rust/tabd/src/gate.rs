//! Deciding which node a request acts as, from its signature.

use crate::answer::Answer;
use crate::limits::SIGNATURE_WINDOW_SEC;
use crate::log;
use crate::request::Request;
use std::time::SystemTime;
use tabc_core::canonical::canonical_request;
use tabc_core::clock;
use tabc_core::consts::SIGNING_HEADERS;
use tabc_core::fields::Field;
use tabc_core::ledger::Ledger;
use tabc_core::verify::verify_b58;

const NOT_REGISTERED: &str = "node is not registered";

/// A node, and the public key that its request was verified with.
pub struct Signer {
    pub node: String,
    pub key: String,
}

/// Notes in the log why a signature was refused; returns the answer, which does not say it.
pub fn deny(request: &Request, reason: &str) -> Answer {
    log::line(format_args!(
        "refused {} {} node={:?}: {reason}",
        request.method,
        request.path(),
        request.header("X-Node")
    ));
    Answer::unauthorized()
}

/// Takes a request and the ledger; returns the node whose key signed it, or the answer that
/// refuses it.
pub fn acting_node(request: &Request, ledger: &Ledger) -> Result<String, Answer> {
    let signer = signer(request, |node| {
        Ok(match ledger.node_key(node)? {
            None => Err(NOT_REGISTERED),
            Some(None) => Err("node is registered but has no key"),
            Some(Some(key)) => Ok(key),
        })
    })?;
    Ok(signer.node)
}

/// The same for a request to register: a node without a row signs with the key it asks to be
/// known by.
pub fn registering_node(request: &Request, ledger: &Ledger) -> Result<Signer, Answer> {
    signer(request, |node| {
        Ok(match ledger.node_key(node)? {
            None => match request.fields().get("pubkey") {
                Field::Text(key) => Ok(key),
                _ => Err(NOT_REGISTERED),
            },
            Some(None) => {
                Err("node is registered but has no key; give it one with `tabd admin rotate-key`")
            }
            Some(Some(key)) => Ok(key),
        })
    })
}

/// Takes a request and what finds the key of a node, or says why it has none.
fn signer(
    request: &Request,
    key_of: impl FnOnce(&str) -> Result<Result<String, &'static str>, Answer>,
) -> Result<Signer, Answer> {
    let [node, ts, sig] = SIGNING_HEADERS.map(|h| request.header(h));
    let deny = |reason: &str| deny(request, reason);
    if node.is_empty() || ts.is_empty() || sig.is_empty() {
        return Err(deny("missing X-Node / X-Node-Ts / X-Node-Sig header"));
    }
    let Ok(signed_at) = ts.parse::<i64>() else {
        return Err(deny("timestamp is not a number of seconds"));
    };
    if !in_window(signed_at, clock::seconds(SystemTime::now())) {
        return Err(deny("timestamp outside the replay window (clock skew?)"));
    }
    let key = key_of(&node)?.map_err(deny)?;
    let body = String::from_utf8_lossy(&request.body);
    let signed = canonical_request(&node, &request.method, &request.target, Some(&body), &ts);
    if verify_b58(&key, &sig, &signed) {
        Ok(Signer { node, key })
    } else {
        Err(deny("signature did not verify"))
    }
}

fn in_window(signed_at: i64, now: i64) -> bool {
    signed_at.abs_diff(now) <= SIGNATURE_WINDOW_SEC
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn window_edges() {
        for (signed_at, want) in [(700, true), (699, false), (1300, true), (1301, false)] {
            assert_eq!(in_window(signed_at, 1000), want, "{signed_at}");
        }
        assert!(!in_window(i64::MIN, 1000));
    }
}
