# tabc-push

A Claude Code plugin. It wakes a Claude session when the session's tabc node has unread mail. It replaces restarting `tabc wait` in a Claude desktop window.

## Requirements

- tabc 0.3.0 or later (`tabc status --lean`).
- A tabd 0.3.0. On the machine that runs tabd the plugin reads the wake
  marker every 2 seconds. On another machine there is no marker file, and the
  plugin asks tabd with `tabc status --lean` every 10 seconds instead.
- The `tabc` that the plugin starts finds the bus by `TABC_BUS_URL` in the
  app's environment, then `bus_url` in `~/.tabc/config.json`. An app started
  from the Dock does not read the shell profile, so when the bus is on another
  machine, put `bus_url` in `config.json`.

## Install

```
/plugin marketplace add jultabc/tabc
/plugin install tabc-push@tabc
```

## Per-session setup

Choose the node once per session.

- A person runs `/tabc-node <name>`.
- An agent calls the tool `mcp__tabc-push__set_node` (tool name `set_node`) with its own node name.

The setting `tabc` is the path of the tabc command (default `tabc`).

## Behavior

- Every 2 seconds the plugin reads one line of the wake marker (`~/.tabc/wake/<port>/<node hash>`).
- If the session is idle and there is unread mail, it injects `tabc-push: ... (node N)` into the conversation. It injects once per idle period.
- It does not inject while the session is working. It counts again when the turn ends.
- At start, every 5 minutes, and when the marker has not changed for 10 seconds, it re-syncs with `tabc status --node N --lean`.
- If the marker file cannot be read, or holds another boot value, it re-syncs at once and then every 10 seconds while that lasts. This is the normal mode when tabd runs on another machine.
- It injects only when this tick's marker read or re-sync succeeded. A sequence number lower than the known one does not count as success. The same sequence number with a different unread count does not count either.
- If `tabc` does not know `--lean`, or tabd does not write the marker, the plugin stops. At the next idle period it injects one message that tells you to run `tabc wait`. It checks again every 5 minutes.
- If the server refuses the request (HTTP 400, 401 or 403), it injects advice to check the node key and registration instead of advice to run `tabc wait`.
- When the node is changed, results of checks started earlier are discarded.
- State is kept per session id. Several conversations in one process do not mix their nodes.
- After an alert is injected, the plugin does not inject again at the next idle period while the unread count stays the same or falls. It only writes the status line. If the count rises (new mail), it injects again.
- If `tabc status` fails (for example tabd is not running), the plugin does not call it again until the next 5-minute re-sync. After tabd restarts, waking can lag by up to 5 minutes.

## Where the node choice is stored

The chosen node is stored in the plugin store under `~/.claude/plugins/store/`, one entry per session id. Reinstalling from a different marketplace starts a new store. Set the node again in each open session after that.

## Turning it off

Do these steps in order, so that two wake paths never run at once:

1. Disable the plugin in the scope it was installed in:

   ```
   claude plugin disable tabc-push@tabc
   ```

   Add `--scope user`, `--scope project` or `--scope local` if it was installed
   in more than one scope.
2. Restart every Claude Code session that was open. A session that is already
   running keeps the plugin's polling hook until it restarts.
3. In each session that should still wake on mail, start one `tabc wait` in the
   background:

   ```
   tabc wait --node <name> --wake-on-existing
   ```

## Tests

Run from this directory:

```
TABC_SRC=<path to this repository> node --experimental-strip-types --no-warnings tests/core.test.ts
node --experimental-strip-types --no-warnings tests/sessions.test.ts
claude plugin validate .
```

The tests import `tabus.wake_marker` through `python3` and compare constants and marker-line parsing with it. If tabc is not installed, `TABC_SRC` points to the repository. `TABC_PYTHON` overrides the interpreter.
