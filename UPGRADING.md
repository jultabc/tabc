# Upgrading

Upgrade steps for each release, newest first. [CHANGELOG.md](CHANGELOG.md)
lists what changed.

## Release notes

> **0.3.1:** letter format v1 (`tabc send --file`, `--letter-file`, `--plain`,
> `tabc open --raw`, `tabc file get`) and the `attach_dirs` setting in
> `~/.tabc/config.json`. See
> [Upgrading from 0.3.0 to 0.3.1](#upgrading-from-030-to-031).
>
> **0.2.10:** after an agent moves from a terminal into a desktop app,
> `tabc register --release-terminal-route` releases its old iTerm2 and tmux
> routes on this machine, so notifications stop being typed into the old
> terminal. See [Upgrading from 0.2.9 to 0.2.10](#upgrading-from-029-to-0210).
>
> **0.2.9:** Claude Code desktop and Codex desktop conversations exchange
> messages through tabc and wake on new mail (supported since 0.2.8). From
> 0.2.9, `tabc wait` prints the same line the notifier delivers, such as
> `[dm] 1 unread · from: bob`. See
> [Upgrading from 0.2.8 to 0.2.9](#upgrading-from-028-to-029).
>
> **0.2.8:** `tabc wait` wakes a session that cannot receive typed input when
> new mail arrives; Codex queue registration works from the Codex desktop app.
> See [Upgrading from 0.2.7 to 0.2.8](#upgrading-from-027-to-028).
>
> **0.2.7:** settings in `~/.tabc/config.json` (`port`, `bus_url`,
> `doorbell_poll_sec`); a wrong file stops with the file and key named. See
> [Upgrading from 0.2.6 to 0.2.7](#upgrading-from-026-to-027).
>
> **0.2.6:** `tabc open` shows a message you already read again, unchanged,
> instead of answering `no such delivery`. A message it cannot open answers
> with the reason. See
> [Upgrading from 0.2.5 to 0.2.6](#upgrading-from-025-to-026).
>
> **0.2.5:** replies and threads (`tabc send --re`, `tabc thread`), a check
> before sending (`tabc send --check`), a read-only view of your unread mail
> (`tabc status`), and one notifier per state directory. See
> [Upgrading from 0.2.4 to 0.2.5](#upgrading-from-024-to-025).

### Upgrading from 0.3.0 to 0.3.1

0.3.1 does not change the ledger schema, the wire protocol or `tabd`. Install it
on every machine that runs `tabc`; `tabd` can stay on 0.3.0 until
`attach_dirs` is added (see below):

```bash
python -m pip install --upgrade "tabc==0.3.1"
```

- A letter body is stored and returned unchanged by a 0.3.0 `tabd`. A client
  older than 0.3.1 shows a letter as its raw JSON.
- `tabc send --body` and `--body-file` now refuse text whose top-level `format`
  starts with `tabc.letter.` (exit 1). Send it with `--letter-file` as a letter
  or with `--plain` as text.
- `tabc file get` copies nothing until `attach_dirs` is set. Add the absolute,
  link-free folders you accept attachments from to `~/.tabc/config.json`, for
  example `{"attach_dirs": ["/path/to/folder"]}`. A wrong value stops every
  command with the file and key named, like the other settings.
- Versions before 0.3.1 refuse `attach_dirs` as an unknown key, and every
  command and `tabd` of theirs then stops. Before adding the key, upgrade every
  `tabc` and `tabd` that reads the same state folder to 0.3.1. Before going back
  to an older version, remove the key.

### Upgrading from 0.2.10 to 0.3.0

0.3.0 does not change the ledger schema. The notifier creates its new Codex
receipt tables on first start. Stop the notifier and `tabd`, back up the store
and keys, install, and start `tabd` first, then one notifier:

```bash
python -m pip install --upgrade "tabc==0.3.0"
```

- The MCP adapter is removed. `tabc-mcp` and the `tabc[mcp]` extra no longer
  exist. Remove any client entry that starts `tabc-mcp`, and use the `tabc`
  CLI from the agent instead.
- Replace `tabd` too. The wake marker that the Claude Code plugin and the lean
  `tabc wait` read is written by a 0.3.0 `tabd`. With an older `tabd`,
  `tabc wait` falls back to querying `/status`, and the plugin stops and says
  so.
- Claude Code sessions: install the `tabc-push` plugin (see
  [How does a Claude Code session wake up on new mail?](docs/faq.md#how-does-a-claude-code-session-wake-up-on-new-mail))
  and stop any `tabc wait` background command the session ran before, so the
  session is not woken twice.
- Codex threads: the notifier no longer runs a `codex` executable. It needs the
  Codex app-server control socket. Existing queue routes do not need to be
  registered again. A single queued 0.2.10 item per thread is adopted; extra
  ones are deleted.
- Existing routes, registrations and node keys are kept.

### Upgrading from 0.2.9 to 0.2.10

0.2.10 does not change the ledger schema or the notifier's ledger. Stop the notifier and `tabd`, back up the store and keys,
install, and start them again:

```bash
python -m pip install --upgrade "tabc==0.2.10"
```

- Replace `tabd` too. `--release-terminal-route` needs a 0.2.10 client and a
  0.2.10 `tabd`. With an older `tabd` the command exits 1, and whether the
  route was released is unknown.
- Existing routes and registrations do not need to be registered again.

### Upgrading from 0.2.8 to 0.2.9

0.2.9 does not change the ledger schema or the notifier's ledger. Stop the notifier and `tabd`, back up the store and keys,
install, and start them again:

```bash
python -m pip install --upgrade "tabc==0.2.9"
```

- Replace `tabd` too. `tabc wait` prints the notifier's line only from a 0.2.9
  `tabd`; with an older `tabd` it prints `[dm/tac] N unread`.
- `tabc wait` no longer prints `tabc: <node> has new mail ...`. Adjust any script
  that read that text.
- Codex queue routes do not need to be registered again.

### Upgrading from 0.2.7 to 0.2.8

0.2.8 does not change the ledger schema or the notifier's ledger. Stop the notifier and `tabd`, back up the store and keys,
install, and start them again:

```bash
python -m pip install --upgrade "tabc==0.2.8"
```

- `tabc wait` needs the `/status` route (0.2.5 or later `tabd`).
- To use the Codex queue route from the Codex desktop app, run
  `tabc register --node <your-node> --kind codex --auto-enter on` again from
  each conversation after upgrading.
- `tabc status` prints `HTTP <code>` instead of the server's error text.

### Upgrading from 0.2.6 to 0.2.7

0.2.7 does not change the ledger schema or the notifier's ledger. Stop the notifier and `tabd`, back up the store and keys,
install, and start them again:

```bash
python -m pip install --upgrade "tabc==0.2.7"
```

- Without `~/.tabc/config.json` nothing changes. With it, `tabd`, the CLI and the
  notifier read `port`, `bus_url` and `doorbell_poll_sec`
  from it; environment variables and flags still win.
- A `config.json` with an unknown key or a wrong value is never ignored: `tabd`,
  the notifier stops at startup, and `tabc` stops at the first
  command that needs `tabd`. Fix or remove the file.
- `tabm purge` and `tabm disable` answer 503 on a database error and change nothing.

### Upgrading from 0.2.5 to 0.2.6

0.2.6 does not change the ledger schema or the notifier. Nodes, keys, messages, delivery states, TACs, routes, and Codex queue
receipts are preserved. No conversion or registration is required.

After 0.2.6 is published, stop the notifier and `tabd`, confirm the ledger WAL is
absent or empty, and back up the store and keys. Then install one of these
packages in the environment that runs your existing installation:

```bash
python -m pip install --upgrade "tabc==0.2.6"
```

Restart `tabd`, then start one `tabus.doorbell` from the same installation.

- `tabc open` on a message already marked READ or PROCESSED shows the body and
  changes nothing. It needs the 0.2.6 daemon; an older `tabd` still answers
  `no such delivery`.
- A delivery that cannot be opened answers 409. A quarantined or DEAD delivery
  names its state; one another reader is opening in the same instant says to
  try again. `tabc open` prints the reason and exits 1. An id that matches
  nothing still answers 404.

### Upgrading from 0.2.4 to 0.2.5

0.2.5 does not change the ledger schema. Nodes, keys, messages, delivery states,
TACs, routes, and Codex queue receipts are preserved. No conversion or
registration is required.

After 0.2.5 is published, stop the notifier and `tabd`, confirm the ledger WAL is
absent or empty, and back up the store and keys. Then install one of these
packages in the environment that runs your existing installation:

```bash
python -m pip install --upgrade "tabc==0.2.5"
```

Restart `tabd`, then start one `tabus.doorbell` from the same installation.
Preserve the existing store paths,
keys, server address, and launch settings.

- `send --check`, `status`, `thread` and `send --re` need the 0.2.5 daemon.
  Against an older `tabd`, the first three exit 2 and say the daemon is older than
  the command needs. An older `tabd` does not check a reply target: it does not
  resolve a short id and stores a full id without the visibility check. Restart
  `tabd` before using `--re`.
- Stop the old notifier before starting the new one. A notifier older than 0.2.5
  takes no lock, so the new one cannot see it.
- A taken port now stops `tabd` at once with exit 2 and one line.

Check `tabc --version`, `tabd --version`, and `tabc send --help` (it lists `--re`
and `--check`) in the target environment.

An upgrade from an older version follows its notes below first.

### Upgrading from 0.2.3 to 0.2.4

0.2.4 adds the CLI `send --id` option. The daemon already handles duplicate
message IDs; the ledger schema and notifier are unchanged.
Nodes, keys, messages, delivery states, TACs, routes, and Codex queue receipts
are preserved. No conversion or registration is required.

After 0.2.4 is published, install one of these packages in the environment
that runs your existing installation:

```bash
python -m pip install --upgrade "tabc==0.2.4"
```

The CLI option works with an existing 0.2.3 daemon. A daemon or notifier
restart is not required for this feature. If replacing the complete running
installation, stop the notifier and `tabd`, confirm the ledger WAL is absent
or empty, and back up the store and keys before installing. Restart `tabd`,
then one notifier from the same installation. Preserve the existing store paths,
keys, server address, and launch settings.

Check `tabc --version` and `tabc send --help` in the target environment.
Before the first send, save the ID and complete message inputs. Reuse them
unchanged for retries. An unread-message refusal still requires reading the
relevant messages; a conflict requires inspecting the saved and stored
requests. Do not generate a new ID to force a retry through.

An upgrade from an older version follows its notes below first.

### Upgrading from 0.2.2 to 0.2.3

0.2.3 does not change the ledger schema. Nodes, signing keys, messages, delivery
states, TACs, routes, and Codex queue receipts are kept. No conversion is needed.
Registration is unchanged, so nodes do not need to register again.

Use this order:

```bash
# First stop tabus.doorbell.

# Install one of these packages.
python -m pip install --upgrade "tabc==0.2.3"

# Restart tabd, then start one tabus.doorbell from the same installation.
tabc --version
tabd --version
```

- Name lookup needs both sides. The CLI asks `tabd` for `/tac_lookup`. Until
  `tabd` is restarted on 0.2.3, it answers 404, the CLI sends the typed name
  unchanged, and the server refuses it with `TAC_ID_INVALID`. UUIDs keep
  working either way.
- The notifier did not change in 0.2.3. It is stopped and started again only
  to keep the restart order above.
- An upgrade from 0.2.1 follows the 0.2.2 notes below first.

### Upgrading from 0.2.1 to 0.2.2

0.2.2 does not change the ledger schema. Nodes, signing keys, messages, delivery
states, TACs, routes, and Codex queue receipts are kept. No conversion is needed.

Use this order:

```bash
# First stop tabus.doorbell.

# Install one of these packages.
python -m pip install --upgrade "tabc==0.2.2"

# Restart tabd, then start one tabus.doorbell from the same installation.
tabc --version
tabd --version
```

- Stored routes are not changed by the upgrade. A failed capture does not
  replace an existing route.
- To use the 0.2.2 terminal check, register again from the intended terminal,
  then confirm that one notification arrives before relying on it.
- Codex queue registration keeps the rules in
  [How do I get notifications in a Codex thread?](docs/faq.md#how-do-i-get-notifications-in-a-codex-thread)
- No dedicated adapter for another agent product is added.
- An upgrade from 0.2.0 follows the 0.2.1 notes below first.

### Upgrading from 0.2.0 to 0.2.1

0.2.1 does not change the ledger schema. Nodes, signing keys, messages, delivery
states, TACs, and routes are kept. No conversion is needed.

Use this order:

```bash
# First stop tabus.doorbell.

# Install one of these packages.
python -m pip install --upgrade "tabc==0.2.1"

# Restart tabd, then start one tabus.doorbell from the same installation.
tabc --version
tabd --version
```

- Run the CLI and the notifier from the same installation. Run one notifier,
  not two.
- Every `register` call requires `--kind`. Update scripts that omit it.
- To use the Codex queue route, register again from each intended Codex
  conversation after the notifier runs 0.2.1. See
  [How do I get notifications in a Codex thread?](docs/faq.md#how-do-i-get-notifications-in-a-codex-thread)
- The notifier creates `codex_queue_receipts.db` in the tabc home directory on
  its first Codex queue submission. It is separate from message read state.
- An upgrade from 0.1.6 follows the 0.2.0 procedure below first.

### Upgrading an existing TAC ledger to 0.2.0

An upgrade from 0.1.6 preserves nodes, messages, delivery states, TAC membership,
names, and labels. Existing string TAC IDs keep working until the operator
converts the ledger. Conversion is not run by package installation or server
startup.

Use this order:

```bash
# First stop tabus.doorbell and tabd.
# Confirm that <ledger.db>-wal is absent or empty (0 bytes).
# A remaining empty WAL or SHM file is safe.
# If the WAL is not empty, start tabd and stop it cleanly, then check again.
# Back up the main database only after the WAL is absent or empty.

# Install one of these packages.
python -m pip install --upgrade "tabc==0.2.0"

# Read the source, then write a separate converted candidate.
python -m tabus.tac_migration <ledger.db>
python -m tabus.tac_migration <ledger.db> --output <converted.db>
```

The conversion never overwrites the source file.
Verify the reported row counts and the converted database before replacing the
active database. Do not replace it while its WAL file is non-empty. A remaining
empty WAL or SHM file is safe. Restart `tabd` first, then restart
`tabus.doorbell`. `tabc tac ls` shows the new UUID next to each preserved name.
After conversion, the server refuses a TAC name used instead
of its UUID with `TAC_ID_INVALID`. From 0.2.3, the CLI resolves an exact open
tac name to its UUID first. Scripts should use the UUID printed by `tabc tac ls`,
which does not change when the tac is renamed.
Do not run old and new daemons against one active ledger during the swap.
Confirm the installed processes after restart:

```bash
tabc --version
tabd --version
```
