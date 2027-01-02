//! One change of the ledger of receipts, and what is read from the versions of our text.

use super::super::owners::Owners;
use super::super::server::Item;
use super::super::wanted::Stop;
use super::*;

/// A change of the ledger of receipts that is being made.
pub struct Change<'a> {
    pub receipts: &'a Receipts,
    pub owners: &'a Owners,
    pub id: &'a str,
    /// What the server refused: the event, whether our text still waits, until when it is held
    /// back, and why.
    pub refused: Option<(&'static str, &'static str, f64, Why)>,
}

impl Change<'_> {
    pub fn owned(&self) -> Result<(), Stop> {
        match self.owners.is_own(self.id).map_err(no_owner)? {
            true => Ok(()),
            false => Err(Stop::NotOwner),
        }
    }

    pub fn versions(&self, item: Option<i64>) -> Result<Vec<Version>, Stop> {
        item.map_or(Ok(Vec::new()), |item| {
            Ok(self.receipts.versions(self.id, item)?)
        })
    }

    /// The version that was to be put there.
    pub fn intended(&self, row: &Thread) -> Result<Version, Stop> {
        let versions = self.versions(row.intent_item)?.into_iter();
        let mut wanted = versions.filter(|one| Some(one.version) == row.intent_version);
        wanted.next().ok_or_else(no_version)
    }

    /// Notes an event, unless the last one that was noted so is of the same kind.
    pub fn note_once(&self, row: &mut Thread, kind: &str, detail: &str) -> Result<(), Stop> {
        if row.noted.as_deref() != Some(kind) {
            self.receipts.event(self.id, kind, detail)?;
            row.noted = Some(kind.to_string());
        }
        Ok(())
    }

    pub fn refused(
        &mut self,
        row: &mut Thread,
        key: &str,
        kind: &'static str,
        relist: &'static str,
        why: Why,
        what: &str,
    ) -> Result<(), Stop> {
        let at = now();
        row.refused = Some(key.to_string());
        row.refused_at = Some(at);
        self.note_once(row, kind, &format!("{what}: {why}"))?;
        self.refused = Some((kind, relist, at + REFUSED_WAIT, why));
        Ok(())
    }

    /// Nothing of ours waits any more.
    pub fn retire(&self, row: &mut Thread, why: &str) -> Result<(), Stop> {
        self.receipts.drop_versions_but(self.id, None)?;
        for mut told in self.receipts.told(self.id)? {
            told.in_item = false;
            told.gone_floor = None;
            self.receipts.save_told(self.id, &told)?;
        }
        row.phase = Phase::Idle;
        row.held_item = None;
        row.held_client_id = None;
        row.held_added_at = None;
        row.submission = None;
        row.body_hash = None;
        no_intent(row);
        settled(row);
        Ok(self.receipts.event(self.id, "RETIRED", why)?)
    }

    /// Goes on with a text of version 0.2.10.
    pub fn hold_old(&self, row: &mut Thread, item: &Item) -> Result<Word, Stop> {
        let told = self.receipts.told(self.id)?.into_iter();
        let highs = told.filter(|told| told.until > 0);
        let one = Version {
            item: row.next_item,
            version: 0,
            client_id: item.client_id.clone(),
            submission: Some(item.id.clone()),
            text: item.text.clone(),
            highs: highs.map(|told| (told.node, told.until)).collect(),
            is_confirmed: true,
        };
        self.receipts.add_version(self.id, &one)?;
        row.phase = Phase::Held;
        row.held_item = Some(row.next_item);
        row.next_item += 1;
        row.held_client_id = Some(one.client_id);
        row.held_added_at = Some(now());
        row.submission = one.submission;
        row.body_hash = None;
        Ok(HELD)
    }
}

pub fn row_of(receipts: &Receipts, id: &str) -> Result<Thread, Fault> {
    receipts.thread(id)?.ok_or_else(|| Fault {
        code: None,
        why: format!("the row of thread {id} is gone"),
    })
}

pub fn no_version() -> Stop {
    let why = "a version of our text is not there".to_string();
    Fault { code: None, why }.into()
}

pub fn no_owner(e: std::io::Error) -> Stop {
    let why = format!("record of the owner: {e}");
    Fault {
        code: e.raw_os_error(),
        why,
    }
    .into()
}

/// No text is being put into the queue any more.
pub fn no_intent(row: &mut Thread) {
    no_change(row);
    row.intent_client_id = None;
}

/// Our text there is not being changed any more.
pub fn no_change(row: &mut Thread) {
    row.intent_item = None;
    row.intent_version = None;
    row.intent_reason = None;
}

pub fn settled(row: &mut Thread) {
    row.noted = None;
    row.refused = None;
    row.refused_at = None;
}

/// A version that is to be put into the queue, with its tag.
pub fn version((item, version): (i64, i64), client_id: &str, body: &str, highs: &Highs) -> Version {
    let [begin, end] = TAG;
    Version {
        item,
        version,
        client_id: client_id.to_string(),
        submission: None,
        text: format!("{body}\n{begin}{item}.{version}{end}"),
        highs: highs.clone(),
        is_confirmed: false,
    }
}

/// The hash of a text without its tag.
pub fn hash_of(text: &str) -> String {
    hex_sha256(text.rsplit_once('\n').map_or(text, |(body, _)| body))
}

/// The item and the version in the last line of a text.
pub fn tag_of(text: &str) -> Option<(i64, i64)> {
    let [begin, end] = TAG;
    let last = text.rsplit('\n').next()?;
    let (item, version) = last
        .strip_prefix(begin)?
        .strip_suffix(end)?
        .split_once('.')?;
    let number = |text: &str| {
        let is_number = text.bytes().all(|b| b.is_ascii_digit());
        text.parse().ok().filter(|_| is_number)
    };
    Some((number(item)?, number(version)?))
}

/// Whether our text may still tell of a node.
pub fn may_tell(node: &str, versions: &[Version]) -> bool {
    let confirmed = versions.iter().rfind(|one| one.is_confirmed);
    let since = confirmed.map_or(0, |one| one.version);
    let is_later = |one: &&Version| !one.is_confirmed && one.version > since;
    let mut open = confirmed
        .into_iter()
        .chain(versions.iter().filter(is_later));
    open.any(|one| one.highs.contains_key(node))
}

/// How far the versions that count for a node tell of it, or 0.
pub fn highest(versions: &[Version], told: &Told) -> i64 {
    let counted = versions
        .iter()
        .filter(|one| told.counts(one.item, one.version));
    let highs = counted.filter_map(|one| one.highs.get(&told.node));
    highs.copied().max().unwrap_or(0)
}
