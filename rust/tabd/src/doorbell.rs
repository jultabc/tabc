//! The doorbell line written after a letter is stored.

use serde_json::json;
use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use tabc_core::clock;
use tabc_core::environment;
use tabc_core::ledger::{Ledger, Place, Sent};
use tabc_core::letter::Letter;

/// Where doorbell lines go, one file for each day.
pub struct Doorbell {
    pub spool: PathBuf,
}

impl Doorbell {
    /// Takes the ledger, a letter and what was stored of it; appends one line that names its
    /// sender, subject and recipients with their unread counts, never its body. The error is a
    /// sentence for the sender.
    pub fn ring(&self, ledger: &Place, letter: &Letter, sent: &Sent) -> Result<(), String> {
        if let Some(switch) = environment::doorbell_must_fail() {
            return Err(format!("forced failure ({switch})"));
        }
        if self.spool.as_os_str().is_empty() {
            return Err("the doorbell directory has no name".to_string());
        }
        let counts = Ledger::open(ledger)
            .and_then(|ledger| ledger.snapshot()?.unread_counts())
            .map_err(|e| e.to_string())?;
        let queued: BTreeMap<&str, i64> = sent
            .recipients
            .iter()
            .map(|node| (node.as_str(), counts.get(node).copied().unwrap_or(0)))
            .collect();
        let queued: Vec<String> = queued
            .iter()
            .map(|(node, count)| format!("{node}: {count} queued"))
            .collect();
        let mut line = json!({
            "type": "TABC_DOORBELL",
            "recipient": sent.recipients.join(","),
            "message_id": sent.id,
            "summary": format!("{} sent a message · {}", letter.sender, queued.join(" / ")),
            "sender": letter.sender,
            "subject": letter.subject,
        })
        .to_string();
        line.push('\n');
        let day = clock::local_day().map_err(|e| e.to_string())?;
        fs::create_dir_all(&self.spool)
            .and_then(|()| {
                OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(self.spool.join(format!("{day}.jsonl")))
            })
            .and_then(|mut file| file.write_all(line.as_bytes()))
            .map_err(|e| e.to_string())
    }
}
