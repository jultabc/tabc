//! A thread that is seen for the first time, and the texts that version 0.2.10 left in it.

use super::*;

impl Step<'_> {
    fn old_items(&mut self, server: &mut Server) -> Result<Vec<Item>, Stop> {
        let items = self.queue(server)?;
        let ours = self.given.receipts.old_submissions(self.id)?;
        let is_ours = |item: &Item| ours.contains(&item.id);
        Ok(items.into_iter().filter(is_ours).collect())
    }

    pub fn adopt(&mut self, server: &mut Server) -> Result<Word, Stop> {
        let ours = self.old_items(server)?;
        let mut rung = Highs::new();
        for told in self.given.receipts.told(self.id)? {
            let until = self.kept.rings.rang_until(&told.node);
            let until = until.map_err(|e| Stop::Broken(Trouble::with(RINGS)(e)))?;
            rung.insert(told.node, until);
        }
        self.change(|to, row| {
            for mut told in to.receipts.told(to.id)? {
                told.until = *rung.get(&told.node).unwrap_or(&told.until);
                to.receipts.save_told(to.id, &told)?;
            }
            match &ours[..] {
                [] => {
                    row.phase = Phase::Idle;
                    Ok(IDLE)
                }
                [one] => to.hold_old(row, one),
                _ => {
                    row.phase = Phase::Legacy;
                    Ok("legacy")
                }
            }
        })
    }

    /// Takes away one of several old texts, or goes on with the one that is left.
    pub fn clear_old(&mut self, server: &mut Server) -> Result<Word, Stop> {
        let ours = self.old_items(server)?;
        let [first, _, ..] = &ours[..] else {
            return self.change(|to, row| {
                row.refused = None;
                row.refused_at = None;
                match ours.first() {
                    Some(one) => to.hold_old(row, one),
                    None => {
                        row.phase = Phase::Idle;
                        Ok(IDLE)
                    }
                }
            });
        };
        let key = format!("{DELETION}:{}", first.id);
        if self.is_held_back(&key)? {
            return Ok(self.hold());
        }
        self.change(|to, _| to.owned())?;
        let Err(why) = self.delete_item(server, &first.id)? else {
            return Ok("legacy");
        };
        self.change(|to, row| to.refused(row, &key, DELETE_REFUSED, "", why, "legacy item"))?;
        Ok(REFUSED)
    }
}
