//! Writes of what is only shown: when a mailbox was opened, and what nodes are doing. An answer
//! does not wait long for them, and goes without them while another process holds the ledger.

use crate::limits::SHOWN_WAIT;
use crate::log;
use std::fmt::Display;
use tabc_core::error::CoreError;
use tabc_core::ledger::{Place, Writer};

/// Makes one write; `what` names it in the log when the ledger stayed in use and nothing was
/// written. Every other failure is returned.
pub fn note(
    ledger: &Place,
    what: impl Display,
    write: impl FnOnce(&mut Writer) -> Result<(), CoreError>,
) -> Result<(), CoreError> {
    let written =
        Writer::open_waiting(ledger, SHOWN_WAIT).and_then(|mut writer| write(&mut writer));
    match written {
        Err(CoreError::LedgerBusy(_)) => {
            log::line(format_args!("not noted, the ledger is in use: {what}"));
            Ok(())
        }
        other => other,
    }
}
