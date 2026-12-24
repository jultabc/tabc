//! Requests that change something: their fields, and the answers with `ok` and the sentence in
//! `msg`.

use crate::answer::Answer;
use crate::request::Request;
use serde_json::json;
use tabc_core::fields::{Field, Fields};
use tabc_core::ledger::NOT_MEMBER;
use tabc_core::refusal::{Refusal, Stopped};

/// Reads the fields of a request about the node that signed it; 403 when it names another.
pub fn own_fields(request: &Request, node: &str) -> Result<Fields, Answer> {
    let fields = request.fields();
    if fields.get("node") == Field::Text(node.to_string()) {
        Ok(fields)
    } else {
        Err(Answer::sentence(403, "a node may act only on its own node"))
    }
}

/// The answer to a change that cannot be made as things are.
pub fn not_done(why: &str) -> Answer {
    Answer::new(409, json!({"ok": false, "msg": why}))
}

/// The answer that refuses a change with a code. Its sentence is in `msg`, as in the answer to a
/// change that was made.
pub fn refused(status: u16, refusal: &Refusal) -> Answer {
    let mut answer = Answer::refused(status, refusal);
    let sentence = answer.body["error"].take();
    if let Some(fields) = answer.body.as_object_mut() {
        fields.remove("error");
        fields.insert("ok".to_string(), json!(false));
        fields.insert("msg".to_string(), sentence);
    }
    answer
}

/// Takes what became of a change; returns its answer. 403 for a node that is no member.
pub fn answered(done: Result<String, Stopped>) -> Result<Answer, Answer> {
    match done {
        Ok(sentence) => Ok(Answer::new(200, json!({"ok": true, "msg": sentence}))),
        Err(Stopped::Sentence(why)) => Err(not_done(&why)),
        Err(Stopped::Refused(refusal)) => {
            let status = if refusal.code == NOT_MEMBER { 403 } else { 400 };
            Err(refused(status, &refusal))
        }
        Err(Stopped::Ledger(e)) => Err(e.into()),
    }
}

/// The texts of these fields, `None` for one that is absent or null; 400 when one holds another
/// type.
pub fn texts<const N: usize>(
    fields: &Fields,
    names: [&str; N],
) -> Result<[Option<String>; N], Answer> {
    let mut texts = [const { None }; N];
    for (text, name) in texts.iter_mut().zip(names) {
        *text = fields
            .optional_text(name)
            .map_err(|why| refused(400, &why))?;
    }
    Ok(texts)
}
