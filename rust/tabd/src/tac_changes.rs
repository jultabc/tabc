//! The paths that change tacs: `/tac_create`, `/tac_add`, `/tac_remove`, `/tac_rename`,
//! `/tac_close` and `/tac_link`.

use crate::answer::Answer;
use crate::log;
use crate::random;
use crate::request::Request;
use crate::routes::Server;
use serde_json::json;
use tabc_core::fields::{Field, Fields};
use tabc_core::ledger::{NewTac, Writer, NOT_MEMBER};
use tabc_core::refusal::{Refusal, Stopped};

/// The answer that refuses a change with a code: 403 to a node that is no member, else 400. Its
/// sentence is in `msg`, as in the answer to a change that was made.
fn refused(refusal: &Refusal) -> Answer {
    let status = if refusal.code == NOT_MEMBER { 403 } else { 400 };
    let mut answer = Answer::refused(status, refusal);
    let sentence = answer.body["error"].take();
    if let Some(fields) = answer.body.as_object_mut() {
        fields.remove("error");
        fields.insert("ok".to_string(), json!(false));
        fields.insert("msg".to_string(), sentence);
    }
    answer
}

/// The texts of these fields, `None` for one that is absent or null; 400 when one holds another
/// type.
fn texts<const N: usize>(fields: &Fields, names: [&str; N]) -> Result<[Option<String>; N], Answer> {
    let mut texts = [const { None }; N];
    for (text, name) in texts.iter_mut().zip(names) {
        *text = fields.optional_text(name).map_err(|why| refused(&why))?;
    }
    Ok(texts)
}

/// Takes what became of a change that `node` signed; notes one that was made in the log, with what
/// the request `said`.
fn answered(
    request: &Request,
    node: &str,
    said: &[(&str, Option<&str>)],
    done: Result<String, Stopped>,
) -> Result<Answer, Answer> {
    match done {
        Ok(sentence) => {
            log::tac_change(request.path(), node, said);
            Ok(Answer::new(200, json!({"ok": true, "msg": sentence})))
        }
        Err(Stopped::Sentence(why)) => Err(Answer::new(409, json!({"ok": false, "msg": why}))),
        Err(Stopped::Refused(refusal)) => Err(refused(&refusal)),
        Err(Stopped::Ledger(e)) => Err(e.into()),
    }
}

/// `POST /tac_create`: makes a tac named `tac`; the node that signed is its first member.
pub fn create(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let [name, label, by] = texts(&request.fields(), ["tac", "label", "by"])?;
    let id = random::uuid().map_err(|e| {
        log::line(format_args!("no random bytes: {e}"));
        Answer::internal()
    })?;
    let new = NewTac {
        id: &id,
        name: name.as_deref().unwrap_or_default(),
        label: label.as_deref(),
    };
    let done = Writer::open(&server.ledger)?.create_tac(node, &new);
    let said = [("tac", Some(&id[..])), ("by", by.as_deref())];
    answered(request, node, &said, done)
}

/// `POST /tac_add`: makes the node in `node` a member of `tac`.
pub fn add(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let [tac, member, by] = texts(&request.fields(), ["tac", "node", "by"])?;
    let (tac, member) = (tac.unwrap_or_default(), member.unwrap_or_default());
    let done = Writer::open(&server.ledger)?.add_tac_member(node, &tac, &member);
    let said = [
        ("tac", Some(&tac[..])),
        ("member", Some(&member[..])),
        ("by", by.as_deref()),
    ];
    answered(request, node, &said, done)
}

/// `POST /tac_remove`: ends the membership of the node in `node`.
pub fn remove(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let [tac, member, by] = texts(&request.fields(), ["tac", "node", "by"])?;
    let (tac, member) = (tac.unwrap_or_default(), member.unwrap_or_default());
    let done = Writer::open(&server.ledger)?.remove_tac_member(node, &tac, &member);
    let said = [
        ("tac", Some(&tac[..])),
        ("member", Some(&member[..])),
        ("by", by.as_deref()),
    ];
    answered(request, node, &said, done)
}

/// `POST /tac_rename`: gives `tac` the name in `name`. Its id stays.
pub fn rename(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let fields = request.fields();
    let [tac, name, by] = texts(&fields, ["tac", "name", "by"])?;
    // A name that is absent is "", one that is null is none.
    let name = match fields.get("name") {
        Field::Absent => Some(String::new()),
        _ => name,
    };
    let tac = tac.unwrap_or_default();
    let done = Writer::open(&server.ledger)?.rename_tac(node, &tac, name.as_deref());
    let said = [("tac", Some(&tac[..])), ("by", by.as_deref())];
    answered(request, node, &said, done)
}

/// `POST /tac_close`: closes `tac` for good, with `summary`.
pub fn close(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let [tac, summary, by] = texts(&request.fields(), ["tac", "summary", "by"])?;
    let tac = tac.unwrap_or_default();
    let done = Writer::open(&server.ledger)?.close_tac(node, &tac, summary.as_deref());
    let said = [("tac", Some(&tac[..])), ("by", by.as_deref())];
    answered(request, node, &said, done)
}

/// `POST /tac_link`: notes that the tac `child` continues from the tac `parent`.
pub fn link(server: &Server, request: &Request, node: &str) -> Result<Answer, Answer> {
    let [child, parent, by] = texts(&request.fields(), ["child", "parent", "by"])?;
    let (child, parent) = (child.unwrap_or_default(), parent.unwrap_or_default());
    let done = Writer::open(&server.ledger)?.link_tacs(node, &child, &parent);
    let said = [("tac", Some(&child[..])), ("by", by.as_deref())];
    answered(request, node, &said, done)
}
