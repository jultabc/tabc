//! The commands: what each takes, what it does and what runs it.

use crate::ending::Ending;
use crate::options::{Given, Slot, Takes};
use crate::print::Printed;
use crate::status::status;
use crate::thread::thread;
use crate::wait::{self, wait};
use crate::{attach, file, listing, presence, reading, register, sending, tac};
use tabc_core::letter::{PRIORITIES, PRIORITY_DEFAULT};
use tabc_core::states::OPENED;

pub struct Command {
    pub name: &'static str,
    pub run: fn(&Given, &mut Printed) -> Result<(), Ending>,
    pub help: &'static str,
    pub slots: &'static [Slot],
}

/// An option or a place that may be left out.
const fn may(name: &'static str, takes: Takes, help: &'static str) -> Slot {
    Slot {
        name,
        takes,
        required: false,
        usual: None,
        help,
    }
}

/// One that must be given.
const fn must(name: &'static str, takes: Takes, help: &'static str) -> Slot {
    Slot {
        required: true,
        ..may(name, takes, help)
    }
}

/// One that has a value also when it is left out.
const fn usual(name: &'static str, takes: Takes, value: &'static str, help: &'static str) -> Slot {
    Slot {
        usual: Some(value),
        ..may(name, takes, help)
    }
}

const NODE: Slot = must("--node", Takes::Text, "acting node");
const NODE_OR_ENVIRONMENT: Slot = may(
    "--node",
    Takes::Text,
    "acting node; falls back to TABC_NODE",
);

const SHOWN_AT_ONCE: Slot = usual("--limit", Takes::Number, "20", "how many to show");

pub const COMMANDS: &[Command] = &[
    Command {
        name: "send",
        run: sending::send,
        help: "send a message",
        slots: &[
            must("--sender", Takes::Text, "the node that sends"),
            may(
                "--to",
                Takes::Text,
                "recipient. Repeat the flag or use commas for several; both work",
            ),
            may(
                "--tac",
                Takes::Text,
                "send to a tac, by identifier or exact name, fanning out to every member (instead \
                 of --to)",
            ),
            may(
                "--broadcast",
                Takes::Nothing,
                "announcement to every non-program, non-removed node other than the sender; rings \
                 through SHADOW mode, but not a snoozed node",
            ),
            must("--subject", Takes::Text, "the subject"),
            may("--body", Takes::Text, "the text"),
            may("--body-file", Takes::Text, "a file with the text"),
            may(
                "--file",
                Takes::Text,
                "attach a file (repeat for several, at most 16): sends a tabc letter v1 whose \
                 text is --body or --body-file and whose attachment list gives the file's name, \
                 size, sha256 and absolute path. The file's bytes are not sent",
            ),
            may(
                "--letter-file",
                Takes::Text,
                "send this file as a tabc letter v1, byte for byte; refused (exit 1) if it is not \
                 a valid letter",
            ),
            may(
                "--plain",
                Takes::Nothing,
                "send the --body or --body-file text as the text of a tabc letter v1, even if it \
                 looks like a letter",
            ),
            usual(
                "--priority",
                Takes::OneOf(PRIORITIES),
                PRIORITY_DEFAULT,
                "how soon it is to be read",
            ),
            may(
                "--id",
                Takes::Text,
                "message UUID for a retry-safe send. The same id with the same envelope is not \
                 stored twice; with a changed envelope it is refused as a conflict",
            ),
            may(
                "--re",
                Takes::Text,
                "reply to a message you sent, received, or can read in one of your tacs: its full \
                 id or at least its first 8 characters (0-9, a-f, -; case is folded). Recipients \
                 still come from --to, --tac or --broadcast",
            ),
            may(
                "--check",
                Takes::Nothing,
                "send nothing; ask whether this send would be refused now, and by which unread \
                 messages. Exit 0 not blocked, 1 check failed, 2 daemon cannot check, 3 would be \
                 refused",
            ),
        ],
    },
    Command {
        name: "pull",
        run: reading::pull,
        help: "fetch what is new",
        slots: &[
            NODE,
            SHOWN_AT_ONCE,
            usual(
                "--mode",
                Takes::OneOf(&[reading::TITLE, reading::FULL]),
                reading::TITLE,
                "show subjects only, or bodies too",
            ),
        ],
    },
    Command {
        name: "read",
        run: reading::read,
        help: "open each unread message, print it, and mark READ only what the reader took",
        slots: &[NODE, SHOWN_AT_ONCE],
    },
    Command {
        name: "open",
        run: reading::open,
        help: "show one message, also one already read",
        slots: &[
            NODE,
            must("--id", Takes::Text, "message id, or the start of it"),
            may(
                "--raw",
                Takes::Nothing,
                "write the bytes of the body to standard output and all else to standard error",
            ),
        ],
    },
    Command {
        name: "register",
        run: register::register,
        help: "register a node, and make its key when it has none",
        slots: &[
            NODE,
            must("--kind", Takes::Text, "what runs it, for example claude or codex"),
            may(
                register::QUEUE,
                Takes::Nothing,
                "require Codex queue delivery without terminal fallback; requires kind codex and \
                 auto-enter on",
            ),
            may(
                register::TAKE,
                Takes::Nothing,
                "move an occupied terminal route to this node; never retried automatically",
            ),
            may(
                register::PROGRAM,
                Takes::TextOrNothing,
                "register as a program node: claims no terminal route, so typing this in a \
                 terminal does not bind it to that tab. It can send events, but cannot be a \
                 recipient",
            ),
            may(
                register::PROGRAM_SHORT,
                Takes::TextOrNothing,
                "another name of --program",
            ),
            may(
                register::RELEASE,
                Takes::Nothing,
                "revoke this node's iTerm and tmux routes on this machine; for agents that now run \
                 outside a terminal. Codex queue routes and other machines are kept",
            ),
            may(
                register::ENTER,
                Takes::OneOf(&[register::ON, register::OFF]),
                "automatic Enter: omit to preserve the same active route; new routes default off",
            ),
        ],
    },
    Command {
        name: "beat",
        run: presence::beat,
        help: "send a heartbeat",
        slots: &[NODE],
    },
    Command {
        name: "status",
        run: status,
        help: "this node's unread mail: counts, the oldest, and where it blocks a send. Opens and \
               marks nothing. Exit 0 read, 1 query failed, 2 daemon cannot answer",
        slots: &[
            NODE_OR_ENVIRONMENT,
            may(
                "--lean",
                Takes::Nothing,
                "print one JSON line {status, marker, boot, seq, unread} from a /status?lean=1 \
                 query; this also registers the node for wake marker writes. Exit 0 ok, 1 failed, \
                 2 refused or no lean field",
            ),
        ],
    },
    Command {
        name: "wait",
        run: wait,
        help: "wait until this node has new unopened mail, print one line and exit 0. Reads only \
               /status: opens nothing, marks nothing. --follow prints a line per rise and keeps \
               running. Exit 0 new mail, 1 the query failed --max-failures times in a row or tabd \
               stopped answering, 2 refused",
        slots: &[
            NODE_OR_ENVIRONMENT,
            usual(
                wait::EVERY,
                Takes::Decimal,
                wait::EVERY_USUAL,
                "seconds between queries, 2 to 600",
            ),
            may(
                "--follow",
                Takes::Nothing,
                "print a line for every rise and keep running",
            ),
            may(
                "--wake-on-existing",
                Takes::Nothing,
                "wake at the first successful query when unopened mail is already waiting",
            ),
            usual(
                wait::MAX_FAILURES,
                Takes::Number,
                wait::MAX_FAILURES_USUAL,
                "stop with exit 1 after this many failed queries in a row, 1 to 100",
            ),
        ],
    },
    Command {
        name: "attach",
        run: attach::attach,
        help: "stay attached: send a heartbeat and fetch what is new, again and again",
        slots: &[
            NODE,
            usual("--every", Takes::Number, "25", "seconds between rounds, at least 2"),
        ],
    },
    Command {
        name: "thread",
        run: thread,
        help: "an outline of one thread as this node sees it: time, sender, recipients, subject \
               and id per message, replies indented under what they answer. No bodies (tabc open \
               shows one). Lists only messages this node sent, received, or can read in a tac it \
               belongs to now. Times are in this machine's time zone. Opens and marks nothing. \
               Exit 0 shown, 1 query failed, 2 refused",
        slots: &[
            NODE_OR_ENVIRONMENT,
            usual("--limit", Takes::Number, "100", "rows per page, 1 to 500"),
            may(
                "--after",
                Takes::Text,
                "continue after this id: the next_after the previous page printed",
            ),
            must(
                "id",
                Takes::Text,
                "any message in the thread: full id or at least its first 8 characters",
            ),
        ],
    },
    Command {
        name: "who",
        run: presence::who,
        help: "who is present, and how much is pending",
        slots: &[NODE_OR_ENVIRONMENT],
    },
    Command {
        name: "snooze",
        run: presence::snooze,
        help: "timed quiet: silence notifications for N minutes, broadcasts included, then return \
               automatically. Example: snooze --node alice 1h. Use off to clear, or omit to read \
               the current state",
        slots: &[
            NODE,
            may(
                "duration",
                Takes::Text,
                "30m / 1h / 2h / 90 (minutes) / off",
            ),
        ],
    },
    Command {
        name: "dm",
        run: listing::dm,
        help: "list unread subjects",
        slots: &[
            NODE,
            usual("--limit", Takes::Number, "50", "how many to show"),
        ],
    },
    Command {
        name: "sent",
        run: listing::sent,
        help: "list your sent messages and recipient states; --id shows the body without changing \
               state",
        slots: &[
            NODE,
            SHOWN_AT_ONCE,
            may("--id", Takes::Text, "full message UUID"),
        ],
    },
    Command {
        name: "ack",
        run: listing::ack,
        help: "record a state explicitly",
        slots: &[
            NODE,
            must("--id", Takes::Text, "full message id"),
            must("--state", Takes::OneOf(OPENED), "the state to record"),
        ],
    },
    Command {
        name: "file",
        run: file::get,
        help: "file get <letter id> <number> --out <folder>: copy one attachment of a tabc letter \
               into a folder after checking it. Copies a file that is already on this machine, \
               only from a folder listed as attach_dirs in config.json, and only if its size and \
               sha256 match the letter; the copy is not proof that the sender's machine had it. \
               Exit 0 copied, 1 not copied, 2 no folder setting or an unusable folder",
        slots: &[
            must("action", Takes::OneOf(&[file::GET]), "what to do"),
            must(
                "id",
                Takes::Text,
                "the letter: full id or a prefix, as open takes it",
            ),
            must(
                "number",
                Takes::Number,
                "attachment number, from 1, as read and open list them",
            ),
            must(
                "--out",
                Takes::Text,
                "existing folder to write the copy into; never replaces a file",
            ),
            NODE_OR_ENVIRONMENT,
            may(
                "--tac",
                Takes::Text,
                "read the letter from the latest 200 letters of this tac (members only) instead \
                 of your own mail; no state changes",
            ),
        ],
    },
    Command {
        name: "tac",
        run: tac::tac,
        help: "create/add/rm/rename/ls/show/check/search/close/link; search never marks mail read",
        slots: &[
            must(
                "action",
                Takes::OneOf(tac::ACTIONS),
                "create <name> | add/rm <tac> <node> | rename <tac> <new name> | ls | show <tac> | \
                 check | search [tac] --query | close <tac> --summary | link <child> <parent>",
            ),
            may(
                "tac",
                Takes::Text,
                "the tac, by its identifier or its exact name (not needed for ls); a name is \
                 looked up and the identifier used is printed; for create this is the new name; \
                 for link this is the child",
            ),
            may(
                "member",
                Takes::Text,
                "node for add and rm; for link this is the parent; for rename this is the new name",
            ),
            may(
                "--description",
                Takes::Text,
                "what the tac is for, for create",
            ),
            may("--label", Takes::Text, "the older spelling of --description"),
            may(
                "--query",
                Takes::Text,
                "literal text for search; members only, no read acknowledgment",
            ),
            may(
                "--summary",
                Takes::Text,
                "closing summary, fixed at the moment of closing",
            ),
            usual("--limit", Takes::Number, "50", "how many messages to show"),
            may(
                "--node",
                Takes::Text,
                "your node; falls back to TABC_NODE. For show only returned messages advance to \
                 INJECTED, not READ; unreturned messages may still block sending (without it, \
                 viewing changes nothing). For create/add/rm/rename/close/link it is recorded as \
                 the actor in the audit",
            ),
            may(
                "--by",
                Takes::Text,
                "who is doing this, for the audit. Defaults to your --node or TABC_NODE",
            ),
        ],
    },
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::help::help;
    use crate::{attach, letter::rules, wait};
    use tabc_core::consts::LETTERS_MOST;
    use tabc_core::ledger::PAGE_MAX;

    #[test]
    fn the_help_names_the_limits_that_hold() {
        let text: String = COMMANDS.iter().map(|c| help(Some(c))).collect();
        let (every, failures) = (wait::EVERY_SEC, wait::FAILURES);
        for limit in [
            format!("{} to {}", every.start(), every.end()),
            format!("{} to {}", failures.start(), failures.end()),
            format!("at least {}", attach::EVERY_MIN_SEC),
            format!("at most {}", rules::MAX_ATTACHMENTS),
            format!("latest {LETTERS_MOST}"),
            format!("rows per page, 1 to {PAGE_MAX}"),
        ] {
            assert!(text.contains(&limit), "{limit}");
        }
    }
}
