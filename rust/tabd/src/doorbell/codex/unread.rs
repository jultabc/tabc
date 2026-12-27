//! Which letters of the nodes are new or read, from one round to the next, for the diary.

use super::diary::{Diary, Record};
use std::collections::{BTreeSet, HashMap};
use std::path::Path;
use tabc_core::clock;
use tabc_core::codex_receipts::now;
use tabc_core::ledger::{states_of, CodexNode};
use tabc_core::states::SETTLED;

/// The thread of each node and its unread deliveries in the round before.
#[derive(Default)]
pub struct Unread(HashMap<String, (String, BTreeSet<i64>)>);

impl Unread {
    /// Writes to the diary which letters are new or read since the round before.
    pub fn compare(&mut self, nodes: &[CodexNode], letters: &Path, round: u64, diary: &mut Diary) {
        let mut read = Vec::new();
        let mut unread = HashMap::new();
        for one in nodes {
            let after: BTreeSet<i64> = one.unread.iter().copied().collect();
            let before = self.0.get(&one.node);
            if let Some((_, before)) = before.filter(|(id, ids)| *id == one.thread && *ids != after)
            {
                let high = |ids: &BTreeSet<i64>| ids.last().copied().unwrap_or(0);
                let fields = vec![
                    ("round", round.into()),
                    ("thread", (&*one.thread).into()),
                    ("node", (&*one.node).into()),
                    ("unread_before", before.len().into()),
                    ("unread_after", after.len().into()),
                    ("high_before", high(before).into()),
                    ("high_after", high(&after).into()),
                ];
                diary.write(Record::new("unread_snapshot_changed", fields));
                read.extend(before.difference(&after).map(|id| (*id, one)));
            }
            unread.insert(one.node.clone(), (one.thread.clone(), after));
        }
        self.0 = unread;
        read.sort_by_key(|(id, _)| *id);
        let ids: Vec<i64> = read.iter().map(|(id, _)| *id).collect();
        if ids.is_empty() {
            return;
        }
        let Ok(states) = states_of(letters, &ids) else {
            let fields = vec![("round", round.into())];
            diary.write(Record::new("unread_snapshot_failed", fields));
            return;
        };
        for (id, state) in states {
            let of = read.iter().find(|(read, _)| *read == id);
            let Some((_, one)) = of.filter(|_| SETTLED.contains(&&*state)) else {
                continue;
            };
            let fields = vec![
                ("round", round.into()),
                ("thread", (&*one.thread).into()),
                ("node", (&*one.node).into()),
                ("delivery_id", id.into()),
                ("state", state.into()),
                ("observed_at", clock::iso_millis(now()).into()),
            ];
            diary.write(Record::new("read", fields));
        }
    }
}
