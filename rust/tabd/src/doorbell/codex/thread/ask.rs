//! What is asked of the server, with a note of it before, and of what came of it after.

use super::*;

impl Step<'_> {
    pub fn add(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        let new_id = random::uuid().map_err(|e| Fault {
            code: None,
            why: format!("no new id: {e}"),
        })?;
        let client_id = format!("{OURS}{new_id}");
        let body = wanted.body.as_deref().unwrap_or_default();
        let (text, item) = self.change(|to, row| {
            to.owned()?;
            let item = row.next_item;
            let one = version((item, 1), &client_id, body, &wanted.highs);
            to.receipts.add_version(to.id, &one)?;
            row.phase = Phase::AddIntent;
            row.next_item = item + 1;
            row.intent_item = Some(item);
            row.intent_version = Some(1);
            row.intent_client_id = Some(client_id.clone());
            row.intent_added_at = Some(now());
            row.intent_reason = Some("new".to_string());
            row.noted = None;
            Ok((one.text, item))
        })?;
        let began = Instant::now();
        let added = server.add(self.id, &client_id, &text);
        let more = added
            .as_ref()
            .ok()
            .map(|id| ("submission_id", id.as_str().into()));
        self.note_call("add", began, added.as_ref().map(|_| "ok"), more);
        match added {
            Ok(submission) => {
                self.added(Some(&submission))?;
                Ok("queued")
            }
            Err(e) => {
                let why = refused(e)?;
                self.change(|to, row| {
                    let told = to.receipts.told(to.id)?;
                    let was_gone = row.held_item.is_some()
                        && told.iter().any(|told| told.gone_floor.is_some());
                    row.phase = if was_gone { Phase::Gone } else { Phase::Idle };
                    to.receipts.drop_version(to.id, item, 1)?;
                    no_intent(row);
                    to.refused(row, &wanted.key(), ADD_REFUSED, "", why, "our item")
                })?;
                Ok(REFUSED)
            }
        }
    }

    /// Notes that our text was put into the queue, and its id there when that is known.
    pub fn added(&mut self, submission: Option<&str>) -> Result<(), Stop> {
        let highs = self.change(|to, row| {
            let one = to.intended(row)?;
            let place = (one.item, one.version);
            to.receipts.confirm_version(to.id, place, submission)?;
            to.receipts.drop_versions_but(to.id, Some(one.item))?;
            for mut told in to.receipts.told(to.id)? {
                told.before = told.until;
                told.gone_floor = None;
                told.in_item = one.highs.contains_key(&told.node);
                told.until = *one.highs.get(&told.node).unwrap_or(&told.until);
                to.receipts.save_told(to.id, &told)?;
            }
            row.phase = Phase::Held;
            row.held_item = Some(one.item);
            row.held_client_id = Some(one.client_id.clone());
            row.held_added_at = row.intent_added_at;
            row.submission = submission.map(str::to_string);
            row.body_hash = Some(hash_of(&one.text));
            no_intent(row);
            settled(row);
            Ok(one.highs)
        })?;
        self.ring(&highs, Outcome::Queued)
    }

    pub fn update(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        let body = wanted.body.as_deref().unwrap_or_default();
        let (text, submission, place) = self.change(|to, row| {
            to.owned()?;
            let versions = to.versions(row.held_item)?;
            let last = versions.last().ok_or_else(no_version)?;
            let place = (last.item, last.version + 1);
            let client_id = row.held_client_id.clone().unwrap_or_default();
            let one = version(place, &client_id, body, &wanted.highs);
            to.receipts.add_version(to.id, &one)?;
            row.phase = Phase::UpdateIntent;
            row.intent_item = Some(place.0);
            row.intent_version = Some(place.1);
            row.intent_reason = Some("update".to_string());
            Ok((one.text, row.submission.clone().unwrap_or_default(), place))
        })?;
        let began = Instant::now();
        let updated = server.update(self.id, &submission, &text);
        self.note_call("update", began, updated.as_ref().map(|()| "ok"), None);
        let Err(e) = updated else {
            self.updated()?;
            return Ok("updated");
        };
        let why = refused(e)?;
        let row = self.row()?;
        if !is_in(&self.queue(server)?, &row) {
            self.note_refusal(UPDATE_REFUSED, "absent", None, &why);
            return self.look_in_turns(wanted, server);
        }
        self.change(|to, row| {
            to.receipts.drop_version(to.id, place.0, place.1)?;
            row.phase = Phase::Held;
            no_change(row);
            let key = wanted.key();
            to.refused(row, &key, UPDATE_REFUSED, "present", why, "our item")
        })?;
        Ok(REFUSED)
    }

    fn updated(&mut self) -> Result<(), Stop> {
        let highs = self.change(|to, row| {
            let one = to.intended(row)?;
            let place = (one.item, one.version);
            to.receipts.confirm_version(to.id, place, None)?;
            for mut told in to.receipts.told(to.id)? {
                told.in_item = one.highs.contains_key(&told.node);
                told.until = *one.highs.get(&told.node).unwrap_or(&told.until);
                to.receipts.save_told(to.id, &told)?;
            }
            row.phase = Phase::Held;
            row.body_hash = Some(hash_of(&one.text));
            no_change(row);
            settled(row);
            Ok(one.highs)
        })?;
        self.ring(&highs, Outcome::Updated)
    }

    pub fn delete(&mut self, server: &mut Server) -> Result<Word, Stop> {
        let submission = self.change(|to, row| {
            to.owned()?;
            row.phase = Phase::DeleteIntent;
            row.intent_reason = Some("delete".to_string());
            Ok(row.submission.clone().unwrap_or_default())
        })?;
        let Err(why) = self.delete_item(server, &submission)? else {
            let highs = self.change(|to, row| {
                let told = to.receipts.told(to.id)?.into_iter();
                let told = told.filter(|told| told.in_item);
                let highs: Highs = told.map(|told| (told.node, told.until)).collect();
                to.retire(row, "deleted")?;
                Ok(highs)
            })?;
            self.ring(&highs, Outcome::Deleted)?;
            return Ok("deleted");
        };
        let row = self.row()?;
        if !is_in(&self.queue(server)?, &row) {
            self.note_refusal(DELETE_REFUSED, "absent", None, &why);
            return self.look_in_turns(&Wanted::nothing(), server);
        }
        self.change(|to, row| {
            row.phase = Phase::Held;
            row.intent_reason = None;
            to.refused(row, DELETION, DELETE_REFUSED, "present", why, "our item")
        })?;
        Ok(REFUSED)
    }

    /// Loads a thread whose queue has held our text for long: once for each text.
    pub fn resume_once(&mut self, server: &mut Server) -> Result<(), Stop> {
        let row = self.row()?;
        let (Some(item), Some(added_at)) = (row.held_item, row.held_added_at) else {
            return Ok(());
        };
        if !self.given.resumes || now() - added_at < RESUMED_AFTER {
            return Ok(());
        }
        let detail = format!("item_seq={item}");
        if self
            .given
            .receipts
            .has_event(self.id, RESUME_TRY, &detail)?
        {
            return Ok(());
        }
        self.change(|to, _| {
            to.owned()?;
            Ok(to.receipts.event(to.id, RESUME_TRY, &detail)?)
        })?;
        let began = Instant::now();
        let resumed = server.resume(self.id);
        self.note_call("resume", began, resumed.as_ref().map(|()| "ok"), None);
        let (kind, detail) = match &resumed {
            Ok(()) => (RESUME_OK, detail),
            Err(e) if is_other_writer(e) => (RESUME_REFUSED, format!("{detail} {}", Why::from(e))),
            Err(e) => (RESUME_ERROR, format!("{detail} {}", Why::from(e))),
        };
        Ok(self.given.receipts.event(self.id, kind, &detail)?)
    }
}
