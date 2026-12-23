#!/usr/bin/env python3
"""Compare what the Python tabd makes of a ledger the Rust tabd has written to with what it makes
of one it has written to itself: going back to the Python server.

1. Both servers run the same requests, each on its own copy of one ledger: letters to a node, to
   a tac, to all and in answer to one, mail handed out, opened and marked, and what nodes say of
   themselves. The answers must be the same.
2. The Python server then serves both ledgers. Its answers to every reading request of
   reads_compare, those with no signature or a wrong one too, about the new letters and the tacs,
   to a search and to requests that go on writing, and the rows at the end must be the same, and
   SQLite must find both ledgers whole.

Both servers read the machine's clock. A time after the start of a side is written as <start +
minutes>, the process that opened a letter as <opener>, the mark of a server's start as <mark>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/back_compare.py
"""

import collections
import contextlib
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

import harness
from cases_send import PREPARATION
from reads_compare import STAMP, Side, ids_of, read_cases, summary
from receive_compare import OPENED_AT, OPENER, mid
from rust_probe import ROOT, program
from serve_compare import exchange, request, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
NODES = "abcdp"
DIRECTLY = {
    "integrity": "PRAGMA integrity_check",
    "foreign keys": "PRAGMA foreign_key_check",
    "the search table": "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'tac' ORDER BY rowid",
}
STEPS = ("INJECTED", "READ", "PROCESSED")  # what becomes of an opened letter, in turn
STORED = range(1, 6)  # the letters the first requests store


# A request of `node`, signed by `by` (the node itself, "" for no signature), `skew` seconds off.
Ask = collections.namedtuple("Ask", "node method target text by skew", defaults=("", None, 0))


def post(node, path, **fields):
    return Ask(node, "POST", path, json.dumps({"node": node, **fields}, ensure_ascii=False))


def get(node, path, query=""):
    return Ask(node, "GET", f"{path}?node={node}{query}")


def letter(sender, number, body, **fields):
    return post(sender, "/send", **{"from": sender}, subject=f"new {number}", body=body, message_id=mid(number), **fields)


def writes(ids):
    """[(request, status)] of part 1: every path of the Rust server that writes."""
    from_c = [ids[key] for key in ("injd", "h0", "bc1", "bc3")]
    return [
        (get("d", "/pull", "&limit=50"), 200),
        *((post("d", "/reopen", message_id=id), 200) for id in from_c),
        *((post("d", "/ack", message_id=id, state=state), 200) for id in from_c for state in STEPS[:2]),
        (letter("d", 1, 'to one 🐳 "q" \\ \u2028', to=["b"]), 200),
        (letter("d", 2, "to two", to=["a", "b"], priority="now"), 200),
        (letter("d", 3, "to the tac", tac=ids["topic"]), 200),
        (letter("d", 4, "an answer", to=["c"], reply_to=ids["h0"]), 200),
        (letter("d", 5, "to all", broadcast=True), 200),
        (letter("d", 5, "to all", broadcast=True), 200),
        (letter("a", 6, "has unread mail from b", to=["b"]), 400),
        (get("b", "/pull", "&limit=3"), 200),
        (get("c", "/pull", "&limit=50"), 200),
        (post("c", "/reopen", message_id=mid(4)), 200),
        *((post("c", "/ack", message_id=mid(4), state=state), 200) for state in STEPS),
        (get("c", "/mailbox"), 200),
        (post("d", "/beat"), 200),
        (post("d", "/snooze", minutes=30), 200),
        (get("b", "/status", "&lean=1"), 200),
        (get("a", "/who"), 200),
    ]


def after_going_back(ids):
    """[request] of part 2: what reads, then what goes on writing."""
    reads = [Ask(signer, "GET", target, by=by, skew=skew) for _, signer, target, by, skew in read_cases(ids)]
    for node in NODES:
        reads += [get(node, path) for path in ("/status", "/sent", "/mailbox")]
        reads += [get(node, "/thread", f"&id={mid(number)}") for number in STORED]
    reads += [Ask("a", "GET", path) for path in ("/tacs", "/tac_check", "/tac_search?q=tac", "/tac_search?q=nothing")]
    return [
        *reads,
        *(get(node, "/pull", "&limit=50") for node in "abp"),  # those that have mail left
        *(post("b", "/reopen", message_id=mid(number)) for number in STORED),
        *(post("b", "/ack", message_id=mid(number), state=state) for number in STORED for state in STEPS),
        letter("d", 1, "another text under a stored id", to=["b"]),
        letter("d", 7, "an answer to a stored letter", to=["c"], reply_to=mid(4)),
        letter("d", 8, "to the tac again", tac=ids["topic"]),
        post("d", "/snooze"),
        *(get(node, "/status") for node in NODES),
    ]


class Written:
    """One copy of the ledger, first served by `build`, then by the Python server."""

    def __init__(self, prepared, directory, build):
        self.side = Side(prepared, directory, build, True)
        self.side.world.running = True
        self.side.world.epoch = int(time.time())
        with contextlib.closing(sqlite3.connect(self.side.world.db)) as con:
            con.create_function("sha256", 1, lambda body: hashlib.sha256(body.encode("utf-8")).hexdigest())
            con.execute("UPDATE messages SET body_hash = sha256(body)")
            con.commit()

    def plain(self, value):
        """`value` with the times since this side's start and the openers written as words."""

        def word(match):
            since = datetime.datetime.fromisoformat(match[0]).timestamp() - self.side.began
            return f"<start + {round(since / 60)}>" if since > -2 else match[0]

        text = STAMP.sub(word, json.dumps(value, ensure_ascii=False))
        text = OPENED_AT.sub('"<opened>"', OPENER.sub('"claimed_by": "<opener>"', text))
        text = re.sub(r'"remain_sec": \d+', '"remain_sec": 0', text)
        return json.loads(re.sub(r'"boot": "[0-9a-f]{16}"', '"boot": "<mark>"', text))

    def ask(self, asked):
        if asked.target == "/send":
            time.sleep(1 - time.time() % 1)  # each letter gets a second of its own
        self.side.world.epoch = int(time.time())
        raw = request(asked.method, asked.target) if asked.by == "" else signed(self.side.world, *asked[:4], by=asked.by, skew=asked.skew)
        return self.plain(list(exchange(self.side.world.port, [raw])))

    def run(self, requests, server=None):
        """The answers of `server`, or of the one this copy was made for."""
        self.side.world.server = server or self.side.world.server
        with self.side.serving():
            return [self.ask(asked) for asked in requests]

    def topic(self):
        with contextlib.closing(sqlite3.connect(self.side.world.db)) as con:
            return con.execute("SELECT tac_id FROM tacs WHERE name = 'topic'").fetchone()[0]

    def rows(self):
        return {table: sorted(rows or [], key=json.dumps) for table, rows in self.plain(self.side.table_rows()).items()}

    def asked_directly(self):
        """What SQLite says of the ledger itself, by name."""
        with contextlib.closing(sqlite3.connect(f"file:{self.side.world.db}?mode=ro", uri=True)) as con:
            return {name: con.execute(ask).fetchall() for name, ask in DIRECTLY.items()}


def compared(part, names, ours, theirs):
    """[(name, problem)] of the two lists of values that must be the same."""
    return [
        (f"{part}: {name}", "" if one == two else f"python {summary(one)}\n      rust   {summary(two)}")
        for name, one, two in zip(names, ours, theirs)
    ]


def named(requests):
    return [f"{number} {asked.node} {asked.target[:70]}" for number, asked in enumerate(requests, 1)]


def main():
    with tempfile.TemporaryDirectory(prefix="tabc-back-compare-") as work:
        work = os.path.realpath(work)
        script = os.path.join(work, "osascript")
        with open(script, "w", encoding="ascii") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(script, 0o755)
        os.environ["PATH"], os.environ["HOME"] = work + os.pathsep + os.environ["PATH"], work
        python = harness.python_build("python", ROOT)
        rust = harness.Build("rust", (program("tabd"),), python.tabc, ROOT)
        prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
        sides = [Written(prepared, os.path.join(work, build.name), build) for build in (python, rust)]
        ids = ids_of(sides[0].side.world.db) | {"topic": sides[0].topic()}

        first = writes(ids)
        requests = [asked for asked, _ in first]
        answers = [side.run(requests) for side in sides]
        for (asked, status), (got, body) in zip(first, answers[0]):
            if got != status:
                raise harness.Unmeasured(f"Python answers {asked} with {got}, not {status}: {summary(body)}")
        found = compared("written", named(requests), *answers)
        rows = [side.rows() for side in sides]
        found += compared("rows written", rows[0], *(one.values() for one in rows))

        requests = after_going_back(ids)
        found += compared("back", named(requests), *(side.run(requests, python) for side in sides))
        rows = [side.rows() for side in sides]
        found += compared("rows at the end", rows[0], *(one.values() for one in rows))
        said = [side.asked_directly() for side in sides]
        found += compared("SQLite", DIRECTLY, *(one.values() for one in said))
        found.append(("the ledger is whole", "" if said[1]["integrity"] == [("ok",)] else summary(said[1])))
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
