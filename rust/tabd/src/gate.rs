//! Deciding which node a request acts as, from its signature.

use crate::answer::Answer;
use crate::limits::SIGNATURE_WINDOW_SEC;
use crate::log;
use crate::request::Request;
use std::time::{SystemTime, UNIX_EPOCH};
use tabc_core::canonical::canonical_request;
use tabc_core::ledger::Ledger;
use tabc_core::verify::verify_b58;

/// Takes a request and the ledger; returns the node whose key signed it, or the answer that
/// refuses it. The reason of a refused signature goes to the log only.
pub fn acting_node(request: &Request, ledger: &Ledger) -> Result<String, Answer> {
    let [node, ts, sig] = ["X-Node", "X-Node-Ts", "X-Node-Sig"].map(|h| request.header(h));
    let deny = |reason: &str| {
        log::line(format_args!(
            "refused {} {} node={node:?}: {reason}",
            request.method,
            request.path()
        ));
        Answer::unauthorized()
    };
    if node.is_empty() || ts.is_empty() || sig.is_empty() {
        return Err(deny("missing X-Node / X-Node-Ts / X-Node-Sig header"));
    }
    let Ok(signed_at) = ts.parse::<i64>() else {
        return Err(deny("timestamp is not a number of seconds"));
    };
    if !in_window(signed_at, now()) {
        return Err(deny("timestamp outside the replay window (clock skew?)"));
    }
    let key = match ledger.node_key(&node)? {
        None => return Err(deny("node is not registered")),
        Some(None) => return Err(deny("node is registered but has no key")),
        Some(Some(key)) => key,
    };
    let body = String::from_utf8_lossy(&request.body);
    let signed = canonical_request(&node, &request.method, &request.target, Some(&body), &ts);
    if verify_b58(&key, &sig, &signed) {
        Ok(node)
    } else {
        Err(deny("signature did not verify"))
    }
}

/// Seconds since 1970 on this machine's clock; negative before that.
fn now() -> i64 {
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(since) => since.as_secs() as i64,
        Err(before) => -(before.duration().as_secs() as i64),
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
