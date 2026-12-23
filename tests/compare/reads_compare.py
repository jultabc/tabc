#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd answer the four paths that only read: GET /status,
/sent, /thread and /who.

1. Both servers run over their own copy of one ledger that holds mail in every delivery state,
   direct, tac and broadcast mail, a closed tac, a removed node, a program node, reply trees,
   ids that start alike, and, in a second run, every trace of older versions. The same signed
   requests go to both; the status and the JSON must be the same, and no row may change.
2. /who writes what the terminal and the session files say before it reads. A fake `osascript`
   first on PATH and a temporary HOME stand for both. The answer and the rows of `nodes` must be
   the same. Some inputs make Python drop the connection, or write something else (PYTHON_WRITES);
   there the Rust answer must be what Python gives for the input named beside the case.
3. While /who waits for the terminal, another connection can write to the ledger.

Times: the Rust server reads the machine's clock, the Python one a still clock; a time that
lies in the window of its own server's clock is written as <now>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/reads_compare.py
"""

import contextlib
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import harness
from cases_send import PREPARATION
from rust_probe import ROOT, program
from serve_compare import OLD_TRACES, exchange, request, rows, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
NO_ANSWER = (None, None)
PROBE_LIMIT_SEC = 3
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")
CLOCK_SLACK_SEC = 3
AFTER_PREPARING_SEC = 1000
SESSION_MTIME = 1_772_000_000
NOW = "<now>"

LONG_LIMIT = "1" * 4301
ZEROS_1 = "0" * 4299 + "1"  # 4300 digits, the most Python reads


def uid(number, digit="1"):
    return f"{digit * 8}-0000-4000-8000-{number:012d}"


def at(clock):
    return f"2026-03-02T{clock}+00:00"


class Seed:
    """Writes mail into a ledger nobody has open, and remembers each message by its key."""

    def __init__(self, con):
        self.con, self.ids = con, {}

    def message(self, key, sender, clock, subject=None, reply_to=None, thread=None, tac=None, broadcast=0, to=(), state="ACCEPTED", id=None):
        self.ids[key] = id or uid(len(self.ids) + 1, "9")
        mid = self.ids[key]
        reply = self.ids.get(reply_to, reply_to)
        self.con.execute(
            "INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, reply_to, thread_id,"
            " tac_id, broadcast) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mid, sender, at(clock), subject or f"subject {key}", f"body of {key}", "h", reply,
             self.ids.get(thread, thread) or mid, tac, broadcast),
        )
        for node in to:
            self.deliver(key, node, state)
        return mid

    def deliver(self, key, node, state):
        self.con.execute(
            "INSERT INTO deliveries(message_id, recipient_id, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (self.ids[key], node, state, at("00:00:01"), at("00:00:02")),
        )


def seed_ledger(db, old_traces):
    """Mail of every kind in the ledger of one prepared state, and the traces of older versions."""
    con = sqlite3.connect(db, isolation_level=None)
    if old_traces:
        con.executescript(OLD_TRACES)
    topic = con.execute("SELECT tac_id FROM tacs WHERE name = 'topic'").fetchone()[0]
    con.execute("UPDATE nodes SET instance_id = CASE node_id WHEN 'a' THEN 'kept' END")
    for tac, name, label, closed in (("oldtac", "old tac", None, at("09:00:00")), ("labeltac", None, "the label", None)):
        con.execute(
            "INSERT INTO tacs(tac_id, label, name, name_key, created_at, closed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (tac, label, name, name or tac, at("08:00:00"), closed),
        )
    for tac, node in (("oldtac", "b"), ("labeltac", "a"), (topic, "d")):
        con.execute("INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES (?, ?, ?)", (tac, node, at("08:30:00")))
    for node, opened in (("a", "2026-03-02T01:02:03"), ("b", "2026-03-02T04:05:06"), ("x", "2026-03-02T07:08:09")):
        con.execute("INSERT INTO mailbox_opens(node, opened_at) VALUES (?, ?)", (node, opened))
    s = Seed(con)
    # Every state, to b; only the first three are unread, only the first two block a send.
    for key, sender, state in (
        ("acc", "a", "ACCEPTED"), ("clm", "c", "CLAIMED"), ("inj", "a", "INJECTED"), ("read", "c", "READ"),
        ("proc", "c", "PROCESSED"), ("quar", "a", "QUARANTINED"), ("dead", "a", "DEAD"),
    ):
        s.message(key, sender, f"10:00:0{len(s.ids)}", subject='한글 🐳 "q" \\ \u2028 \x01' if key == "inj" else None, to=("b",), state=state)
    s.message("accp", "a", "10:01:00", to=("p",))
    s.message("clmp", "c", "10:01:01", to=("p",), state="CLAIMED")
    s.message("accx", "a", "10:01:02", to=("x",))
    s.message("injd", "c", "10:01:03", to=("d",), state="INJECTED")
    s.message("tacb", "a", "10:02:00", tac=topic, to=("b",))
    s.message("taca", "b", "10:02:01", tac=topic, to=("a",), state="CLAIMED")
    s.message("oldm", "c", "10:02:02", tac="oldtac", to=("b",))
    s.message("bc1", "c", "10:03:00", broadcast=1, to=("a", "b", "d"))
    s.message("bc2", "d", "10:03:01", broadcast=1, to=("a", "b"), state="INJECTED")
    # A thread with two branches, three levels, a parent a node cannot see, a tac, a broadcast.
    s.message("r0", "a", "11:00:00", to=("b",))
    s.message("r1", "b", "11:00:01", reply_to="r0", thread="r0", to=("a",), id=uid(1, "e"))
    s.message("r2", "a", "11:00:01", reply_to="r0", thread="r0", to=("b",), id=uid(2, "e"))
    s.message("r3", "a", "11:00:02", reply_to="r1", thread="r0", to=("b",))
    s.message("h0", "c", "11:00:03", reply_to="r0", thread="r0", to=("d",))
    s.message("r4", "d", "11:00:04", reply_to="h0", thread="r0", to=("b",))
    s.message("t1", "a", "11:00:05", reply_to="r2", thread="r0", tac=topic, to=("b",))
    s.message("t2", "b", "11:00:06", reply_to="t1", thread="r0", tac="labeltac")
    s.message("t3", "b", "11:00:07", reply_to="t2", thread="r0", tac="no-such-tac")
    s.message("bc3", "c", "11:00:08", reply_to="r0", thread="r0", broadcast=1, to=("a", "b", "d"))
    s.message("gone", "d", "11:00:09", reply_to="no-parent-row", thread="r0", to=("a", "b", "c"))
    # Loops of replies, and a long chain to page through.
    s.message("c1", "a", "12:00:00", thread="c1", to=("b",), id=uid(1, "c"))
    s.message("c2", "b", "12:00:01", reply_to="c1", thread="c1", to=("a",), id=uid(2, "c"))
    s.con.execute("UPDATE messages SET reply_to = ? WHERE id = ?", (uid(2, "c"), uid(1, "c")))
    s.message("self", "a", "12:00:02", reply_to="self", to=("b",), id=uid(3, "c"))
    previous = None
    for n in range(7):
        s.message(f"p{n}", "a" if n % 2 == 0 else "b", f"13:00:0{n}", reply_to=previous, thread="p0", to=("b" if n % 2 == 0 else "a",), id=uid(n, "f"))
        previous = f"p{n}"
    # Eleven or more ids that start alike, to one node; one that a node cannot see.
    for n in range(12):
        s.message(f"like{n}", "a", "14:00:00", to=("b",), id=uid(n, "a"))
    for n in range(12):
        s.message(f"fill{n}", "a", f"14:01:0{n % 4}", to=("c",), id=uid(n, "d"))
    s.message("hidden", "d", "14:02:00", to=("c",), id=uid(1, "b"))
    con.close()


def with_now(value, window):
    """`value` with every time inside the window of its server's clock written as <now>."""
    if isinstance(value, str):
        if STAMP.fullmatch(value) and window[0] <= datetime.datetime.fromisoformat(value).timestamp() <= window[1]:
            return NOW
        return value
    if isinstance(value, dict):
        return {k: with_now(v, window) for k, v in value.items()}
    if isinstance(value, list):
        return [with_now(v, window) for v in value]
    return value


class Side:
    """One server of a build, running over a seeded copy of the prepared state."""

    def __init__(self, prepared, directory, build, rust, old_traces=False, seeded=True):
        shutil.copytree(prepared.dir, directory, symlinks=True)
        self.world = harness.World(directory, build, build)
        self.world.epoch = prepared.epoch + AFTER_PREPARING_SEC
        self.rust, self.began = rust, time.time()
        if seeded:
            seed_ledger(self.world.db, old_traces)

    @contextlib.contextmanager
    def serving(self):
        with self.world.serving():
            yield self

    def window(self):
        if not self.rust:
            return (self.world.epoch, self.world.epoch)
        return (self.began - CLOCK_SLACK_SEC, time.time() + CLOCK_SLACK_SEC)

    def clean(self, value):
        return with_now(value, self.window())

    def get(self, node, target, by=None, skew=0):
        """(status, JSON) of a request signed by `by` (the node itself), `skew` seconds off; `by` "" signs nothing."""
        if self.rust:
            self.world.epoch = int(time.time())
        raw = request("GET", target) if by == "" else signed(self.world, node, "GET", target, by=by, skew=skew)
        status, body = exchange(self.world.port, [raw])
        return status, self.clean(body)

    def post(self, node, target):
        if self.rust:
            self.world.epoch = int(time.time())
        return exchange(self.world.port, [signed(self.world, node, "POST", target, "{}")])

    def log(self):
        with open(self.world.log, encoding="utf-8") as fh:
            return fh.read()

    def nodes(self):
        return self.clean(rows(self.world.db)["nodes"])

    def table_rows(self):
        return rows(self.world.db)


def own(node, **given):
    """The query of a request for `node`."""
    return "&".join(f"{k}={v}" for k, v in {"node": node, **given}.items() if v is not None)


def read_cases(ids):
    """[(name, signer, target, by, skew)] for the paths that read; `by` "" sends no signature."""
    r0, like, p = ids["r0"], uid(0, "a")[:8], [uid(n, "f") for n in range(7)]
    found = []

    def add(name, signer, target, by=None, skew=0):
        taken = sum(1 for one in found if one[0].split(" #")[0] == name)
        found.append((f"{name} #{taken + 1}" if taken else name, signer, target, by, skew))

    for node in "abcdpx":
        add(f"status of {node}", node, f"/status?node={node}")
    for name, query in {
        "no node": "", "empty node": "node=", "another node": "node=a", "twice, first its own": "node=b&node=a",
        "twice, last its own": "node=a&node=b", "encoded": "node=%62", "more parameters": "node=b&x=1&lean=0&junk",
        "a piece without =": "junk&node=b", "a blank piece": "&&node=b&&",
    }.items():
        add(f"status with {name}", "b", f"/status?{query}")
    add("status, no signature", "b", "/status?node=b", "")
    add("status, another key", "b", "/status?node=b", "a")
    add("status, a time outside the window", "b", "/status?node=b", None, -400)
    add("a trailing slash", "b", "/status/?node=b")
    add("a path that is not one", "b", "/statuses?node=b")

    for name, query in {
        "default": own("a"), "limit 0": own("a", limit=0), "limit 1": own("a", limit=1), "limit 200": own("a", limit=200),
        "limit 201": own("a", limit=201), "limit abc": own("a", limit="abc"), "limit empty": own("a", limit=""),
        "limit 1_0": own("a", limit="1_0"), "limit +5": own("a", limit="+5"), "limit -1": own("a", limit="-1"),
        "limit 05": own("a", limit="05"), "limit 5_": own("a", limit="5_"), "limit _5": own("a", limit="_5"),
        "limit 1e2": own("a", limit="1e2"), "limit encoded": own("a", limit="%35"), "limit 4301 digits": own("a", limit=LONG_LIMIT),
        "limit 4300 digits": own("a", limit=LONG_LIMIT[1:]), "limit twice": own("a", limit=1) + "&limit=3",
        "limit 1 in 4300 digits": own("a", limit=ZEROS_1), "limit 1 in 4301 digits": own("a", limit="0" + ZEROS_1),
        "limit 1 in 4300 digits, a sign and _": own("a", limit=f"+{ZEROS_1[:9]}_{ZEROS_1[9:]}"),
        "limit 1 in 4301 digits and _": own("a", limit=f"0_{ZEROS_1}"),
        "limit twice, last bad": own("a", limit=1) + "&limit=0", "limit 0200": own("a", limit="0200"),
        "limit 00": own("a", limit="00"), "limit past int64": own("a", limit="9" * 30),
        "an id": own("a", id=ids["r0"]), "an id of another sender": own("a", id=ids["r1"]), "an id, empty": own("a", id=""),
        "an id with %26": own("a", id="ab%26cd"), "an id twice": own("a", id=ids["r0"]) + f"&id={ids['r2']}",
        "an id and a limit": own("a", id=ids["r0"], limit=1), "node twice": "node=a&node=b", "no node": "limit=1",
        "empty node": "node=", "another node": own("b"), "encoded node": "node=%61", "the other sender": own("b", limit=3),
        "a program": own("p"), "a node with no mail": own("c", limit=2), "a removed node": own("x"),
    }.items():
        signer = "b" if name in ("another node", "the other sender") else "a"
        signer = {"a program": "p", "a node with no mail": "c", "a removed node": "x"}.get(name, signer)
        add(f"sent, {name}", signer, f"/sent?{query}")
    add("sent, no signature", "a", f"/sent?{own('a')}", "")
    add("sent, another key", "a", "/sent?node=a", "b")

    thread = {
        "a full id": r0, "the first 8": r0[:8], "the first 12": r0[:12], "upper case": r0.upper(), "mixed case": r0[:8].upper() + r0[8:],
        "a reply": ids["r3"], "a hidden parent": ids["r4"], "a tac message": ids["t1"], "the second tac": ids["t2"], "a tac without a row": ids["t3"],
        "a broadcast": ids["bc3"], "a reply with no parent row": ids["gone"], "a loop": uid(1, "c"), "a message to itself": uid(3, "c"),
        "ambiguous": like, "ambiguous, upper": like.upper(), "its own prefix of 9": uid(0, "a")[:9], "unseen": uid(1, "b"), "unknown": "77777777",
        "unknown, long": uid(5, "7")[:20], "too short": r0[:7], "too long": r0 + "0", "not hex": "zzzzzzzz", "a dash only": "--------",
        "empty": "", "a space": r0[:8] + "%20", "encoded id": "".join(f"%{b:02x}" for b in r0.encode()), "plus": r0[:8] + "+",
        "non-UTF-8 byte": r0[:8] + "%ff", "an encoded &": r0[:8] + "%26", "8 non-ASCII": "%C3%A9" * 8,
    }
    for name, target in thread.items():
        add(f"thread, {name}", "a", f"/thread?node=a&id={target}")
    for name, query in {
        "no node": f"id={r0}", "empty node": f"node=&id={r0}", "another node": f"node=b&id={r0}", "encoded node": f"node=%61&id={r0}",
        "plus in node": f"node=a+&id={r0}", "no id": "node=a", "id twice": f"node=a&id={r0}&id={ids['r2']}", "node twice": f"node=a&node=a&id={r0}",
        "limit twice": f"node=a&id={r0}&limit=1&limit=2", "a piece without =": f"node=a&id={r0}&junk", "an empty piece": f"&node=a&&id={r0}&",
        "an unknown name": f"node=a&id={r0}&other=1", "an empty value": f"node=a&id={r0}&limit=", "name encoded": f"%6eode=a&id={r0}",
    }.items():
        add(f"thread, {name}", "a", f"/thread?{query}")
    for limit in ("0", "1", "2", "3", "7", "8", "500", "501", "abc", "1_0", "+5", "-1", "000005", "0000005", "1000000", "%35", "5+"):
        add(f"thread, limit {limit}", "a", f"/thread?node=a&id={p[0]}&limit={limit}")
    for n in range(7):
        add(f"thread, after row {n}", "a", f"/thread?node=a&id={p[3]}&limit=2&after={p[n]}")
    for name, after in {"unknown": uid(9, "0"), "empty": "", "a row of another thread": ids["r0"], "a hidden row": ids["r4"], "upper case": p[1].upper()}.items():
        add(f"thread, after {name}", "a", f"/thread?node=a&id={p[0]}&limit=2&after={after}")
    add("thread, after and a bad limit", "a", f"/thread?node=a&id={p[0]}&limit=0&after={p[1]}")
    add("thread, a bad limit and a bad id", "a", "/thread?node=a&id=zzzzzzzz&limit=0")
    for node, target in (("b", r0), ("b", ids["r4"]), ("b", ids["gone"]), ("c", ids["gone"]), ("d", ids["t1"]), ("d", r0), ("c", r0), ("p", ids["accp"]),
                         ("a", ids["taca"]), ("b", ids["oldm"]), ("x", ids["accx"]), ("c", ids["hidden"]), ("c", like), ("b", like)):
        add(f"thread of {node}, {target[:8]}", node, f"/thread?node={node}&id={target}")
    add("thread, no signature", "a", f"/thread?node=a&id={r0}", "")
    add("thread, another key", "a", f"/thread?node=a&id={r0}", "b")
    add("thread, a limit of 4300 digits", "a", f"/thread?node=a&id={r0}&limit={LONG_LIMIT[1:]}")
    add("who, signed", "a", "/who")
    add("who, with a query", "c", "/who?node=zzz&limit=1")
    add("who, no signature", "a", "/who", "")
    add("who, another key", "a", "/who", "b")
    add("who by a removed node", "x", "/who")
    return found


def run_cases(prepared, work, python, rust, old_traces):
    """[(name, problem)] of every read case on one kind of ledger, and of what the reading leaves."""
    found, seen = [], {}
    tag = "old traces" if old_traces else "plain"
    ids = {}
    for build, is_rust in ((python, False), (rust, True)):
        side = Side(prepared, os.path.join(work, f"{tag}-{build.name}"), build, is_rust, old_traces)
        with side.serving():
            if not ids:
                ids = ids_of(side.world.db)
            before = side.table_rows()
            for name, signer, target, by, skew in read_cases(ids):
                seen.setdefault(name, []).append(side.get(signer, target, by, skew))
            seen.setdefault("a POST to /status", []).append(side.post("b", "/status?node=b"))
            seen.setdefault("a POST to /who", []).append(side.post("a", "/who"))
            lean = [side.get("b", "/status?node=b&lean=1"), side.get("b", "/status?node=b")]
            seen.setdefault("lean=1 is an ordinary status", []).append(lean if is_rust else None)
            after = side.table_rows()
            changed = [t for t in after if after[t] != before[t]]
            seen.setdefault("the reading changes no row", []).append((not changed, changed))
            seen.setdefault("the log holds no query", []).append(
                not re.search(r"/thread\?(?!<query not logged>)", side.log())
            )
            seen.setdefault("log lines about unavailable targets", []).append(
                [line for line in side.log().splitlines() if "reply target unavailable" in line]
            )
    for name, pair in seen.items():
        found.append((f"{tag}: {name}", problem_of(name, pair)))
    return found


def problem_of(name, pair):
    """Why the two answers of one case differ, or ""."""
    python, rust = pair
    if name == "lean=1 is an ordinary status":
        fresh, plain = rust
        fresh, plain = (fresh[0], dict(fresh[1] or {}, checked_at=NOW)), (plain[0], dict(plain[1] or {}, checked_at=NOW))
        return "" if fresh == plain and fresh[0] == 200 else f"rust lean {fresh}, rust plain {plain}"
    if name == "the log holds no query":
        return "" if python and rust else "a log holds a query"
    if name == "the reading changes no row":
        return "" if python[0] and rust[0] else f"python changed {python[1]}, rust changed {rust[1]}"
    return "" if python == rust else f"python {summary(python)}\n      rust   {summary(rust)}"


def summary(answer):
    return json.dumps(answer, ensure_ascii=False)[:600]


def ids_of(db):
    """The id of each message of the seed by its key, read back from its subject."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {s.removeprefix("subject "): i for i, s in con.execute("SELECT id, subject FROM messages WHERE subject LIKE 'subject %'")}
    finally:
        con.close()


FAKE = """#!/bin/sh
here=$(dirname "$0")
printf '%s' "$2" > "$here/probe.arg"
printf 'x' >> "$here/probe.count"
case "$(cat "$here/mode")" in
  ok) printf 'a\\ttrue\\nb\\tfalse\\nnobody\\ttrue\\nx\\ttrue\\n  c  \\t TRUE \\nno tab here\\nzz\\tmaybe\\n' ;;
  fail) echo "no permission for this caller" >&2; exit 1 ;;
  slow) exec sleep 10 ;;
  held) printf 'a\\ttrue\\n'; sleep 6 & ;;
  badutf8) printf 'a\\t\\377\\n' ;;
  none) ;;
esac
"""

GOOD_SESSIONS = {
    "1.json": {"name": "a", "status": "idle", "pid": 1},
    "2.json": {"name": "b", "status": "busy", "pid": 0},
    "3.json": {"name": "c", "status": "idle"},
    "4.json": {"name": "d", "status": "busy", "pid": 4242},
    "5.json": {"name": "p", "status": "idle", "pid": None},
    "6.json": {"name": "x", "status": "busy", "pid": "xp"},
    "7.json": {"name": "zz", "status": "busy", "pid": 7},
    "8.json": {"name": "d", "status": "working", "pid": 8},
    "9.json": {"status": "busy", "pid": 9},
    "10.json": {"name": "", "status": "busy"},
}
JUNK_SESSIONS = {
    "bad.json": "{",
    "empty.json": "",
    "notes.txt": json.dumps({"name": "d", "status": "idle"}),
    "bom.json": "\ufeff" + json.dumps({"name": "d", "status": "idle"}),
}
NOT_OBJECT = {"array.json": "[1, 2]", "number.json": "5", "text.json": '"d"'}
NAME_NOT_TEXT = {"name5.json": {"name": 5, "status": "busy"}, "nameobj.json": {"name": {"a": 1}, "status": "busy"}, "namelist.json": {"name": ["a"], "status": "idle"}}

ODD_PIDS = {"1.json": {"name": "a", "status": "idle", "pid": True}, "2.json": {"name": "b", "status": "busy", "pid": 1.5}, "4.json": {"name": "d", "status": "busy", "pid": [1]}}
NO_PIDS = {name: {k: v for k, v in one.items() if k != "pid"} for name, one in ODD_PIDS.items()}
NOT_STANDARD = {"nan.json": '{"name": "c", "status": "busy", "pid": 5, "x": NaN}'}

# Values Python reads in fields nobody uses, and pids at the edges of a whole number.
ODD_FIELDS = {
    "half.json": '{"name": "a", "status": "busy", "pid": -5, "title": "\\ud83d"}',
    "large.json": '{"name": "b", "status": "busy", "pid": 99999999999999999999, "x": 1e999}',
    "nested.json": '{"name": "c", "status": "busy", "pid": -0, "x": ' + "[" * 200 + "]" * 200 + "}",
    "twice.json": '{"name": "zz", "name": "d", "status": "idle", "status": "busy", "pid": 18446744073709551615}',
    "half-pid.json": '{"name": "p", "status": "busy", "pid": "\\ud83d"}',
    "half-name.json": '{"name": "\\ud83d", "status": "busy"}',
    "longest.json": '{"name": "x", "status": "idle", "pid": ' + "1" * 4300 + ', "x": ' + "1" * 4300 + "}",
    "status.json": '{"name": "a", "status": ["idle"]}',
}
# Whole numbers of one digit more than Python reads, and what stands for them to Python.
PAST_NUMBER = {"unused.json": {"name": "a", "status": "busy", "pid": 7, "x": "LONG"}, "pid.json": {"name": "b", "status": "busy", "pid": "LONG"}}
PAST_LIMIT = {name: json.dumps(one).replace('"LONG"', LONG_LIMIT) for name, one in PAST_NUMBER.items()}
AS_TEXT = {name: json.dumps(one).replace("LONG", LONG_LIMIT) for name, one in PAST_NUMBER.items()}
# The cases where Python answers too, but writes something else.
PYTHON_WRITES = ("pids that are no text or whole number", "a session file that is not standard JSON", "whole numbers past Python's limit")
# (name, mode of the terminal, session files, the input that gives Python the answer Rust must
# give: other session files, another mode, or None for the same input)
WHO_CASES = (
    ("terminal and sessions", "ok", {**GOOD_SESSIONS, **JUNK_SESSIONS}, None),
    ("the terminal fails", "fail", GOOD_SESSIONS, None),
    ("the terminal takes too long", "slow", GOOD_SESSIONS, None),
    ("another process keeps the terminal's answer open", "held", GOOD_SESSIONS, None),
    ("the terminal says nothing", "none", GOOD_SESSIONS, None),
    ("no session files", "ok", {}, None),
    ("nothing at all", "none", None, None),
    ("odd values in the session files", "none", ODD_FIELDS, None),
    ("only files that are not JSON", "none", JUNK_SESSIONS, None),
    ("sessions that are not objects", "ok", {**GOOD_SESSIONS, **NOT_OBJECT}, {**GOOD_SESSIONS}),
    ("sessions with a name that is no text", "fail", {**GOOD_SESSIONS, **NAME_NOT_TEXT}, {**GOOD_SESSIONS}),
    ("terminal text that is not UTF-8", "badutf8", GOOD_SESSIONS, "fail"),
    ("pids that are no text or whole number", "none", ODD_PIDS, NO_PIDS),
    ("whole numbers past Python's limit", "none", PAST_LIMIT, AS_TEXT),
    ("a session file that is not standard JSON", "none", {**NO_PIDS, **NOT_STANDARD}, NO_PIDS),
)


def write_sessions(home, files):
    """Replaces the session files of the temporary home; None leaves no directory."""
    target = os.path.join(home, ".claude", "sessions")
    shutil.rmtree(os.path.join(home, ".claude"), ignore_errors=True)
    if files is None:
        return
    os.makedirs(target)
    for name, content in files.items():
        path = os.path.join(target, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))
        os.utime(path, (SESSION_MTIME, SESSION_MTIME))


def one_who(prepared, work, build, rust, number, tools, mode, sessions):
    """((status, JSON), the rows of nodes, the script the terminal got, seconds, calls) of one /who."""
    fake, home = tools
    for name in ("probe.arg", "probe.count"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(fake, name))
    with open(os.path.join(fake, "mode"), "w", encoding="ascii") as fh:
        fh.write(mode)
    write_sessions(home, sessions)
    side = Side(prepared, os.path.join(work, f"who{number}-{build.name}"), build, rust)
    with side.serving():
        began = time.monotonic()
        answer = side.get("a", "/who")
        seconds = time.monotonic() - began
        nodes, log = side.nodes(), side.log()
    script = os.path.join(fake, "probe.arg")
    got = open(script, encoding="utf-8").read() if os.path.exists(script) else None
    return answer, nodes, got, seconds, log


def who_cases(prepared, work, python, rust, tools):
    """[(name, problem)] of part 2."""
    found = []
    for number, (name, mode, sessions, clean) in enumerate(WHO_CASES):
        results = {}
        for build, is_rust in ((python, False), (rust, True)):
            results[build.name] = one_who(prepared, work, build, is_rust, number, tools, mode, sessions)
        (answer_p, nodes_p, script_p, seconds_p, _), (answer_r, nodes_r, script_r, seconds_r, log_r) = results["python"], results["rust"]
        if clean is None:
            problem = "" if (answer_p, nodes_p) == (answer_r, nodes_r) else f"python {summary((answer_p, nodes_p))}\n      rust   {summary((answer_r, nodes_r))}"
            if script_p != script_r:
                problem += " the terminal was asked another script"
        else:
            wanted = one_who(prepared, work, python, False, f"{number}c", tools, clean if isinstance(clean, str) else mode, clean if isinstance(clean, dict) else sessions)
            as_known = (nodes_p != nodes_r) if name in PYTHON_WRITES else (answer_p == NO_ANSWER)
            same = (answer_r, nodes_r) == (wanted[0], wanted[1])
            problem = "" if as_known and same else f"python answered {summary(answer_p)}; rust {summary((answer_r, nodes_r))}, wanted {summary(wanted[:2])}"
        if mode in ("slow", "held") and not PROBE_LIMIT_SEC <= seconds_r < PROBE_LIMIT_SEC + 2:
            problem += f" the Rust answer took {seconds_r:.1f} s"
        found.append((f"who: {name}", problem))
        reasoned = mode in ("fail", "slow", "held", "badutf8") or any(n in (sessions or {}) for n in ("bad.json", "array.json", "name5.json", "nan.json", "half-name.json"))
        said = any("presence:" in line for line in log_r.splitlines())
        found.append((f"who: {name}, the reason is logged", "" if said == reasoned else f"a reason was {'not ' if reasoned else ''}logged"))
    return found


def writes_while_waiting(prepared, work, rust_build, tools):
    """Why another connection cannot write the ledger while /who waits for the terminal, or ""."""
    fake, home = tools
    with open(os.path.join(fake, "mode"), "w", encoding="ascii") as fh:
        fh.write("slow")
    write_sessions(home, GOOD_SESSIONS)
    side = Side(prepared, os.path.join(work, "waiting"), rust_build, True)
    with side.serving():
        waiting = []
        thread = threading.Thread(target=lambda: waiting.append(side.get("a", "/who")))
        thread.start()
        time.sleep(1)
        began, took = time.monotonic(), None
        try:
            with contextlib.closing(sqlite3.connect(side.world.db, timeout=0.5)) as con:
                con.execute("UPDATE nodes SET kind = 'written meanwhile' WHERE node_id = 'd'")
                con.commit()
            took = time.monotonic() - began
        except sqlite3.OperationalError as e:
            return f"the ledger could not be written while /who waits: {e}"
        finally:
            thread.join()
        health = exchange(side.world.port, [request("GET", "/health")])
    if took > PROBE_LIMIT_SEC - 1:
        return f"the write took {took:.1f} s"
    return "" if waiting and waiting[0][0] == 200 and health[0] == 200 else f"answers {waiting} {health}"


def main():
    python = harness.python_build("python", ROOT)
    tabd = program("tabd")
    rust = harness.Build("rust", (tabd,), python.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-reads-compare-") as work:
        work = os.path.realpath(work)
        fake, home = os.path.join(work, "fake"), os.path.join(work, "home")
        os.makedirs(fake)
        os.makedirs(home)
        script = os.path.join(fake, "osascript")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(FAKE)
        os.chmod(script, 0o755)
        with open(os.path.join(fake, "mode"), "w", encoding="ascii") as fh:
            fh.write("none")
        os.environ["HOME"] = home
        os.environ["PATH"] = fake + os.pathsep + os.environ["PATH"]
        prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
        found = run_cases(prepared, work, python, rust, False) + run_cases(prepared, work, python, rust, True)
        found += who_cases(prepared, work, python, rust, (fake, home))
        found.append(("who: another connection may write while it waits", writes_while_waiting(prepared, work, rust, (fake, home))))
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
