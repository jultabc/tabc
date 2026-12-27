//! What is done when our text is no longer where it was put, or it is not known whether it was.

use super::*;

impl Step<'_> {
    /// Finds out what came of a call that was not answered, and goes on from there.
    pub fn recover(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        let row = self.row()?;
        let items = self.queue(server)?;
        if matches!(row.phase, Phase::AddIntent | Phase::Unknown) {
            return self.recover_add(&row, &items, wanted, server);
        }
        if !is_in(&items, &row) {
            return self.look_in_turns(wanted, server);
        }
        match row.phase == Phase::DeleteIntent || wanted.body.is_none() {
            true => self.delete(server),
            false => self.update(wanted, server),
        }
    }

    fn recover_add(
        &mut self,
        row: &Thread,
        items: &[Item],
        wanted: &Wanted,
        server: &mut Server,
    ) -> Result<Word, Stop> {
        let client_id = row.intent_client_id.as_deref();
        let mut ours = items.iter().rev();
        if let Some(item) = ours.find(|item| Some(&*item.client_id) == client_id) {
            self.added(Some(&item.id))?;
            return Ok("queued");
        }
        if let Some(text) = self.find_turn(server, client_id, row.intent_added_at)? {
            self.added(None)?;
            return self.consumed(&text, wanted, server);
        }
        if row.phase == Phase::Unknown {
            self.quiet = Some("unknown_wait");
            return Ok(UNKNOWN);
        }
        self.change(|to, row| {
            row.phase = Phase::Unknown;
            let why = "add intent found neither in the queue nor in a turn";
            to.note_once(row, Phase::Unknown.word(), why)
        })?;
        self.is_to_look();
        Ok(UNKNOWN)
    }

    /// Goes on with a text that has left the queue: a turn has it, or it is gone.
    pub fn look_in_turns(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        if let Some(text) = self.find_held(server)? {
            return self.consumed(&text, wanted, server);
        }
        let floors = self.change(|to, row| {
            let versions = to.versions(row.held_item)?;
            let mut floors = Highs::new();
            for mut told in to.receipts.told(to.id)? {
                let floor = told.until.max(highest(&versions, &told));
                told.gone_floor = Some(floor);
                to.receipts.save_told(to.id, &told)?;
                floors.insert(told.node, floor);
            }
            row.phase = Phase::Gone;
            no_change(row);
            let item = row.held_item.unwrap_or(0);
            let why = format!("item {item} left the queue without a matching turn");
            to.note_once(row, Phase::Gone.word(), &why)?;
            Ok(floors)
        })?;
        let floors = floors.into_iter().filter(|(_, floor)| *floor > 0);
        self.ring(&floors.collect(), Outcome::Unknown)?;
        Ok(GONE)
    }

    fn find_held(&mut self, server: &mut Server) -> Result<Option<String>, Stop> {
        let row = self.row()?;
        self.find_turn(server, row.held_client_id.as_deref(), row.held_added_at)
    }

    /// Takes the text as a turn has it; notes how far each node was told by it, and goes on.
    fn consumed(&mut self, text: &str, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        self.change(|to, row| {
            let item = row.held_item.unwrap_or(0);
            let versions = to.versions(row.held_item)?;
            let tag = tag_of(text);
            let taken = versions
                .iter()
                .find(|one| tag == Some((item, one.version)) && one.text == text);
            for mut told in to.receipts.told(to.id)? {
                if !versions
                    .iter()
                    .any(|one| one.highs.contains_key(&told.node))
                {
                    continue;
                }
                match taken {
                    Some(one) if !told.counts(item, one.version) => continue,
                    Some(one) => told.until = *one.highs.get(&told.node).unwrap_or(&told.before),
                    None => told.until = told.until.max(highest(&versions, &told)),
                }
                to.receipts.save_told(to.id, &told)?;
            }
            if taken.is_none() {
                let detail = format!("item {item}");
                to.receipts.event(to.id, "EDITED_OUTSIDE", &detail)?;
            }
            to.retire(row, "consumed")
        })?;
        self.fence()?;
        self.act(wanted, server)
    }

    pub fn gone(&mut self, wanted: &Wanted, server: &mut Server) -> Result<Word, Stop> {
        if let Some(text) = self.find_held(server)? {
            return self.consumed(&text, wanted, server);
        }
        if wanted.body.is_none() {
            self.change(|to, row| {
                for mut told in to.receipts.told(to.id)? {
                    told.until = told.gone_floor.unwrap_or(told.until);
                    to.receipts.save_told(to.id, &told)?;
                }
                to.retire(row, "gone-cleared")
            })?;
            return Ok(IDLE);
        }
        if !self.is_new(wanted, |told| told.gone_floor.unwrap_or(0))? {
            return Ok(GONE);
        }
        if self.is_held_back(&wanted.key())? {
            return Ok(self.hold());
        }
        let items = self.queue(server)?;
        match items.iter().any(|item| item.client_id.starts_with(OURS)) {
            true => Ok(GONE),
            false => self.add(wanted, server),
        }
    }
}
