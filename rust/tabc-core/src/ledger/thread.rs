//! One thread of messages as a node sees it, drawn as a tree, and a page of that tree.

use super::read::Snapshot;
use super::reply_target::{Refusal, ThreadError, VISIBLE};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

/// Most rows one page holds.
pub const PAGE_MAX: i64 = 500;

/// One message of a thread as a node sees it. `to` is `{"tac": name}`, `{"broadcast": true}` or
/// `{"nodes": [...]}`. `parent_hidden`: it answers a message the node cannot see.
#[derive(Debug, Clone, PartialEq)]
pub struct ThreadRow {
    pub id: String,
    pub sender_id: String,
    pub subject: String,
    pub accepted_at: String,
    pub reply_to: Option<String>,
    pub to: Value,
    pub parent_hidden: bool,
    pub depth: usize,
}

/// A page of rows with what a reader needs to ask for the next one.
#[derive(Debug, PartialEq)]
pub struct Page {
    pub messages: Vec<Value>,
    pub total: usize,
    pub returned: usize,
    pub more: bool,
    pub next_after: Option<String>,
}

fn page_invalid(why: &str) -> Box<Refusal> {
    Box::new(Refusal {
        error: format!("thread page invalid: {why}"),
        code: "THREAD_PAGE_INVALID",
        message: why.to_string(),
        details: json!({"field": "limit/after", "max_limit": PAGE_MAX}),
        retry: "never",
        internal: None,
    })
}

impl Snapshot<'_> {
    /// Takes a node and a reply target; returns the thread the target is in as the node sees it:
    /// oldest first within each branch, parents before their replies, each row with its depth.
    /// A reply to a message the node cannot see is drawn at depth 0.
    pub fn thread_view(&self, node: &str, target: &str) -> Result<Vec<ThreadRow>, ThreadError> {
        let thread_id = self.thread_of(node, target)?;
        let con = self.connection();
        let mut statement = con.prepare(&format!(
            "SELECT m.id, m.sender_id, m.subject, m.accepted_at, m.reply_to, m.tac_id, m.broadcast \
               FROM messages m WHERE m.thread_id = ?2 AND {VISIBLE} ORDER BY m.accepted_at, m.id"
        ))?;
        let found = statement
            .query_map(params![node, thread_id], |r| {
                Ok((
                    ThreadRow {
                        id: r.get(0)?,
                        sender_id: r.get(1)?,
                        subject: r.get(2)?,
                        accepted_at: r.get(3)?,
                        reply_to: r.get(4)?,
                        to: Value::Null,
                        parent_hidden: false,
                        depth: 0,
                    },
                    r.get::<_, Option<String>>(5)?,
                    r.get::<_, i64>(6)?,
                ))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let index: HashMap<String, usize> = found
            .iter()
            .enumerate()
            .map(|(i, (row, _, _))| (row.id.clone(), i))
            .collect();
        let mut rows = Vec::with_capacity(found.len());
        for (mut row, tac_id, broadcast) in found {
            row.to = self.addressees(&row.id, tac_id.as_deref(), broadcast != 0)?;
            row.parent_hidden = row
                .reply_to
                .as_deref()
                .is_some_and(|parent| !parent.is_empty() && !index.contains_key(parent));
            rows.push(row);
        }
        Ok(draw(rows, &index))
    }

    /// Takes a message and what it was sent to; returns the `to` value of its row.
    fn addressees(
        &self,
        id: &str,
        tac_id: Option<&str>,
        broadcast: bool,
    ) -> Result<Value, ThreadError> {
        let con = self.connection();
        if let Some(tac_id) = tac_id.filter(|t| !t.is_empty()) {
            let named: Option<(Option<String>, Option<String>)> = con
                .query_row(
                    "SELECT name, label FROM tacs WHERE tac_id = ?1",
                    [tac_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let label = named
                .into_iter()
                .flat_map(|(name, label)| [name, label])
                .flatten()
                .find(|text| !text.is_empty())
                .unwrap_or_else(|| tac_id.to_string());
            return Ok(json!({"tac": label}));
        }
        if broadcast {
            return Ok(json!({"broadcast": true}));
        }
        let mut statement = con.prepare(
            "SELECT recipient_id FROM deliveries WHERE message_id = ?1 ORDER BY recipient_id",
        )?;
        let nodes = statement
            .query_map([id], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(json!({"nodes": nodes}))
    }
}

/// Takes the rows of a thread in time order and where each id is among them; returns them in
/// drawn order with their depth. A row whose parent is in the thread follows that parent; a row
/// in a loop of replies is left out.
fn draw(rows: Vec<ThreadRow>, index: &HashMap<String, usize>) -> Vec<ThreadRow> {
    let mut children: HashMap<usize, Vec<usize>> = HashMap::new();
    let mut tops = Vec::new();
    for (i, row) in rows.iter().enumerate() {
        match row.reply_to.as_ref().and_then(|parent| index.get(parent)) {
            Some(parent) => children.entry(*parent).or_default().push(i),
            None => tops.push(i),
        }
    }
    let mut slots: Vec<Option<ThreadRow>> = rows.into_iter().map(Some).collect();
    let mut drawn = Vec::new();
    let mut stack: Vec<(usize, usize)> = tops.into_iter().rev().map(|i| (i, 0)).collect();
    while let Some((i, depth)) = stack.pop() {
        if let Some(mut row) = slots[i].take() {
            row.depth = depth;
            drawn.push(row);
        }
        for child in children.get(&i).into_iter().flatten().rev() {
            stack.push((*child, depth + 1));
        }
    }
    drawn
}

/// Takes drawn rows, how many to give and the id of the last row of the page before; returns the
/// page after that row. `after` must be the id of a row of `rows`. A row's `parent_elsewhere` is
/// true when its parent is a visible row on another page.
pub fn thread_page(
    rows: &[ThreadRow],
    limit: i64,
    after: Option<&str>,
) -> Result<Page, Box<Refusal>> {
    if !(1..=PAGE_MAX).contains(&limit) {
        return Err(page_invalid(&format!(
            "limit must be an integer from 1 to {PAGE_MAX}"
        )));
    }
    let start = match after {
        None => 0,
        Some(id) => match rows.iter().position(|row| row.id == id) {
            Some(i) => i + 1,
            None => {
                return Err(page_invalid(
                    "after must be the id of a row of this thread, as next_after gives it",
                ))
            }
        },
    };
    let end = rows.len().min(start.saturating_add(limit as usize));
    let page = &rows[start..end];
    let on_page: HashSet<&str> = page.iter().map(|row| row.id.as_str()).collect();
    let messages = page
        .iter()
        .map(|row| {
            let parent = row.reply_to.as_deref().filter(|p| !p.is_empty());
            let elsewhere = parent.is_some_and(|p| !row.parent_hidden && !on_page.contains(p));
            json!({
                "id": row.id,
                "sender_id": row.sender_id,
                "subject": row.subject,
                "accepted_at": row.accepted_at,
                "reply_to": row.reply_to,
                "to": row.to,
                "parent_hidden": row.parent_hidden,
                "depth": row.depth,
                "parent_elsewhere": elsewhere,
            })
        })
        .collect();
    let more = end < rows.len();
    Ok(Page {
        messages,
        total: rows.len(),
        returned: page.len(),
        more,
        next_after: page.last().filter(|_| more).map(|row| row.id.clone()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(id: &str, reply_to: Option<&str>) -> ThreadRow {
        ThreadRow {
            id: id.to_string(),
            sender_id: "a".to_string(),
            subject: String::new(),
            accepted_at: String::new(),
            reply_to: reply_to.map(String::from),
            to: Value::Null,
            parent_hidden: false,
            depth: 0,
        }
    }

    fn drawn(rows: Vec<ThreadRow>) -> Vec<(String, usize)> {
        let index = rows
            .iter()
            .enumerate()
            .map(|(i, r)| (r.id.clone(), i))
            .collect();
        draw(rows, &index)
            .into_iter()
            .map(|r| (r.id, r.depth))
            .collect()
    }

    #[test]
    fn replies_follow_their_parent_and_a_loop_is_left_out() {
        let rows = vec![
            row("r0", None),
            row("r1", Some("r0")),
            row("r2", Some("r0")),
            row("r3", Some("r1")),
            row("l1", Some("l2")),
            row("l2", Some("l1")),
        ];
        let want = [("r0", 0), ("r1", 1), ("r3", 2), ("r2", 1)];
        let want: Vec<_> = want.iter().map(|(i, d)| (i.to_string(), *d)).collect();
        assert_eq!(drawn(rows), want);
    }

    #[test]
    fn a_page_ends_where_the_next_begins() {
        let rows: Vec<_> = (0..5).map(|i| row(&format!("m{i}"), None)).collect();
        let first = thread_page(&rows, 2, None).unwrap();
        assert_eq!((first.returned, first.more), (2, true));
        assert_eq!(first.next_after.as_deref(), Some("m1"));
        let last = thread_page(&rows, 2, Some("m3")).unwrap();
        assert_eq!(
            (last.returned, last.more, last.next_after),
            (1, false, None)
        );
        for limit in [0, -1, PAGE_MAX + 1] {
            assert_eq!(
                thread_page(&rows, limit, None).unwrap_err().code,
                "THREAD_PAGE_INVALID"
            );
        }
        assert!(thread_page(&rows, 1, Some("nope")).is_err());
        assert_eq!(thread_page(&rows, PAGE_MAX, None).unwrap().returned, 5);
    }
}
