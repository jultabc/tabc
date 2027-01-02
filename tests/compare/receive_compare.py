#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd hand out mail and take what a node says of itself:
/pull, /mailbox, /reopen, /ack, /beat and /snooze.

1. Each case runs its requests one after the other on its own copy of one ledger. The answers and
   the rows after each request must be the same. INTENDED names the requests the Rust server
   refuses on purpose; they change no row.
2. Waiting: /pull holds a request until a letter comes or its time is over.
3. Rust alone: letters are lent once, a waiting /pull holds no lock, and a server killed while it
   lends leaves every delivery whole. While another process holds the ledger, what is only shown
   is left as it was and the answer comes; what must be kept is refused.
4. The commands of the Python client, against either server.

A time near the clock of its server is written as <now + minutes>, the process that opened a
letter as <opener>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/receive_compare.py
"""

import contextlib
import datetime
import hashlib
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
from reads_compare import LOG_TIME, NO_ANSWER, STAMP, Side, summary
from rust_probe import ROOT, program
from serve_compare import exchange, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
HOLD_SEC, SLACK_SEC, NEAR_SEC = 25, 4, 86_400 * 400
KILLS = 100
PAST, FUTURE = "2020-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"
OPENER = re.compile(r"\"claimed_by\": \"[^\":]+:pid\d+\"")
OPENED_AT = re.compile(r"\"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\"")
STATES = ("ACCEPTED", "CLAIMED", "INJECTED", "READ", "PROCESSED", "QUARANTINED", "DEAD")
HALF = "\\ud83d"


def mid(n):
    return f"{n:08x}-aaaa-4000-8000-000000000000"


class Mail:
    """Writes letters from a to d into a ledger nobody has open."""

    def __init__(self, con):
        self.con = con

    def letter(self, n, state="ACCEPTED", id=None, to="d", priority="next", attempts=0, lease=None, at="10:00:00", **more):
        body, id = more.pop("body", f"body {n}"), id or mid(n)
        fields = {
            "id": id, "sender_id": "a", "accepted_at": f"2026-03-02T{at}+00:00", "subject": f"letter {n}", "body": body,
            "body_hash": hashlib.sha256(body.encode()).hexdigest(), "thread_id": id, "priority": priority, "schema_version": "tabus.v1", **more,
        }
        self.con.execute(f"INSERT INTO messages({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})", list(fields.values()))
        self.con.execute(
            "INSERT INTO deliveries(message_id, recipient_id, state, attempts, lease_until, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'x', 'x')",
            (id, to, state, attempts, lease))


def every_state(mail, **more):
    for n, state in enumerate(STATES):
        mail.letter(n, state, lease=FUTURE if state == "CLAIMED" else None, **more)


def removed(mail):
    every_state(mail)
    mail.con.execute("INSERT INTO removed_nodes(node_id, removed_at) VALUES ('d', 'x')")


def many(mail):
    for n in (9, 8, 7, 6, 5, 4):
        mail.letter(n)


def alike(mail):
    many(mail)
    for n, id in enumerate(("abcd", "abcdef", "ABCDEF-1", "zz_1", "zzx1", "é1", "É2"), 20):
        mail.letter(n, id=id)


def orders(mail):
    for n, (priority, at) in enumerate((("batch", "09:00:00"), ("next", "10:00:00"), ("now", "11:00:00"), ("next", "09:30:00"), ("now", "10:59:59"), ("next", "10:00:00"))):
        mail.letter(n, priority=priority, at=at)


def tries(mail):
    for n, attempts in enumerate((3, 4, 5, 6)):
        mail.letter(n, attempts=attempts)
        mail.letter(n + 10, "CLAIMED", attempts=attempts, lease=PAST)
        mail.letter(n + 20, "CLAIMED", attempts=attempts, lease=FUTURE)


def faults(mail):
    mail.letter(1, schema_version="other")
    mail.letter(2, expires_at=PAST)
    mail.letter(3, expires_at=FUTURE)
    mail.letter(4, expires_at="")
    mail.letter(5, body_hash="0")
    mail.letter(6)


def replies(mail):
    mail.letter(1, id=mid(1))
    mail.letter(2, to="c")
    for n, parent in ((3, mid(1)), (4, mid(2)), (5, None), (6, "")):
        mail.con.execute("PRAGMA foreign_keys = OFF")
        mail.letter(n, reply_to=parent)


def nothing(mail):
    del mail


def post(path, **fields):
    return ("POST", path, json.dumps({"node": "d", **fields}, ensure_ascii=False))


def raw(path, text):
    return ("POST", path, '{"node": "d", ' + text + "}")


def get(path, query="node=d"):
    return ("GET", f"{path}?{query}", "")


def opened(n):
    return post("/reopen", message_id=mid(n))


def ack(n, state):
    return post("/ack", message_id=mid(n), state=state)


ALL_OPEN = tuple(opened(n) for n in range(len(STATES)))
CASES = {
    "pull": (many, (get("/pull"), get("/mailbox"))),
    "pull, a limit of 3, again and again": (many, (get("/pull", "node=d&limit=3"), get("/pull", "node=d&limit=2"), get("/pull", "node=d&limit=9"))),
    "pull, by priority and time": (orders, (get("/pull", "node=d&limit=4"), get("/pull"))),
    "pull, how often it was lent": (tries, (get("/pull"), get("/mailbox"))),
    "pull, letters with faults": (faults, (get("/pull"), get("/mailbox"))),
    "pull, more than the most": (lambda m: [m.letter(n) for n in range(60)], (get("/pull", "node=d&limit=51"), get("/pull", "node=d&limit=0051"))),
    "pull, no limit asked": (lambda m: [m.letter(n) for n in range(12)], (get("/pull"),)),
    "pull, the limit of 1_0": (lambda m: [m.letter(n) for n in range(12)], (get("/pull", "node=d&limit=1_0"),)),
    "pull, wrong limits": (many, tuple(get("/pull", f"node=d&limit={x}") for x in ("abc", "", "1.0", "%31"))),
    "pull, wrong nodes": (many, (get("/pull", "node=a"), get("/pull", "node="), get("/pull", "limit=1"), get("/pull", "node=a&node=d"))),
    "mailbox": (every_state, (get("/mailbox"), get("/mailbox", "node=d&limit=0"), get("/mailbox", "node=d&limit=1"), get("/mailbox", "node=d&limit=999"))),
    "mailbox, by priority and time": (orders, (get("/mailbox"),)),
    "mailbox, more than the most": (lambda m: [m.letter(n) for n in range(210)], (get("/mailbox"), get("/mailbox", "node=d&limit=201"))),
    "mailbox, wrong": (many, (get("/mailbox", "node=d&limit=x"), get("/mailbox", "node=b"), get("/mailbox", ""))),
    "open every state": (every_state, (*ALL_OPEN, *ALL_OPEN)),
    "open every state, expired": (lambda m: every_state(m, expires_at=PAST), (*ALL_OPEN, *ALL_OPEN)),
    "open every state, changed": (lambda m: every_state(m, body_hash="0"), (*ALL_OPEN, *ALL_OPEN)),
    "open every state, other rules": (lambda m: every_state(m, schema_version="other"), ALL_OPEN),
    "open what was lent often": (tries, tuple(opened(n) for n in (0, 1, 2, 3, 12, 22))),
    "open replies": (replies, tuple(opened(n) for n in (3, 4, 5, 6))),
    "open by the start of an id": (alike, tuple(post("/reopen", message_id=x) for x in ("0000000", "00000009", "abcd", "ABCD", "abcde", "abcdef-", "zz_", "zz%", "%", "é", "É", "nothing", " "))),
    "open, wrong ids": (many, (*(post("/reopen", message_id=x) for x in ("", None, 5, True, [], {"a": 1})), post("/reopen"), raw("/reopen", '"message_id": "\\u0000"'), post("/reopen", message_id=mid(9) + "0"))),
    "ack up the steps": (many, (ack(9, "READ"), opened(9), ack(9, "READ"), ack(9, "INJECTED"), ack(9, "INJECTED"), ack(9, "PROCESSED"), ack(9, "READ"), ack(9, "INJECTED"), ack(9, "PROCESSED"), ack(9, "PROCESSED"), ack(9, "READ"))),
    "ack from every state": (every_state, tuple(ack(n, state) for state in ("INJECTED", "READ", "PROCESSED") for n in range(len(STATES)))),
    "ack by the start of an id": (alike, (post("/ack", message_id="00000009", state="INJECTED"), post("/ack", message_id="0000", state="READ"), post("/ack", message_id="q", state="READ"))),
    "ack, wrong states": (many, tuple(ack(9, s) for s in ("read", "", "ACCEPTED", "CLAIMED", "DEAD", "x'y"))),
    "ack, wrong ids": (many, tuple(post("/ack", message_id=x, state="READ") for x in ("", None, 5, []))),
    "a removed node": (removed, (get("/mailbox"), opened(0), ack(0, "INJECTED"), post("/beat"), post("/snooze", minutes=5), post("/snooze"))),
    "beat": (nothing, (post("/beat"), raw("/beat", '"other": 1'))),
    "snooze": (nothing, tuple(post("/snooze", **m) for m in ({"minutes": 5}, {}, {"minutes": 90}, {"minutes": None}, {"minutes": 0}, {}, {"minutes": 1}, {"minutes": -3}))),
    "snooze, odd whole numbers": (nothing, tuple(raw("/snooze", f'"minutes": {x}') for x in ("30", "-0", "1000", "-" + "9" * 30, "525600"))),
    "snooze, no number": (nothing, tuple(raw("/snooze", f'"minutes": {x}') for x in ('"abc"', "[]", "{}", '""', '"5.5"'))),
    "snooze, what is stored is odd": (lambda m: m.con.execute("UPDATE nodes SET snooze_until = 'soon' WHERE node_id = 'd'"), (post("/snooze"),)),
    "snooze, over": (lambda m: m.con.execute(f"UPDATE nodes SET snooze_until = '{PAST}' WHERE node_id = 'd'"), (post("/snooze"),)),
    "another node": (many, tuple(("POST", path, json.dumps({"node": "a", "message_id": mid(9), "state": "READ"})) for path in ("/reopen", "/ack", "/beat", "/snooze"))),
    "no node": (many, tuple(("POST", path, text) for path in ("/reopen", "/ack", "/beat", "/snooze") for text in ("{}", "", "[1]", '{"node": 5}'))),
}

# {name: (request, status, what the sentence of the answer starts with)}
LIMIT, IDS = "limit must be an integer", "node and message_id must be strings"
INTENDED = {
    **{f"{path} limit={x}": (get(path, f"node=d&limit={x}"), 400, LIMIT) for path in ("/pull", "/mailbox") for x in ("-1", "-" + "9" * 30)},
    **{f"minutes {x}": (raw("/snooze", f'"minutes": {x}'), 400, "minutes must be a number") for x in ("true", "false", '"5"', "5.9", "5.0", "1e2", "1e999", "9" * 12, "9" * 30)},
    **{f"state {x}": (raw("/ack", f'"message_id": "{mid(9)}", "state": {x}'), 409, f"unknown state {x}") for x in ("null", "[]", '{"a":1}', "true", f'"{HALF}"')},
    **{f"half a pair, {path}": (raw(path, f'"message_id": "{HALF}", "state": "READ"'), status, IDS) for path, status in (("/ack", 409), ("/reopen", 404))},
    **{f"a long id, {path}": (post(path, message_id="0" * 50_001, state="READ"), status, "no such delivery") for path, status in (("/ack", 409), ("/reopen", 404))},
}


class Receivers:
    """Runs requests against one build, each case on a fresh copy of the prepared state."""

    def __init__(self, prepared, work, build, rust):
        self.prepared, self.work, self.build, self.rust, self.runs = prepared, work, build, rust, 0

    @contextlib.contextmanager
    def side(self, fill, running=False):
        self.runs += 1
        side = Side(self.prepared, os.path.join(self.work, f"{self.build.name}{self.runs}"), self.build, self.rust, seeded=False)
        side.world.running = running
        with contextlib.closing(sqlite3.connect(side.world.db)) as con:
            con.execute("UPDATE nodes SET instance_id = NULL, boot_id = NULL")
            fill(Mail(con))
            con.commit()
        with side.serving():
            side.started = time.time()
            yield side

    def now(self, side):
        if self.rust:
            return time.time()
        return side.world.epoch + (time.time() - side.started if side.world.running else 0)

    def ask(self, side, request, node="d"):
        method, target, text = request
        side.world.epoch, kept = int(self.now(side)), side.world.epoch
        try:
            return exchange(side.world.port, [signed(side.world, node, method, target, text)])
        finally:
            side.world.epoch = kept

    def plain(self, side, value):
        """`value` with the times near this server's clock, and the openers, written as words."""
        now = self.now(side)

        def word(match):
            moment = datetime.datetime.fromisoformat(match[0]).timestamp()
            prepared = harness.START_EPOCH <= moment <= self.prepared.epoch
            near = -60 < moment - now < NEAR_SEC
            return f"<now + {round((moment - now) / 60)}>" if near and not prepared else match[0]

        text = OPENER.sub('"claimed_by": "<opener>"', STAMP.sub(word, json.dumps(value, ensure_ascii=False)))
        text = re.sub(r'"remain_sec": (\d+)', lambda m: f'"remain_sec": {round(int(m[1]), -1)}', text)
        seen = json.loads(OPENED_AT.sub('"<opened>"', text))
        if isinstance(seen, dict):
            for rows in seen.values():
                (rows or []).sort(key=json.dumps)
        return seen

    def observe(self, fill, requests):
        with self.side(fill) as side:
            seen = []
            for request in requests:
                answer = self.plain(side, list(self.ask(side, request)))
                rows = self.plain(side, {t: r for t, r in side.table_rows().items() if t in ("deliveries", "nodes", "mailbox_opens", "messages")})
                seen.append((answer, rows))
            return seen


def case_problem(python, rust, requests):
    for request, (one, one_rows), (two, two_rows) in zip(requests, python, rust):
        if one != two:
            return f"{request[1][:60]} {request[2][:80]}: python {summary(one)}\n      rust   {summary(two)}"
        for table in one_rows:
            if one_rows[table] != two_rows[table]:
                apart = [r for r in one_rows[table] if r not in two_rows[table]], [r for r in two_rows[table] if r not in one_rows[table]]
                return f"{request[1][:60]} {request[2][:80]}: table {table}: python {summary(apart[0])}\n      rust   {summary(apart[1])}"
    return ""


def intended_problem(python, rust, name):
    request, status, start = INTENDED[name]
    (was, _), = python.observe(many, (request,))
    with rust.side(many) as side:
        before = side.table_rows()
        got, answer = rust.ask(side, request)
        same = side.table_rows() == before
    said = (answer or {}).get("error") or (answer or {}).get("msg") or ""
    if got != status or not said.startswith(start) or not same:
        return f"wanted {status} {start!r}: {got} {summary(answer)}, rows kept {same}"
    return "" if was != [got, answer] else "Python gives the same answer: not a difference"


def mailbox_order(rust):
    """Why letters of one second are not listed by delivery, or ""."""
    def fill(mail):
        for n, state in ((3, "CLAIMED"), (2, "ACCEPTED"), (1, "INJECTED"), (0, "ACCEPTED")):
            mail.letter(n, state, lease=FUTURE)
    with rust.side(fill) as side:
        titles = [t["subject"] for t in rust.ask(side, get("/mailbox"))[1]["unread"]]
    return "" if titles == [f"letter {n}" for n in (3, 2, 1, 0)] else str(titles)


def waits(python, rust):
    """[(name, problem)] of part 2: what /pull gives when nothing waits, and when a letter comes."""
    def gone(mail):
        mail.con.execute("INSERT INTO removed_nodes(node_id, removed_at) VALUES ('d', 'x')")
        many(mail)

    plans = {
        "an empty mailbox": (nothing, get("/pull"), None, (HOLD_SEC, HOLD_SEC + SLACK_SEC)),
        "a limit of 0": (many, get("/pull", "node=d&limit=0"), None, (HOLD_SEC, HOLD_SEC + SLACK_SEC)),
        "a removed node": (gone, get("/pull"), None, (HOLD_SEC, HOLD_SEC + SLACK_SEC)),
        "a letter that comes": (nothing, get("/pull"), 2, (2, 2 + SLACK_SEC)),
        "a lease that ends": (lambda m: m.letter(1, "CLAIMED", lease=PAST), get("/pull"), None, (0, SLACK_SEC)),
    }
    results = {}

    def run(name, receivers):
        fill, request, after, _ = plans[name]
        with receivers.side(fill, running=True) as side:
            if after:
                def bring():
                    time.sleep(after)
                    with contextlib.closing(sqlite3.connect(side.world.db, timeout=10)) as con:
                        Mail(con).letter(1)
                        con.commit()
                threading.Thread(target=bring).start()
            began = time.monotonic()
            answer = receivers.ask(side, request)
            took = time.monotonic() - began
            rows = side.table_rows()
            states = sorted((d["message_id"], d["state"], d["attempts"]) for d in rows["deliveries"])
            given = [m["id"] for m in (answer[1] or {}).get("messages", [])]
            results[name, receivers.build.name] = (answer[0], given, states, [r["node"] for r in rows["mailbox_opens"]]), took

    # One counter of runs for each build: the sides are made one after the other, then wait together.
    threads = []
    for name in plans:
        for receivers in (python, rust):
            thread = threading.Thread(target=run, args=(name, receivers))
            thread.start()
            threads.append(thread)
            time.sleep(0.6)
    for thread in threads:
        thread.join()
    found = []
    for name, (_, _, _, (least, most)) in plans.items():
        one, two = results.get((name, "python")), results.get((name, "rust"))
        if one is None or two is None:
            raise harness.Unmeasured(f"waiting, {name}: no result")
        good = one[0] == two[0] and all(least <= took <= most for _, took in (one, two))
        found.append((f"waiting, {name}", "" if good else f"python {one}\n      rust   {two}"))
    return found


def together(count, one):
    """Calls one(n) in `count` threads that start at the same moment; returns the results."""
    start, results = threading.Barrier(count), [None] * count

    def call(n):
        start.wait()
        results[n] = one(n)

    threads = [threading.Thread(target=call, args=(n,)) for n in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def refused_whole(rust):
    """Why a /pull that cannot write its last row still lends letters, or ""."""
    with rust.side(many) as side:
        with contextlib.closing(sqlite3.connect(side.world.db)) as con:
            con.execute("CREATE TRIGGER no BEFORE INSERT ON mailbox_opens BEGIN SELECT RAISE(ABORT, 'no'); END")
        before = side.table_rows()["deliveries"]
        status, answer = rust.ask(side, get("/pull"))
        same = side.table_rows()["deliveries"] == before
    return "" if status == 500 and same else f"{status} {summary(answer)}, rows kept {same}"


def shown_not_written(rust):
    """Why /mailbox or /who hides that the ledger refuses a write for another reason than being in use, or ""."""
    wrong = []
    for table, change, asked in (("mailbox_opens", "INSERT", "/mailbox?node=d"), ("nodes", "UPDATE", "/who")):
        with rust.side(many) as side, working("a"):
            with contextlib.closing(sqlite3.connect(side.world.db)) as con:
                con.execute(f"CREATE TRIGGER no BEFORE {change} ON {table} BEGIN SELECT RAISE(ABORT, 'no'); END")
            status, _ = rust.ask(side, ("GET", asked, ""))
        if status != 500:
            wrong.append(f"{asked} {status}")
    return ", ".join(wrong)


@contextlib.contextmanager
def working(node):
    """Lets the fake terminal say that the tab of `node` is working."""
    script = shutil.which("osascript")
    with open(script, encoding="utf-8") as fh:
        before = fh.read()
    try:
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\nprintf '{node}\\ttrue\\n'\n")
        yield
    finally:
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(before)


# What is asked while the ledger is held: who asks, the request, the status, and within how many seconds.
HELD = (
    ("d", ("GET", "/mailbox?node=d", ""), 200, 3),
    ("c", ("GET", "/pull?node=c", ""), 200, HOLD_SEC + 3),
    ("a", ("GET", "/who", ""), 200, 6),
    ("d", ("GET", "/pull?node=d", ""), 503, HOLD_SEC),
    ("d", ("POST", "/reopen", json.dumps({"node": "d", "message_id": mid(1)})), 503, HOLD_SEC),
    ("d", ("POST", "/ack", json.dumps({"node": "d", "message_id": mid(1), "state": "READ"})), 503, HOLD_SEC),
    ("a", ("POST", "/send", json.dumps({"from": "a", "to": ["b"], "subject": "s", "body": "b"})), 503, HOLD_SEC),
)
NOT_NOTED = ["activity, nodes: 1", "mailbox opened by c", "mailbox opened by d"]


def held_ledger(rust):
    """[(name, problem)] of requests that come while another process holds the ledger."""
    with rust.side(lambda m: [m.letter(n) for n in range(3)]) as side, working("a"):
        world = side.world
        world.epoch = int(time.time())
        titles = exchange(world.port, [signed(world, "d", "GET", "/mailbox?limit=9&node=d")])
        asks = [signed(world, node, *request) for node, request, _, _ in HELD]
        before = side.table_rows()

        def one(n):
            began = time.monotonic()
            answer = exchange(world.port, [asks[n]])
            return answer, time.monotonic() - began

        with contextlib.closing(sqlite3.connect(world.db, isolation_level=None)) as con:
            con.execute("BEGIN IMMEDIATE")
            answers = together(len(asks), one)
            con.execute("ROLLBACK")
        same, log, timed = side.table_rows() == before, side.log(), side.timed_log()
    found = []
    for (_, (method, target, _), status, limit), (answer, took) in zip(HELD, answers):
        good = answer[0] == status and took < limit
        found.append((f"held ledger: {method} {target}, {status}", "" if good else f"{summary(answer)} after {took:.2f} s"))
    letters = len((titles[1] or {}).get("unread", []))
    found.append(("held ledger: the same titles", "" if answers[0][0] == titles and letters == 3 else f"{summary(answers[0][0])}, before {summary(titles)}"))
    found.append(("held ledger: no row changed", "" if same else "rows changed"))
    noted = sorted(line.partition("in use: ")[2] for line in log.splitlines() if line.startswith("[tabd] not noted, "))
    found.append(("held ledger: the log says what was not noted", "" if noted == NOT_NOTED else f"{noted}"))
    untimed = [line for line in timed.splitlines() if not LOG_TIME.match(line)]
    found.append(("every line of the log has its time", "" if timed and not untimed else f"{untimed[:3]}"))
    return found


def lent_once(rust):
    """Why letters taken by many at the same moment are not each lent once, or ""."""
    with rust.side(lambda m: [m.letter(n) for n in range(120)]) as side:
        side.world.epoch = int(time.time())
        ask = signed(side.world, "d", "GET", "/pull?node=d&limit=10")
        answers = together(12, lambda n: exchange(side.world.port, [ask]))
        rows = [d for d in side.table_rows()["deliveries"] if d["recipient_id"] == "d"]
    given = [m["id"] for _, answer in answers for m in (answer or {}).get("messages", [])]
    good = len(given) == len(set(given)) == 120 and {(d["state"], d["attempts"]) for d in rows} == {("CLAIMED", 1)}
    return "" if good else f"{len(given)} given, {len(set(given))} different, statuses {[status for status, _ in answers]}"


def waiting_takes_no_lock(rust):
    """Why /pull does not wait through a lock another process holds, or many of them slow a letter, or ""."""
    with rust.side(nothing) as side:
        side.world.epoch = int(time.time())
        ask, results = signed(side.world, "d", "GET", "/pull?node=d"), []
        waiting = [threading.Thread(target=lambda: results.append(exchange(side.world.port, [ask]))) for _ in range(20)]
        for t in waiting:
            t.start()
        time.sleep(1)
        with contextlib.closing(sqlite3.connect(side.world.db, isolation_level=None)) as con:
            con.execute("BEGIN IMMEDIATE")
            time.sleep(12)  # longer than a server waits for the lock
            early = len(results)
            con.execute("ROLLBACK")
        letter = json.dumps({"from": "a", "to": ["b"], "subject": "s", "body": "b"})
        began = time.monotonic()
        status, _ = exchange(side.world.port, [signed(side.world, "a", "POST", "/send", letter)])
        took = time.monotonic() - began
        for t in waiting:
            t.join()
    good = early == 0 and status == 200 and took < 0.5 and all(s == 200 and a == {"messages": [], "quarantined": []} for s, a in results) and len(results) == 20
    return "" if good else f"{early} answered under the lock, /send {status} after {took:.2f} s, {summary(results)}"


def killed(rust):
    """Kills servers while they lend, but for the first, which shows how long that takes; returns
    why a delivery is not whole, or does not come back."""
    with rust.side(lambda m: [m.letter(n) for n in range(50)]) as side:
        world = side.world
    cut = lent = 0
    took = None
    for number in range(KILLS):
        process = harness.listening(world)
        world.epoch, answer = int(time.time()), []
        asking = threading.Thread(target=lambda: answer.append(exchange(world.port, [signed(world, "d", "GET", "/pull?node=d&limit=50")])))
        began = time.monotonic()
        asking.start()
        if took is None:
            asking.join()
            took = time.monotonic() - began
        else:
            time.sleep(harness.kill_after(took, number))
        process.kill()
        process.wait()
        process.stdout.close()
        asking.join()
        with contextlib.closing(sqlite3.connect(world.db)) as con:
            rows = con.execute("SELECT state, count(*), count(lease_until), min(attempts), max(attempts) FROM deliveries WHERE recipient_id = 'd' GROUP BY state").fetchall()
            if rows not in ([("ACCEPTED", 50, 0, 0, 0)], [("CLAIMED", 50, 50, 1, 1)]):
                return f"kill {number}: {rows}"
            if answer[0][0] == 200 and rows[0][0] != "CLAIMED":
                return f"kill {number}: given and not lent"
            cut, lent = cut + (rows[0][0] == "ACCEPTED"), lent + (rows[0][0] == "CLAIMED")
            con.execute(f"UPDATE deliveries SET lease_until = '{PAST}' WHERE recipient_id = 'd'")
            con.commit()
        with world.serving():
            back = exchange(world.port, [signed(world, "d", "GET", "/pull?node=d&limit=50")])
        if len((back[1] or {}).get("messages", [])) != 50:
            return f"kill {number}: not all came back: {summary(back)}"
        with contextlib.closing(sqlite3.connect(world.db)) as con:
            con.execute("UPDATE deliveries SET state = 'ACCEPTED', attempts = 0, lease_until = NULL, claimed_by = NULL WHERE recipient_id = 'd'")
            con.commit()
    if not cut or lent < 2:
        raise harness.Unmeasured(f"of {KILLS - 1} kills {cut} came before the letters were lent; one request took {took:.4f} s")
    return ""


COMMANDS = (
    ("send", "--sender", "a", "--to", "d", "--subject", "hello", "--body", "one", "--id", mid(1)),
    ("send", "--sender", "a", "--to", "d", "--subject", "hello", "--body", "two", "--id", mid(2)),
    ("send", "--sender", "a", "--to", "d", "--subject", "hello", "--body", "two", "--id", mid(2)),
    ("status", "--node", "d"), ("dm", "--node", "d"), ("send", "--sender", "d", "--to", "a", "--subject", "s", "--body", "too early", "--id", mid(3)),
    ("pull", "--node", "d", "--limit", "1"), ("open", "--node", "d", "--id", mid(1)), ("open", "--node", "d", "--id", "00000002"),
    ("ack", "--node", "d", "--id", mid(1), "--state", "READ"), ("ack", "--node", "d", "--id", "00000001", "--state", "PROCESSED"),
    ("ack", "--node", "d", "--id", mid(1), "--state", "READ"), ("send", "--sender", "d", "--to", "a", "--subject", "s", "--body", "answer", "--id", mid(3), "--re", mid(1)),
    ("sent", "--node", "a"), ("thread", "--node", "d", "--id", mid(1)), ("read", "--node", "a"), ("read", "--node", "a"),
    ("beat", "--node", "d"), ("snooze", "--node", "d", "30m"), ("snooze", "--node", "d"), ("snooze", "--node", "d", "off"), ("who", "--node", "d"),
)


def commands(python, rust):
    """[(command, problem)] of part 4."""
    seen = []
    for receivers in (python, rust):
        # The prepared letters are older than this case on the clocks of both servers.
        with receivers.side(lambda m: m.con.execute(f"UPDATE messages SET accepted_at = '{PAST}'"), running=True) as side:
            world = side.world
            world.client = python.build
            world.epoch = int(receivers.now(side))
            results = []
            for command in COMMANDS:
                world.epoch = int(receivers.now(side))
                world._clock("client", world.epoch)
                r = world._command(harness.Step(command))
                text = json.dumps([r["exit"], r["stdout"], r["stderr"]], ensure_ascii=False)
                text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\+00:00| ?[A-Z]{3,4})?|\d\d:\d\d(:\d\d)?", "<time>", text)
                results.append(re.sub(r"\b\d+s\b|\b(29|30) minutes|127\.0\.0\.1:\d+", "<n>", text))
            seen.append(results)
    return [(f"tabc {' '.join(c)[:60]}", "" if a == b else f"python {a[:700]}\n      rust   {b[:700]}") for c, a, b in zip(COMMANDS, *seen)]


def main():
    python_build = harness.python_build("python", ROOT)
    rust_build = harness.Build("rust", (program("tabd"),), python_build.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-receive-compare-") as work:
        work = os.path.realpath(work)
        harness.use_fake_tools(work, "#!/bin/sh\n")
        prepared = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION)
        python, rust = Receivers(prepared, work, python_build, False), Receivers(prepared, work, rust_build, True)
        found = [(name, case_problem(python.observe(fill, ask), rust.observe(fill, ask), ask)) for name, (fill, ask) in CASES.items()]
        found += [(f"refused: {name}", intended_problem(python, rust, name)) for name in INTENDED]
        found.append(("letters of one second, in the mailbox", mailbox_order(rust)))
        found.append(("many take letters at the same moment", lent_once(rust)))
        found.append(("a /pull that fails lends nothing", refused_whole(rust)))
        found.append(("a write that fails is not hidden", shown_not_written(rust)))
        found += held_ledger(rust)
        found += commands(python, rust)
        found += waits(python, rust)
        found.append(("waiting takes no lock", waiting_takes_no_lock(rust)))
        found.append(("a server killed while it lends", killed(rust)))
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong, {len(INTENDED)} intended differences")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
