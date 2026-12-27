#!/usr/bin/env python3
"""Compare the Python and the Rust `tabc` on the commands that ask and show: beat, who, status, dm,
sent, thread, snooze and ack.

1. Both run the same command line against a server that gives one fixed answer: usual answers,
   refusals, and answers that are broken. The request, the exit code and both outputs must be the
   same; `problem_of` has what may differ.
2. Command lines put together at random (SEED). Where Python refuses a value because it starts
   with "-" and Rust takes it, the line with that value joined by "=" must give the same in
   Python (S3-D4).
3. Both run against a Python and a Rust tabd over a ledger with mail of every kind. Commands that
   change something run over a copy of their own, and must leave the same rows.
4. No server, no key, a wrong key, wrong settings.

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build --manifest-path rust/Cargo.toml
     python3 tests/compare/client_compare.py
"""

import concurrent.futures
import dataclasses
import datetime
import json
import os
import random
import re
import sys
import tempfile
import time

import harness
from cases_send import PREPARATION
from client_sides import KEY, PYTHON, RUST, Seen, answered, environment, problem_of, run, with_fixed_answer
from reads_compare import CLOCK_SLACK_SEC, NOW, Side, ids_of, uid
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
SEED = 20261227
RANDOM_LINES = 600
WORKERS = max(2, (os.cpu_count() or 2) - 2)
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")
ID = "01234567-89ab-4def-8123-456789abcdef"
TIME = "2026-03-02T23:04:05+00:00"

COUNTS = {"ACCEPTED": 1, "CLAIMED": 0, "INJECTED": 2}
STATUS = {"node": "a", "checked_at": TIME, "unread": 3, "by_state": COUNTS, "by_kind": {"dm": 1, "tac": 1, "broadcast": 1}}
OLD = {"id": ID, "accepted_at": TIME, "from": "b", "subject": "제목 \u2028 🐳"}
FULL_STATUS = {
    **STATUS,
    "oldest": {"unopened": {**OLD, "tac": ID, "tac_name": "이름"}, "opened_not_read": {**OLD, "tac": ID}},
    "blocking": {
        "dm": [{"node": "b", "unread": 2}, {"node": "c", "unread": 1}],
        "tac": [{"tac": ID, "name": "t", "unread": 1}, {"tac": ID, "name": None, "unread": 2, "closed": True}, {"tac": "x", "unread": 1}],
    },
    "program": True,
}
LEAN = {**STATUS, "lean": {"boot": "0a", "seq": 7, "unread": 1}}
ROW = {"id": ID, "sender_id": "b", "subject": "s", "accepted_at": TIME, "depth": 0, "to": {"nodes": ["a", "c"]}}
PAGE = {
    "messages": [
        ROW,
        {**ROW, "depth": 2, "to": {"tac": "이름"}, "parent_hidden": True},
        {**ROW, "depth": 1, "to": {"broadcast": True}, "parent_elsewhere": True, "reply_to": ID},
        {**ROW, "to": {"nodes": []}, "accepted_at": "2026-07-02T01:02:03"},
        {**ROW, "to": None, "accepted_at": "yesterday, at half past nine"},
        {**ROW, "accepted_at": "2026-07-02 01:02:03.456789+09:00"},
        {**ROW, "accepted_at": ""},
    ],
    "more": True,
    "next_after": ID,
    "returned": 7,
    "total": 9,
}
SENT = {"id": ID, "tac_id": None, "accepted_at": TIME, "subject": "s", "body": "본문\n둘째 줄", "deliveries": [{"recipient_id": "b", "state": "READ"}]}
TITLE = {"message_id": ID, "state": "ACCEPTED", "subject": "s", "from": "b"}
REFUSED = {"error": "no", "code": "X", "details": {"bytes": 5, "limit": 4}}
AMBIGUOUS = {"error": "two", "code": "REPLY_TARGET_AMBIGUOUS", "details": {"candidates": [ID, "x"], "more": 3}}
# An answer every one of the commands can use.
ANY = {**STATUS, "ok": True, "msg": "m", "nodes": [], "unread": [], "messages": [], "remain_sec": 125}
ANY_STATUS = {**ANY, "unread": 3}

ZONES = ("UTC", "Asia/Seoul", "America/New_York", "Asia/Kolkata", "")

# One good command line for each command, and the answers that belong to it.
LINES = {
    "beat": ("beat", "--node", "a"),
    "who": ("who", "--node", "a"),
    "status": ("status", "--node", "a"),
    "lean": ("status", "--node", "a", "--lean"),
    "dm": ("dm", "--node", "a"),
    "sent": ("sent", "--node", "a"),
    "sent one": ("sent", "--node", "a", "--id", ID),
    "thread": ("thread", "--node", "a", ID[:8]),
    "snooze": ("snooze", "--node", "a"),
    "snooze 1h": ("snooze", "--node", "a", "1h"),
    "ack": ("ack", "--node", "a", "--id", ID, "--state", "READ"),
}
GOOD = {
    "beat": ({"ok": True, "msg": "beat a"}, {"ok": True}, {"ok": False, "msg": "no such node"}, {"ok": 1, "msg": ""}),
    "who": (
        {"nodes": []},
        {"nodes": [{"node_id": "a"}, {"node_id": "a-long-node-id", "pending": 12, "mailbox_opened_at": TIME}, {"node_id": "한글", "pending": None, "mailbox_opened_at": ""}]},
        {"nodes": [{"pending": 1}]}, {"nodes": [{"node_id": "a"}, {"node_id": None}]}, {"nodes": 5}, {"error": "x"}, {"error": ""},
    ),
    "status": (
        STATUS, FULL_STATUS, LEAN, {**STATUS, "by_state": {"ACCEPTED": 1}}, {**STATUS, "by_state": {**COUNTS, "CLAIMED": True}},
        {**STATUS, "by_state": {**COUNTS, "INJECTED": -1}}, {**STATUS, "by_state": {**COUNTS, "INJECTED": 1.0}}, {**STATUS, "by_state": []},
        {"by_state": COUNTS}, {**STATUS, "oldest": {"unopened": {**OLD, "id": "short"}}, "blocking": {"dm": None}},
        {**STATUS, "blocking": {"dm": [{"node": "b"}]}}, {**STATUS, "blocking": {"tac": [{"unread": 1}]}}, {**STATUS, "by_kind": None},
    ),
    "lean": (
        LEAN, STATUS, FULL_STATUS, {**LEAN, "lean": None}, {**LEAN, "lean": {"boot": "", "seq": 1, "unread": 1}}, {**LEAN, "lean": {"boot": "a b", "seq": 1, "unread": 1}},
        {**LEAN, "lean": {"boot": "a\u3000", "seq": 1, "unread": 1}}, {**LEAN, "lean": {"boot": "가", "seq": 1, "unread": 0}}, {**LEAN, "lean": {"boot": "a", "seq": -1, "unread": 1}},
        {**LEAN, "lean": {"boot": "a", "seq": True, "unread": 1}}, {**LEAN, "lean": {"boot": 1, "seq": 1, "unread": 1}}, {**LEAN, "lean": {"boot": "a", "seq": 1}},
    ),
    "dm": ({"unread": []}, {"unread": [TITLE, {**TITLE, "subject": None, "message_id": "abc"}]}, {"unread": [{**TITLE, "message_id": 5}]}, {"unread": [TITLE, {}]}, {}),
    "sent": ({"messages": []}, {"messages": [SENT, {**SENT, "tac_id": "t", "deliveries": []}]}, {"messages": [{**SENT, "deliveries": None}]}, {"messages": [SENT, {}]}, {}),
    "sent one": ({"messages": []}, {"messages": [SENT]}, {"messages": [{**SENT, "body": None}]}, {"messages": [{k: v for k, v in SENT.items() if k != "body"}]}),
    "thread": (
        PAGE, {**PAGE, "more": False}, {**PAGE, "next_after": None}, {"messages": []}, {}, {"messages": [{**ROW, "id": None}]}, {"messages": [{k: v for k, v in ROW.items() if k != "subject"}]},
        {"messages": [{**ROW, "parent_elsewhere": True}]}, {"messages": [{**ROW, "accepted_at": None}]},
    ),
    "snooze": ({"remain_sec": 0}, {"remain_sec": 3599}, {"remain_sec": 59}, {"remain_sec": None}, {}),
    "snooze 1h": ({"remain_sec": 3600}, {"remain_sec": "x"}),
    "ack": ({"ok": True}, {"ok": False, "msg": "out of order"}, {"ok": False}),
}
# Bodies and statuses that any command may meet.
STATUSES = (201, 400, 401, 403, 404, 409, 500, 503)
BODIES = ({"error": "no"}, {"error": "not found"}, REFUSED, AMBIGUOUS, {**REFUSED, "details": None}, {"msg": "왜 '이렇게' \"\\\u200b\t"}, {}, b"", b"<html>", b"\xff{}", ANY)
# An answer that ends within its head. Python takes the head for whole and finds no JSON; Rust says
# that the connection was closed (S3-D12).
CUT_HEAD = "half a head"
CUT_SAID = {"JSONDecodeError: Expecting value: line 1 column 1 (char 0)": "RemoteDisconnected: Remote end closed connection without response", "(JSONDecodeError)": "(RemoteDisconnected)"}
BROKEN = {
    "no JSON": answered(200, b"<html>"), "nothing": answered(200, b""), "bytes that are not UTF-8": answered(200, b'{"a": "\xff"}'), "a list": answered(200, []),
    "a number": answered(200, 5), "null": answered(200, None), "closed at once": b"", CUT_HEAD: b"HTTP/1.1 200 OK\r\nConte",
    "half a body": b'HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{"ok": true', "no length": b'HTTP/1.0 200 OK\r\n\r\n{"ok": true, "nodes": [], "messages": [], "unread": []}',
}


def said_of_cut_head(python):
    out = python.out
    for text, instead in CUT_SAID.items():
        out = out.replace(text, instead)
    return dataclasses.replace(python, out=out)


def fixed_cases():
    """[(name, arguments, the bytes the server gives, environment)] of part 1."""
    found = []
    for name, args in LINES.items():
        for n, body in enumerate(GOOD[name]):
            zones = ZONES if name == "thread" and n == 0 else ("UTC",)
            found += [(f"{name}, answer {n} {zone}", args, answered(200, body), {"TZ": zone}) for zone in zones]
        found += [(f"{name}, HTTP {status}, body {n}", args, answered(status, body), {}) for status in STATUSES for n, body in enumerate(BODIES)]
        found += [(f"{name}, {what}", args, raw, {}) for what, raw in BROKEN.items()]
    for duration in ("0", "off", " OFF ", "", "90", "30m", "1.5h", ".5H", "-5", "0h", "1_0", " 7 ", "x", "1.5m", "h", "m", "1d", "nanh", "infh", "1e2h"):
        found.append((f"snooze {duration!r}", ("snooze", f"--node=a", "--", duration), answered(200, ANY), {}))
    for one in (ID.upper(), "{" + ID + "}", "urn:uuid:" + ID, ID.replace("-", ""), ID[:8], "", "x" * 32, ID + "0"):
        found.append((f"sent --id {one!r}", ("sent", "--node", "a", "--id", one), answered(200, {"messages": [SENT]}), {}))
    for one in ("a&b", "a#b", "한글", "a b", "%41", "~._-", "", "a+b"):
        found.append((f"thread {one!r}", ("thread", "--node", "a", one, "--after", one), answered(200, PAGE), {}))
    for node in ("", " ", " a ", "../a", "a b", "가", "a\n", "it's", "x.y"):
        for command in ("beat", "who", "status", "dm", "thread"):
            args = (command, "--node", node) + (("x",) if command == "thread" else ())
            found.append((f"{command} of node {node!r}", args, answered(200, ANY_STATUS), {}))
    for command in ("who", "status", "beat", "dm"):
        for value in (None, "", "a", " a ", "x.y"):
            found.append((f"{command}, TABC_NODE {value!r}", (command,), answered(200, ANY_STATUS), {"TABC_NODE": value}))
    for args in ((), ("-h",), ("--he",), ("-v",), ("--vers",), ("-v", "junk"), ("nothing",), ("--junk",), ("--",), ("",), ("beat", "-h"), ("thread", "--help"), ("ack", "--node", "a", "-h")):
        found.append((f"tabc {' '.join(args)}", args, answered(200, ANY), {}))
    return found


# The options of each command with values that are good for it.
TAKES = {
    "beat": {"--node": "a"},
    "who": {"--node": "a"},
    "status": {"--node": "a", "--lean": None},
    "dm": {"--node": "a", "--limit": "3"},
    "sent": {"--node": "a", "--limit": "3", "--id": ID},
    "thread": {"--node": "a", "--limit": "3", "--after": ID, "id": ID},
    "snooze": {"--node": "a", "duration": "1h"},
    "ack": {"--node": "a", "--id": ID, "--state": "READ"},
}
ODD_WORDS = ("-1", "-1.5", "-a", "-ab", "- a", "-a b", "--", "-", "", "x", "--node", "--lim", "--junk", "--junk=1", "--id=x", "--l", "--=", "-n", " 7", "+7", "1_0", "7.0", "READ", "a")
# Nodes that random lines name; Python would make their keys (S1-D1).
KEYED = [word for word in ODD_WORDS if re.fullmatch(r"[A-Za-z0-9_-]+", word)] + ["1h", ID, "3"]


# Lines around the divider and around values that look like options.
EDGE_LINES = (
    ("who", "--node", "--"), ("who", "--node", "--", "a"), ("sent", "--node", "a", "--id", "--"), ("ack", "--node", "a", "--id", "--", "--state", "READ"),
    ("thread", "--", "--node", "a", ID), ("thread", "--node", "a", "--", ID), ("thread", "--node", "a", ID, "--"), ("thread", "--node", "a", ID, "--", "x"), ("thread", "--node", "a", "--", "--limit"),
    ("snooze", "--node", "a", "--"), ("snooze", "--", "1h", "--node", "a"), ("snooze", "1h", "--node", "a", "--"), ("snooze", "--node", "a", "--", "-5"), ("snooze", "--node", "a", "-5"),
    ("sent", "--node", "a", "--id", "--limit"), ("sent", "--node", "a", "--id", "--limit=3"), ("sent", "--node", "a", "--limit", "3", "--limit", "4"), ("sent", "--node", "a", "--id", "-h"),
    ("status", "--lean=1", "--node", "a"), ("status", "--l", "--n", "a"), ("sent", "--node=", "--limit=3"), ("sent", "--node", "a", "--limit", "-3"), ("sent", "--node", "a", "--id", "-3"),
)


def random_line(rng):
    """A command line that is good, but for one or more changes."""
    command = rng.choice(sorted(TAKES))
    parts = []
    for name, value in TAKES[command].items():
        if rng.random() < 0.12:
            continue
        if rng.random() < 0.15 and value is not None:
            value = rng.choice(ODD_WORDS)
            if value == "--":  # Python 3.11 reads "--node=--" as an empty list
                parts.append([name, value] if name.startswith("--") else [value])
                continue
        if name.startswith("--") and rng.random() < 0.2:
            name = name[: rng.randint(3, len(name))]
        if not name.startswith("--"):
            parts.append([value])
        elif value is None:
            parts.append([name])
        else:
            parts.append([f"{name}={value}"] if rng.random() < 0.3 else [name, value])
    if rng.random() < 0.3:
        parts.append([rng.choice(ODD_WORDS)])
    rng.shuffle(parts)
    return (command, *(word for part in parts for word in part))


def joined(args):
    """The line with every value that starts with "-" joined to the option before it."""
    command, rest, line = args[0], list(args[1:]), [args[0]]
    options = [name for name, value in TAKES[command].items() if name.startswith("--") and value is not None]
    while rest:
        word = rest.pop(0)
        fits = [name for name in options if word.startswith("--") and len(word) > 2 and name.startswith(word)]
        if fits and rest and rest[0].startswith("-") and rest[0] != "--":
            line.append(f"{word}={rest.pop(0)}")
        elif word == "--":
            return (*line, word, *rest)
        else:
            line.append(word)
    return tuple(line)


def random_case(home, args):
    """(how it was explained, problem) of one random command line."""
    raw = answered(200, ANY_STATUS if args[0] == "status" else ANY)
    python, rust = (with_fixed_answer(command, args, home, raw) for command in (PYTHON, RUST))
    problem = problem_of(python, rust)
    if problem and python.code == 2 and joined(args) != args:
        again = problem_of(with_fixed_answer(PYTHON, joined(args), home, raw), rust)
        return "S3-D4", again
    return "same", problem


def cleaned(seen, began):
    """The run with every time since `began` written as <now>."""

    def one(match):
        moment = datetime.datetime.fromisoformat(match.group(0)).timestamp()
        return NOW if began - CLOCK_SLACK_SEC <= moment <= time.time() + CLOCK_SLACK_SEC else match.group(0)

    return Seen(seen.code, STAMP.sub(one, seen.out), STAMP.sub(one, seen.err))


def real_lines(ids):
    """([command lines that change nothing], [sequences that do]) for the seeded ledger."""
    still = []
    for node in "abcdpx":
        still += [("status", "--node", node), ("dm", "--node", node), ("dm", "--node", node, "--limit", "2"), ("sent", "--node", node), ("status", "--node", node, "--lean")]
    for limit in ("0", "1", "200", "201", "-1", "99999999999999999999999"):
        still += [("dm", "--node", "b", "--limit", limit), ("sent", "--node", "a", "--limit", limit), ("thread", "--node", "a", ids["r0"], "--limit", limit)]
    still += [("sent", "--node", "a", "--id", ids["r0"]), ("sent", "--node", "a", "--id", ids["r1"]), ("sent", "--node", "a", "--id", uid(5, "7"))]
    for one in (ids["r0"], ids["r0"][:8], ids["r0"].upper(), ids["r4"], ids["t2"], ids["bc3"], ids["gone"], uid(1, "c"), uid(0, "a")[:8], uid(1, "b"), "77777777", "short", "zzzzzzzz", ""):
        still += [("thread", "--node", node, one) for node in "ab"]
    still += [("thread", "--node", "a", uid(3, "f"), "--limit", "2", *after) for after in ((), ("--after", uid(1, "f")), ("--after", "x"))]
    changes = [
        [("beat", "--node", "a"), ("beat", "--node", "x")],
        [("snooze", "--node", "a", "1h"), ("snooze", "--node", "a"), ("snooze", "--node", "a", "off"), ("snooze", "--node", "a")],
        [("snooze", "--node", "a", "-5"), ("snooze", "--node", "a", "999999999999h"), ("snooze", "--node", "x", "5")],
        [("ack", "--node", "d", "--id", ids["injd"], "--state", "READ"), ("ack", "--node", "d", "--id", ids["injd"], "--state", "PROCESSED"), ("ack", "--node", "d", "--id", ids["injd"][:8], "--state", "INJECTED")],
        [("ack", "--node", "b", "--id", ids["acc"], "--state", "PROCESSED"), ("ack", "--node", "a", "--id", ids["acc"], "--state", "READ"), ("ack", "--node", "b", "--id", "nothing", "--state", "READ")],
    ]
    return still, changes


def ask(side, command, args):
    code, out, err = run(command, args, environment(side.world.home, f"http://127.0.0.1:{side.world.port}", HOME=os.environ["HOME"]))
    return cleaned(Seen(code, out, err), side.began)


def real_cases(prepared, work, server, is_rust, pool):
    """[(name, problem)] of part 3 with one kind of server."""

    def side_of(name):
        side = Side(prepared, os.path.join(work, f"{server.name}-{name}"), server, is_rust)
        side.world.epoch = int(time.time())
        return side

    found = []
    side = side_of("still")
    ids = ids_of(side.world.db)
    still, changes = real_lines(ids)
    with side.serving():
        before = side.table_rows()

        def both(args):
            seen = [ask(side, command, args) for command in (PYTHON, RUST)]
            for n, one in enumerate(seen):
                if "--lean" in args:  # every query counts one up
                    seen[n] = Seen(one.code, re.sub(r'"seq": \d+', '"seq": <n>', one.out), one.err)
            return f"{server.name} tabd: {' '.join(args)[:70]}", problem_of(*seen)

        # /who writes what the terminal says; the rows are compared without it.
        # A listing of the mailbox shows in /who, so it is asked before.
        found.append(both(("who", "--node", "a")))
        found += list(pool.map(both, still))
        after = side.table_rows()
        changed = [t for t in after if after[t] != before[t] and t not in ("nodes", "mailbox_opens")]
        found.append((f"{server.name} tabd: asking changes no row", f"{changed}" if changed else ""))
    for n, steps in enumerate(changes):
        results = []
        for command in (PYTHON, RUST):
            side = side_of(f"change{n}-{os.path.basename(command[0])}")
            with side.serving():
                seen = [ask(side, command, args) for args in steps]
                rows = json.loads(STAMP.sub(NOW, json.dumps(side.table_rows(), default=repr)))
            results.append((seen, rows))
        (python, python_rows), (rust, rust_rows) = results
        for args, one, two in zip(steps, python, rust):
            found.append((f"{server.name} tabd: {' '.join(args)}", problem_of(one, two)))
        differ = [t for t in python_rows if python_rows[t] != rust_rows[t]]
        found.append((f"{server.name} tabd: the rows after change {n}", f"{[(python_rows[t], rust_rows[t]) for t in differ]}" if differ else ""))
    return found


def write_key(home, node, key):
    path = os.path.join(home, f".node_key.{node}")
    with open(path, "wb") as fh:
        fh.write(key)
    os.chmod(path, 0o600)


def state_home(work, name, key=KEY, config=None, mode=0o700):
    """A state directory with the key of node a."""
    home = os.path.join(work, name)
    os.makedirs(home, mode=0o700)
    if key is not None:
        write_key(home, "a", key)
    if config is not None:
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as fh:
            fh.write(config)
    os.chmod(home, mode)
    return home


def setting_cases(work):
    """[(name, problem)] of part 4."""
    found = []
    nobody = f"http://127.0.0.1:{harness.server_harness.free_port()}"

    def both(name, args, homes, url, **more):
        seen = [Seen(*run(command, args, environment(home, url, **more))) for command, home in zip((PYTHON, RUST), homes)]
        seen = [Seen(s.code, *(text.replace(home, "<home>") for text in (s.out, s.err))) for s, home in zip(seen, homes)]
        found.append((name, problem_of(*seen)))
        return seen

    home = state_home(work, "plain")
    for name, args in LINES.items():
        both(f"no server: {name}", args, (home, home), nobody)
    for name in ("status", "lean", "thread"):
        both(f"no address in the setting: {name}", LINES[name], (home, home), "127.0.0.1:1") if name != "thread" else None
    for text in ('{"port": 0}', "{", '{"prot": 1}'):
        homes = [state_home(work, f"config{len(found)}{n}", config=text) for n in "pr"]
        python, rust = both(f"config.json {text}", LINES["who"], homes, None)
        found[-1] = (found[-1][0], "" if (python.code, python.out) == (rust.code, rust.out) and all(s.err.startswith("config error: <home>/config.json") for s in (python, rust)) else f"{python} {rust}")
    homes = [state_home(work, f"open-{n}", mode=0o755) for n in "pr"]
    both("a state directory open to others", LINES["status"], homes, nobody)
    modes = [oct(os.stat(home).st_mode & 0o777) for home in homes]
    found.append(("it is closed", "" if modes == ["0o700"] * 2 else f"{modes}"))
    for key in (b"", KEY[:31], KEY + b"0"):
        home = state_home(work, f"key{len(key)}", key=key)
        both(f"a key of {len(key)} bytes: status", LINES["status"], (home, home), nobody)
        both(f"a key of {len(key)} bytes: who", LINES["who"], (home, home), nobody)
        with open(os.path.join(home, ".node_key.a"), "rb") as fh:
            found.append((f"a key of {len(key)} bytes stays", "" if fh.read() == key else "it was changed"))
    home = state_home(work, "nokey", key=None)
    for name, args in LINES.items():
        seen = Seen(*run(RUST, args, environment(home, nobody)))
        says = "tabc register --node a" in (seen.out if name in ("status", "lean") else seen.err)
        found.append((f"no key: {name}", "" if seen.code == 2 and says and os.listdir(home) == [] else f"{seen} {os.listdir(home)}"))
    seen = Seen(*run(RUST, LINES["who"], environment(state_home(work, "https"), "https://127.0.0.1:1")))
    found.append(("an https address", "" if seen.code == 1 and "https://127.0.0.1:1" in seen.err else f"{seen}"))
    return found


def main():
    for name in ("tabc", "tabd"):
        if not os.path.isfile(program(name)):
            print(f"no {name} built: cargo build --manifest-path rust/Cargo.toml")
            return EXIT_UNMEASURED
    try:
        with tempfile.TemporaryDirectory(prefix="tabc-client-compare-") as work, concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            harness.use_fake_tools(work, "#!/bin/sh\nexit 1\n")
            home = state_home(work, "fixed")
            for name in KEYED:
                write_key(home, name, KEY)

            def fixed(case):
                name, args, raw, more = case
                python, rust = (with_fixed_answer(command, args, home, raw, **more) for command in (PYTHON, RUST))
                return name, problem_of(said_of_cut_head(python) if name.endswith(CUT_HEAD) else python, rust)

            found = list(pool.map(fixed, fixed_cases()))
            rng = random.Random(SEED)
            lines = [*EDGE_LINES, *(random_line(rng) for _ in range(RANDOM_LINES))]
            results = list(pool.map(lambda args: random_case(home, args), lines))
            found += [(f"random line {args}", problem) for args, (_, problem) in zip(lines, results)]
            explained = sum(1 for how, _ in results if how == "S3-D4")
            found += setting_cases(work)
            python = harness.python_build("python", ROOT)
            rust = harness.Build("rust", (program("tabd"),), RUST)
            prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
            for server, is_rust in ((python, False), (rust, True)):
                found += real_cases(prepared, work, server, is_rust, pool)
    except harness.Unmeasured as e:
        print(f"could not be measured: {e}")
        return EXIT_UNMEASURED
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"  {name}\n      {problem}")
    print(f"seed {SEED}: {len(lines)} lines, {explained} by S3-D4")
    if wrong:
        print(f"RESULT: {len(wrong)} of {len(found)} do not hold")
        return EXIT_WRONG
    print(f"RESULT: all {len(found)} hold")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
