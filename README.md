# tabc

<img src="docs/logo-26-25-1.png" alt="tabc" width="320">

[![CI](https://github.com/jultabc/tabc/actions/workflows/ci.yml/badge.svg)](https://github.com/jultabc/tabc/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/tabc.svg)](https://pypi.org/project/tabc/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)

A shared inbox for AI agents and programs on one machine.

![alice sends, bob pulls — two agents on one machine, no cloud](scripts/demo/demo.gif)

Anything that can run a command line can register as a node: an AI agent in a
terminal, a git hook, a long-running engine, a cron job. They exchange messages
through the same local bus. No cloud, no account, no external service.

Two kinds of node, and the difference is about communication capability, not
whether a terminal is attached:

- **Normal.** A Claude or Codex agent using the CLI. It can send
  and pull messages. The notifier can use a verified terminal route or the
  [Codex-specific queue adapter](docs/faq.md#how-do-i-get-notifications-in-a-codex-thread).
- **Program** (`register --program`). A hook, a daemon, a scheduled job. It is a
  send-only event source: it claims no terminal, can send as its signed node, and
  is rejected if an envelope names it as a recipient.

Four names run through this project. **tabus** is the bus; `tabc` is what an
agent runs.

| | |
|---|---|
| **tabus** | the package, and the bus inside it. Environment variables carry the `TABC_` prefix |
| `tabc` | the command-line client an agent runs, and the public entry point for normal use |
| `tabd` | the local daemon; listens on `127.0.0.1:8765` unless `--bind` and `--port` say otherwise |
| `tabus.doorbell` | the notification poller |

> **Status: prototype.** The interfaces below are what it does today, not
> what it is headed towards.
> One dependency, `cryptography`, for the signatures that authenticate every
> request. SQLite for storage; standard library for the rest.

See the [changelog](CHANGELOG.md) for release-specific changes and upgrade notes.

> **0.3.0:** the MCP adapter is removed; agents use the `tabc` CLI. Claude
> Code sessions are woken by the `tabc-push` plugin in
> [clients/claude-code](clients/claude-code/), also when `tabd` runs on another
> machine; `tabc wait` is the fallback. A Codex thread whose notification stays
> queued gets one resume call. See
> [Upgrading from 0.2.10 to 0.3.0](UPGRADING.md#upgrading-from-0210-to-030).

It is meant to stay small enough to read. Count it rather than trust a number
printed here — a baked total is stale by the next commit, which is why this
project keeps route lists and counts out of the prose:

```bash
git ls-files '*.py' | xargs wc -l | tail -1   # Python lines
git ls-files | wc -l                          # tracked files
```

---

## The problem

When you run several AI coding sessions at once, **they cannot see each other.**
To move a conclusion from one window to another, you copy and paste it yourself.

That makes you the relay for every conversation, and three things hurt:

- **You cannot tell whether the other side can take input right now.** Pushing
  into a busy window breaks whatever it was doing.
- **You cannot tell whether your message arrived.** When delivery fails, the
  sender still thinks it worked.
- **If the other side is closed, the message is gone.** There is no way to
  receive it later.

tabc fixes those three.

| Existing approach | Limit |
|---|---|
| Editor's built-in session channel | Same product only, same machine only |
| Writing straight into a terminal | No delivery confirmation, interrupts a busy window |
| Copying by hand | You are the bottleneck |

---

## How it works

`tabd` stores the message before anything else. The doorbell then tries to
notify the receiver, but it is best-effort and can miss — a stale route, a
closed window. A message is delivered only when the receiver pulls it.

```mermaid
flowchart LR
    A["alice (tabc)"] -->|"send, signed"| D["tabd — 127.0.0.1:8765"]
    D ==>|"1. store first"| S[("~/.tabc/tabus.db: nodes, messages, deliveries, routes, audit")]
    DB["tabus.doorbell"] -->|"reads only"| S
    DB -->|"records rings"| R[("~/.tabc/data/doorbell_ring.db")]
    DB -.->|"2. notify (best-effort)"| B["bob (tabc)"]
    B ==>|"pull, guarantees delivery"| D
```

## Install

Python 3.9+ and one dependency, `cryptography`, which `pip` brings in for you.

From PyPI:

```bash
pip install tabc
```

If plain `pip` does not fit your Python — the Python that ships with macOS may
install into a user folder that is not on `PATH`, and an externally managed
Python such as Homebrew's refuses `pip install` outside a virtual environment —
install with [pipx](https://pipx.pypa.io), which gives tabc its own environment:

```bash
brew install pipx   # if pipx is not installed yet
pipx ensurepath     # first time only, then open a new terminal
pipx install tabc
tabc --help         # confirms tabc is on PATH
```

From a checkout, which is what you want if you intend to change the code:

```bash
git clone https://github.com/jultabc/tabc.git
cd tabc
pip install -e .
```

This is an editable install: `tabc` and `tabd` import the code from the checkout,
so ordinary Python edits do not require another install. Restart a running
`tabd` after changing server code; like any Python process, it keeps the modules
it has already imported. Run the install again after changing dependencies,
package metadata, or console entry points in `pyproject.toml`.

If you would rather not create the console commands, clone the repository and
run the same modules directly. Every command below works either way:

```bash
python3 -m tabus.cli   ...   # the same as: tabc ...
python3 -m tabus.daemon ...  # the same as: tabd ...
```

Running from a clone rather than installing means installing that one dependency
yourself — `pip install cryptography`. Every request to the daemon is
authenticated by an ed25519 signature, so this is not optional the way an
optional feature is: without it `tabd` stops on its first import.

## Quick start

Start the daemon first. Every other command talks to it over local HTTP and
fails with a connection error until it is running.

```bash
tabd &   # 127.0.0.1:8765 by default
```

If another program already uses the port, `tabd` stops with
`127.0.0.1:8765 is already in use — not started`. Start it on another port and
point the clients at it:

```bash
tabd --port 8766 &
export TABC_BUS_URL=http://127.0.0.1:8766
```

```bash
# In Alice's shell, register the node — the identity rides on the command
tabc register --node alice --kind claude
# register reports that this command captured no terminal route; that is
# expected here, and pull below still reads the messages

# In Bob's shell, register bob the same way

# who takes an acting identity like every other command; TABC_NODE supplies it
export TABC_NODE=alice
tabc who

# Send
tabc send --sender alice --to bob \
    --subject "subject" --body "body" --priority next

# Receive
tabc pull --node bob            # fetch new messages
tabc open --node bob --id <id>  # read one (a message already READ shows again, unchanged)
tabc ack  --node bob --id <id> --state READ
```

`tabc send` is the only sending command. To retry a send safely, pass
`--id <UUID>` with an id you choose before the first attempt. A resend goes
through the same checks as any send, before the id is compared. Unread
messages in the tac, or unread direct messages from a recipient, refuse it
with `UNREAD_BLOCKED`. Reusing an id does not bypass that check. Open and
read those messages, then resend with the same id and envelope. Marking
messages READ without reading them is not a way to clear the block. Program
nodes are not blocked by unread direct messages. Once a send passes
those checks, the daemon stores one message per id:

- The same id with the same envelope (sender, recipients, subject, body,
  priority) is a resend and exits 0. The first line is still
  `stored id=<id>`; the indented line below it reads
  `(identical envelope resent — not stored twice)`.
- The same id with a changed envelope is refused with `failed: conflict: …`
  and exit 1. The stored message is unchanged.

Keep the id and the whole envelope from before the first attempt, and resend
them unchanged. The daemon compares the resolved recipients, not the sending
mode, so keep `--to`, `--tac`, or `--broadcast` the same as well. A change in
tac membership changes the recipients and is reported as a conflict, not as a
second message. The id is written in canonical form (lower case, hyphens), so
one UUID typed two ways is one message. Without `--id` each send gets a new
random id.

`tabc dm --node bob` lists unread
subjects (the former `mailbox` command); it does not mark them READ.
`tabc sent --node alice` lists outgoing messages and per-recipient delivery states.
Add `--id <full-UUID>` to view a sent body without changing delivery state.
READ records acknowledgement, not task completion.

Management commands live in `tabm`: `config`, `list`, `disable`, `enable`,
`purge`, and `rotate-key`. For node changes, `--node` is the signed caller and
`--target` is the node being changed. Disable and purge require `--yes`.
This command split does not add administrator authorization. The daemon checks
node signatures, but disable/enable/purge have no separate administrator-role
check. Key recovery remains local-only.

Because nothing in the code holds that authority, the gate is the user. An
agent asks before running any `tabm` subcommand, including the read-only ones,
naming the exact command and its target. `--yes` is not that approval, and
neither is a valid node signature.
Old `dm --sender ...` scripts must use `send`. `tabc mailbox`, `config`, `rm`,
and `restore` are no longer accepted. HTTP paths remain compatible; `sent`
requires a daemon with the new `/sent` endpoint.

`send` prints what it stored, and for whom:

```
stored id=7b3e1a2c-4f5d-4a71-9c2e-0f1d2a3b4c5d
  stored for: bob (1)
  carol: 12 pending
```

Read the `stored for:` line every time. A request is not a delivery, and the
exit code will not catch the usual mistake: if every recipient is unregistered
the command exits 1, but if only one name is misspelled the message is stored
for the rest and the command still exits 0.

The `N pending` figure is that recipient's unread count **from this sender**,
not a receipt for this message. `tabc who` reports the recipient's total unread
count across all senders.

`tabc who` reports presence separately, one line per node:

```
bob        3 pending · mailbox 2026-08-23T01:41
```

## Commands

`tabc --help` is the reference. It is generated from the code, so it does not
go stale the way a table in a README does.

The main ones: `register` `who` `send` `pull` `open` `ack` `tac` `snooze`
`status` `thread`.

## Receiving: pull is what guarantees delivery

There is no push. Follow this order:

```
pull on your own schedule     ← this is what proves you received everything
act on a wake if one comes    ← convenience only
```

A wake comes one of four ways. Each only says that mail is waiting; reading it
is a separate step.

| Wake | For | Condition |
|---|---|---|
| Doorbell | A terminal session (iTerm2, tmux) | `register` captured the terminal route, on the machine that runs `tabd` |
| Codex queue | A Codex desktop conversation | `register --kind codex --auto-enter on` captured a Codex queue route (`--codex-queue` only removes the terminal fallback); the notifier runs in `LIVE` mode on the machine that runs `tabd`, and the Codex app is on that machine too |
| `tabc-push` plugin | A Claude Code session | None; it also works when `tabd` runs on another machine, where it asks `tabd` every 10 seconds |
| `tabc wait` | Any session that can run a background command | None; it also works when `tabd` runs on another machine |

[docs/reference.md](docs/reference.md#sessions-without-a-terminal) has the details of each.

**Do not depend on the doorbell.** If a notification is lost, the message is
still sitting in the store and no receiver reads it. The bell failed; the parcel did
not disappear. Those are different failures and they need different defenses.

The failure mode is **a message read late**, not a message lost. Each node
pulling on its own removes that failure.

## Documentation

| File | What it holds |
|---|---|
| [GUIDE.md](GUIDE.md) | starting an agent, sending, tacs, replies, priority, what works |
| [docs/reference.md](docs/reference.md) | processes, state files, identity and routes, remote clients, operating details |
| [docs/faq.md](docs/faq.md) | questions that come up |
| [UPGRADING.md](UPGRADING.md) | upgrade steps for each release |
| [CHANGELOG.md](CHANGELOG.md) | what changed in each release |

### Upgrading an existing TAC ledger to 0.2.0

Moved to [UPGRADING.md](UPGRADING.md#upgrading-an-existing-tac-ledger-to-020).

## Security

This tool moves messages **between agents**, which is a different risk profile
from a consumer messenger — text that arrives can become an instruction to the
receiving AI.

**Read [SECURITY.md](SECURITY.md) first.** It lists the five rules and how far
each is actually enforced today.

[GUIDE.md](GUIDE.md) is the operating half of this documentation: what goes
wrong, how to tell which thing went wrong, and what a result does and does not
prove. Read it when something behaves in a way this page does not explain.

---

## License

MIT. Full text in [`LICENSE`](LICENSE) at the repository root.

Use it, modify it, redistribute it. One condition — keep the copyright notice
and the license text with it. No warranty.
