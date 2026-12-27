//! The lines that say why tabd refused a request.

use crate::ending::{Ending, FAILED};
use crate::fields::{list_or_none, shown, shown_or, some};
use crate::print::Printed;
use crate::python;
use serde_json::Value;
use tabc_core::consts::REPLY_TARGET_AMBIGUOUS;

/// Prints why a request failed; returns the ending.
pub fn failed(why: &Value, out: &mut Printed) -> Ending {
    out.line(format!("failed: {}", python::text(why)));
    Ending::said(FAILED)
}

/// Prints the code of a refusal when it has one, and the ids a shortened id could mean.
pub fn explain(answer: &Value, out: &mut Printed) -> Result<(), Ending> {
    if some(answer, "code").is_some() {
        out.line(format!("  {}", code_line(answer)?));
    }
    for line in candidate_lines(answer)? {
        out.line(format!("  {line}"));
    }
    Ok(())
}

/// Takes an answer with a `code`; returns the code, and the size against the limit when it has one.
pub fn code_line(answer: &Value) -> Result<String, Ending> {
    let code = shown(answer, "code")?;
    let details = answer.get("details").unwrap_or(&Value::Null);
    let part = |name: &str| details.get(name).map(python::text);
    Ok(match (part("bytes"), part("limit")) {
        (Some(bytes), Some(limit)) => {
            let field = shown_or(details, "field", "request");
            format!("code {code} · {field} {bytes}/{limit} bytes")
        }
        _ => format!("code {code}"),
    })
}

/// The ids that a shortened id could mean, one in a line; none for another refusal.
fn candidate_lines(answer: &Value) -> Result<Vec<String>, Ending> {
    let details = match answer.get("code").and_then(Value::as_str) {
        Some(REPLY_TARGET_AMBIGUOUS) => answer.get("details").unwrap_or(&Value::Null),
        _ => return Ok(Vec::new()),
    };
    let candidates = list_or_none(details, "candidates")?.iter();
    let mut lines: Vec<String> = candidates
        .map(|id| format!("candidate {}", python::text(id)))
        .collect();
    if let Some(more) = some(details, "more") {
        lines.push(format!("and {} more", python::text(more)));
    }
    Ok(lines)
}
