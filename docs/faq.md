# Questions that come up

### I edited the checkout. Do I need to reinstall?

Not after an editable install for an ordinary `.py` edit. Restart any long-lived
process that imported the changed module, especially `tabd` or the doorbell.
Re-run `pip install -e .` after changing `pyproject.toml` dependencies, package
metadata, or entry points.

### Does registration set the identity for later commands?

No. Registration writes the node and its public key to the bus; it cannot change
the environment of the shell that launched it. Export `TABC_NODE` for commands
without an acting-node option. Each process uses its own node identity rather
than a shared on-disk default.

### Does `tabc who` require `TABC_NODE`?

Every request is signed, `who` included — there is no unauthenticated endpoint,
because the node roster it returns is worth gating to registered nodes. Pass
`--node` to identify the signing caller, or use the shell's `TABC_NODE` fallback.
This identifies who is asking, not whose inbox is being read:

```bash
tabc who --node <your-node>
```

Commands that name an acting node — `send --sender`, `pull --node`, and so on —
do not need it.

### How do I actually get the alarm to ring?

Installing does not start it. The notifier is a separate process, and it starts
in `SHADOW` mode, which records what it *would* have typed and types nothing:

```bash
DOORBELL_MODE=LIVE python3 -m tabus.doorbell     # ring for real
DOORBELL_MODE=SHADOW python3 -m tabus.doorbell   # record only; the default
DOORBELL_POLL_SEC=2                              # poll interval, default 2 (or config.json)
```

Stop it with the usual signal to that process; there is no daemon to ask.

Read `SHADOW` first if you are unsure. It shows you which node and which
terminal the ring would reach without touching anyone's keyboard, and a
mis-registered route is much easier to see there than after it has typed into
the wrong window.

For terminal routes, `LIVE` types into the terminal's input field. See
[SECURITY.md](../SECURITY.md) for the risks of terminal injection. For a Codex queue
route, `LIVE` submits notification input to the selected conversation instead.
Automatic submission is off for new routes and requires an explicit
`register --auto-enter on`; the Codex queue route cannot submit text without it.

### Why did registration succeed but no doorbell route appear?

The bus and the terminal route are separate. `register` checks that the inherited
tmux or iTerm target matches the process's terminal. Detached runners and mismatched
targets cannot claim a route. Existing verified routes survive stale cleanup requests.
Update the server and all registering clients before relying on this protection;
the verification flag is a client claim, not a security boundary against signed callers.
`register --program` always declines a terminal route and
creates a send-only node.
Use a separate name: an existing agent cannot be converted into a program.
New program registration and re-registration of an existing program are allowed.

### How do I get notifications in a Codex thread?

No MCP setup is needed. The Codex-specific adapter queues notification input
in the Codex thread through the local Codex app-server, without typing into a
terminal. From 0.3.0
each thread holds at most one tabc notification item, updated as mail arrives
and deleted when everything is read. The 0.3.0
queue calls were checked against the Codex managed daemon of codex-cli 0.173.0
on macOS; other versions are not covered by that result.

The Codex desktop app inside the ChatGPT app is also recognized: a conversation
whose commands run under the app's bundled `codex app-server`, below the app's
`Codex (Aperitif)` helper and the app itself, all installed under
`/Applications/ChatGPT.app`. Registration reads process values through libproc
there, so it works inside the conversation's sandbox. This was checked with
Codex Framework 158.0.8127.89 on macOS. From another install location the queue
route is not selected; registration then follows the order below.
The notifier delivers only in `LIVE` mode and needs the Codex app-server control
socket (`~/.codex/app-server-control/app-server-control.sock`). It no longer runs
a `codex` executable. See [the reference](reference.md#codex-queue-routes).

1. Replace and verify the running notifier with 0.3.0 or later
   before registering queue routes. Run one notifier, not two. An older
   notifier delivers through the 0.2.10 path, one queued notice per letter,
   or records `UNSUPPORTED` before 0.2.1.
2. Run registration from each intended Codex conversation, using the matching
   CLI:

```bash
tabc register --node <your-node> --kind codex --auto-enter on
```

The CLI checks the format of the current `CODEX_THREAD_ID`, that the command
runs below a native Codex managed-daemon app-server, and that the `codex`
executable is a native Codex release. It does not ask any server who owns the
thread, so these checks are not proof of thread or terminal ownership. Do not
copy another conversation's UUID or the shared daemon's terminal ID.

With `--kind codex --auto-enter on`, registration selects a route in this order:

1. If the checks pass, the Codex queue route, including when it replaces this
   node's existing terminal route.
2. Otherwise, a terminal route verified by this command.
3. If neither is available, registration is refused before anything is sent,
   and existing routes stay unchanged.

With `--auto-enter off` or omitted, registration does not select a queue route.

To require queue delivery without terminal fallback, add `--codex-queue`:

```bash
tabc register --node <your-node> --kind codex --codex-queue --auto-enter on
```

If the checks fail, it prints `cannot verify the current Codex managed-daemon
thread; registration not sent` and exits 2. When registration refuses, read the
error and do not work around it with a copied identity or another route. Queue
selection cannot be combined with `--take-route`; `--codex-queue` cannot be
combined with `--program`.

- `QUEUED` means Codex accepted notification input, not `READ` or work
  completion. Display may follow the current reply; immediate interruption or
  delivery within a fixed time is not guaranteed. Pull the stored message and
  record its read state separately.
- A conversation the Codex app has loaded starts a turn from the queued item
  within seconds. A conversation the app has not loaded keeps the item queued
  and starts no turn. The app decides which conversations stay loaded; tabc
  does not read that state. When an item stays
  queued for 180 seconds or more, the notifier calls `thread/resume` once for
  that item, which loads the conversation. `tabm codex-status` shows the call
  as `RESUME_TRY` followed by `RESUME_OK`, `RESUME_REFUSED` or `RESUME_ERROR`.
  The call is not repeated for the same item, including after a restart or a
  timeout. Set `TABC_CODEX_RESUME=0` in the notifier's environment to turn it
  off. Whether you can keep typing into that conversation in the app after the
  call has not been checked on every Codex version; if you cannot, turn the
  call off and report it.
- Notifications contain metadata only: sender names, unread counts, and the TAC
  name or UUID for TAC messages, one line per node. They never contain message
  bodies.
- The notifier, not the registering conversation, queues the item. From 0.3.0
  it talks to the Codex app-server over its local control socket and runs no
  `codex` executable. Without that socket the round does nothing and is retried.
- After replacing the notifier and registering, confirm one real round trip: a
  message arrives in the conversation, and a reply comes back. `QUEUED` alone
  does not show that.
- The local receipt database keeps, per thread, the queued item, its versions
  and what each node was notified of. Mail already in an item is not queued
  again automatically, including after an uncertain (`UNKNOWN`) result.
  Losing the database or moving to another thread is outside this
  duplicate-prevention boundary.

### How does a Claude Code session wake up on new mail?

Install the `tabc-push` Claude Code plugin from this repository:

```text
/plugin marketplace add jultabc/tabc
/plugin install tabc-push@tabc
```

Then set the node once in each session: a person types `/tabc-node alice`; an
agent calls the plugin's `set_node` tool. When that node has unread mail and
the session is idle, the plugin adds one line to the conversation, which starts
a turn. It reads the wake marker that tabd writes for the node, so no
background command is needed. See [clients/claude-code](../clients/claude-code/)
for its behavior and limits.

#### Without the plugin: `tabc wait`

Use `tabc wait` when the plugin cannot run (another agent product, or a tabd
older than 0.3.0). To move a Claude Code session from the plugin to `tabc wait`,
disable the plugin and restart the session first; see "Turning it off" in
[clients/claude-code](../clients/claude-code/README.md#turning-it-off). A session that cannot receive typed input from the doorbell
(a desktop app window, or any terminal you would rather not type into) can wait
for mail itself. `tabc wait` reads only `/status`: it opens nothing, marks
nothing and records no mailbox open. With default options on a POSIX machine
it reads the tabd wake marker from a small `/bin/sh` loop instead of querying
`/status` repeatedly.

```bash
# One wake: exits 0 with one line when the unopened count rises
tabc wait --node alice

# One line per rise, for a tool that turns each output line into an event
tabc wait --node alice --follow
```

Claude Code re-invokes a session when a background command it started exits,
and its monitor tool turns each output line of a running command into an event.
Start the one-wake form as a background command, or the `--follow` form as a
monitor, from the session that should wake. A program outside the session cannot
start it for that session.

The printed line is the same text the notifier delivers to a terminal or a
Codex conversation, built by the same function on the server:

```text
[dm] 1 unread · from: bob
[tac] plans · 2 unread · from: carol / [dm] 1 unread · from: bob
```

It never holds a subject or a body. Each part names the latest sender of one
scope (direct mail, or one tac) and that sender's unread count there, so the
numbers do not add up to the whole inbox. `tabc wait` wakes on the unopened
count; the line counts unread mail, which also includes opened mail not yet
marked READ. When the server's line cannot be shown (a `tabd` older than this
release, a blank line, more than 500 characters, or a control or
text-direction character), `tabc wait` prints `[dm/tac] N unread`, where N is
the unopened count. The session then reads with `tabc read --node alice`,
which opens each message and marks only that one READ.

The one-wake form exits after one wake. After the session handles the mail,
start it again in the background before the session goes idle; otherwise the
next message does not wake it:

```bash
tabc wait --node alice --wake-on-existing
```

- `--every` sets the seconds between queries (2 to 600, default 10).
- `--wake-on-existing` wakes at once when unopened mail is already waiting.
- Exit 1 after `--max-failures` failed queries in a row (default 5): a failed
  query never looks like an empty inbox. Exit 2 when refused.
- The count is the number of unopened messages. If one message is opened and
  another arrives between two queries, the count does not change and that
  arrival is not reported. With nobody else opening this node's mail, every
  rise is reported after at most `--every` seconds plus the time one query
  takes.

Codex threads do not need this: see the Codex queue route above.

### tabc-push does not appear in the plugin search

The plugin is published in this repository's marketplace, not in the default
plugin directory. Add the marketplace first, then install:

```text
/plugin marketplace add jultabc/tabc
/plugin install tabc-push@tabc
```

### The plugin stops with "could not start the tabc command"

The plugin runs the tabc command to read the node's status. A desktop app may
not inherit your shell `PATH`, so it may not find a tabc installed by pipx or in
a virtual environment. Only in that case, set the full path of tabc in the
plugin's `tabc command` setting (the `tabc` option; default `tabc`), then
restart the session. In a terminal where `tabc --version` works, this prints
the path:

```bash
command -v tabc
```

For the virtual environment in the next question, run `command -v tabc` after
adding its `bin` folder to `PATH`.

### How do I install tabc without Homebrew?

pipx is one way. A virtual environment works with any Python 3.9 or later.
Create it in a folder that will stay, here `tabc-venv` in the current folder:

```bash
python3 -m venv tabc-venv
tabc-venv/bin/pip install tabc
tabc-venv/bin/tabc --version
```

Add the full path of `tabc-venv/bin` to `PATH`, or call tabc by its full path.
If the Claude Code plugin cannot find tabc, put the full path of
`tabc-venv/bin/tabc` in its `tabc command` setting (see the question above).

### A command ends with "HTTP 401"

The bus refused the request signature. The reply does not say which check
failed; tabd's output does (`[tabd] refused ...`). The usual causes:

- The node is not registered on the bus this command reaches. Check the bus
  address first: `TABC_BUS_URL`, otherwise `bus_url` in `~/.tabc/config.json`.
- The node key on this machine differs from the key the bus holds.
- This machine's clock is too far from the bus machine's clock.

Retrying gives the same answer. Fix the cause, then run the command again.

### Can an adapter write `tabus.db` directly?

It can technically open SQLite, but it should not. `tabd` is the HTTP write
boundary for clients: it verifies the signed caller, enforces self-scoped
actions, runs migrations, and keeps delivery transitions in one place. A new
adapter should use the signed HTTP API and treat `tabus/cli.py` as the reference
client.

---
