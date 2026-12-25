#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd read tacs, and what makes two tac names the same.

1. The key of a name: of every character a name may hold on this Python, one by one, and of
   random names made of them.
2. /tacs, /tac_check, /tac_lookup, /tac_search and /tac_messages over one ledger, and the rows
   after each request: only a catch-up changes any. INTENDED names what differs on purpose.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/tacs_compare.py [--seed N]
"""

import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from urllib.parse import quote

import harness
from cases_send import PREPARATION
from python_side import tac_identity
from reads_compare import Side, at, summary, uid
from rust_probe import ROOT, program, run_probe

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
RANDOM_NAMES, NAME_LENGTH_MOST = 100_000, 8
HANGUL = "\u1100\u1161\u11a8\uac00\uac01"
MARKS = "\u0301\u0307\u0323\u0327\u0345\u05b4\u3099"
LETTERS = "aAeEiIoOsSkKß\u0130\u0131\u01c5\u0390\u03b9\u03c2\u1e9e\u1fd3\u212a\ufb00"
GHOST = "ghost"  # a member with no row in nodes
MISSING = "11111111-1111-4111-8111-111111111111"
NEW_LETTER = uid(9, "6")
PILE, PILED = uid(8, "4"), 205  # a tac with more letters than any answer holds
LOCKED_LIMIT_SEC = 5
# A letter that got its lower case in Unicode 16, and that lower case; whether this Python knows.
NEW_UPPER, NEW_LOWER = "\u1c89", "\u1c8a"
KNOWS_NEW = NEW_UPPER.casefold() == NEW_LOWER
# A number beside a control character that is not white space to int(), and beside one that is.
CONTROL_LIMITS = tuple(f"q=o&limit={text}" for text in ("%1C1", "1%1D", "%1E1", "1%1F", "1%00"))
SPACED_LIMITS = tuple(f"q=o&limit={text}" for text in ("%091%0A", "%0B1%0C", "%C2%A01", "1%C2%85", "%E3%80%801"))


def names(rng):
    """Every usable character by itself, then random names, half of them from the letters that
    fold or compose."""
    usable = [chr(c) for c in range(0x110000) if tac_identity.check_name("a" + chr(c)) is None]
    joining = HANGUL + MARKS + LETTERS
    return usable + [
        "".join(rng.choice(joining if n % 2 else usable) for _ in range(rng.randint(2, NAME_LENGTH_MOST)))
        for n in range(RANDOM_NAMES)
    ]


def key_problem(work, seed):
    """Why the keys of the two differ, or ""."""
    asked = names(random.Random(seed))
    path = os.path.join(work, "names.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(asked, fh, ensure_ascii=False)
    code, out, err = run_probe(["name-keys", "--names", path])
    if code:
        raise harness.Unmeasured(f"the probe ended with {code}: {err}")
    got = json.loads(out)
    if len(got) != len(asked):
        return f"{len(asked)} names, {len(got)} keys"
    wrong = [(name, key) for name, key in zip(asked, got) if key != tac_identity.name_key(name)]
    return f"{len(wrong)} of {len(asked)} keys differ, the first {ascii(wrong[0])}" if wrong else ""


def seed_tacs(db):
    """Tacs of every kind beside those of reads_compare."""
    con = sqlite3.connect(db, isolation_level=None)
    topic = con.execute("SELECT tac_id FROM tacs WHERE name = 'topic'").fetchone()[0]
    for n, (name, label, closed, summary_text) in enumerate((
        ("Café Größe", "Über alles", None, None), ("한글 이름", None, None, None), ("topic two", "50% _x_ 'q'", at("09:30:00"), "끝난 까닭 TOPIC"),
        ("Topic Three", None, None, None), ("\U0001f433 whale", None, None, None),
    )):
        con.execute(
            "INSERT INTO tacs(tac_id, label, name, name_key, created_at, created_by, closed_at, close_summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (uid(n, "4"), label, name, tac_identity.name_key(name), at(f"07:00:0{n}"), "a", closed, summary_text))
        con.execute("INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES (?, 'a', 'x')", (uid(n, "4"),))
    con.execute("INSERT INTO tacs(tac_id, name, name_key, created_at) VALUES (?, 'Wrong Key', 'other', 'x')", (uid(9, "4"),))
    con.executemany("INSERT INTO tacs(tac_id, name, name_key, created_at) VALUES (?, ?, ?, 'x')",
                    [(uid(n, "5"), f"many {n:02}", f"many {n:02}") for n in range(23)])
    # A removed member, and one with no row in nodes, as a purge by the Python server leaves it.
    con.executemany("INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES (?, ?, 'x')",
                    [(topic, "x"), (uid(0, "4"), "x"), (uid(1, "4"), GHOST)])
    con.executemany("INSERT INTO tac_links(child_tac, parent_tac, linked_at) VALUES (?, ?, ?)",
                    [(topic, uid(0, "4"), "2"), (topic, uid(1, "4"), "1"), (uid(2, "4"), topic, "3")])
    for n in range(3):
        con.execute("INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, thread_id, tac_id) VALUES (?, 'b', ?, ?, ?, 'h', 'x', ?)",
                    (uid(n, "6"), at("15:00:00"), f"STRASSE {n}", "cafe\u0301 100% \x00 end" if n else "한글 본문", topic))
        con.execute("INSERT INTO deliveries(message_id, recipient_id, state, created_at, updated_at) VALUES (?, 'a', ?, 'x', 'x')",
                    (uid(n, "6"), ("ACCEPTED", "CLAIMED", "READ")[n]))
    con.execute("INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, thread_id, tac_id) VALUES (?, 'b', 'x', 'new', ?, 'h', 'x', ?)",
                (NEW_LETTER, f"word {NEW_UPPER}", uid(0, "4")))
    con.execute("INSERT INTO tacs(tac_id, name, name_key, created_at) VALUES (?, 'pile', 'pile', 'x')", (PILE,))
    con.execute("INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES (?, 'a', 'x')", (PILE,))
    for n in range(PILED):
        con.execute("INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, thread_id, tac_id) VALUES (?, 'b', ?, 'heaped', 'x', 'h', 'x', ?)",
                    (uid(n, "7"), at(f"16:{n // 60:02}:{n % 60:02}"), PILE))
        con.execute("INSERT INTO deliveries(message_id, recipient_id, state, created_at, updated_at) VALUES (?, 'a', 'ACCEPTED', 'x', 'x')", (uid(n, "7"),))
    con.close()
    return topic


def cases(topic):
    """[(name, signer, target, by)] in the order they are asked; the last ones change rows."""
    found = [(target, node, target, None) for node in "apx" for target in ("/tacs", "/tac_check")]
    found += [(target, "a", target, "") for target in ("/tacs", "/tac_check", "/tac_lookup?name=topic", "/tac_search?q=a", f"/tac_messages?tac={topic}")]
    found.append(("/tacs, another key", "a", "/tacs", "b"))

    lookups = ("topic", "TOPIC", " topic ", "topic\x1c", "pic", "t", "o", "many", "many 07", "CAFE\u0301 GRO\u0308SSE", "größe", "한글", "\u1112\u1161\u11ab",
               "\U0001f433", "%", "_", "'", "no such", "Wrong Key", "other", "old tac", "the label", topic, "x" * 200, "x" * 201, "\U0001f433" * 200, "", " ", "\x1f", "\u3000")
    found += [(f"/tac_lookup {ascii(name)[:40]}", "a", f"/tac_lookup?name={quote(name)}", None) for name in lookups]
    found += [(f"/tac_lookup?{query}", "a", f"/tac_lookup?{query}", None) for query in ("", "name=a&name=a", "x=1&x=2&name=topic", "name=topic&x=1", "name=%ff", "name=a+b", "name")]

    texts = ("topic", "TOPIC", "strasse", "straße", "café", "cafe\u0301", "한글", "body of", "%", "_x_", "'", "50%", "end", "\x00", "끝난", "the label", topic[:8], "no such", " ", "", "a" * 500, "a" * 501)
    found += [(f"/tac_search {ascii(text)[:40]}", node, f"/tac_search?q={quote(text)}", None) for text in texts for node in "ab"]
    found += [(f"/tac_search {ascii(text)}", "a", f"/tac_search?q={quote(text)}", None) for text in (NEW_UPPER, NEW_LOWER)]
    found += [(f"/tac_search?{query}", "a", f"/tac_search?{query}", None) for query in (
        "", "limit=x", "q=o&limit=0", "q=o&limit=1", "q=o&limit=200", "q=o&limit=201", "q=o&limit=-1", "q=o&limit=%205%20", "q=o&limit=1_0", "q=o&limit=+5", "q=o&limit=",
        "q=o&limit=x", "q=&limit=x", "q=o&limit=%D9%A3", *CONTROL_LIMITS, *SPACED_LIMITS, "q=o&q=o", f"q=o&tac={topic}", "q=o&tac=", "q=o&tac=topic", f"q=o&tac={MISSING}", f"q=o&tac={uid(1, '5')}", "q=a&tac=labeltac")]
    found += [(f"a pile, {target}", "a", target, None) for target in (
        "/tac_search?q=heaped", *(f"/tac_search?q=heaped&limit={limit}" for limit in (51, 199, 200, 201)),
        f"/tac_messages?tac={PILE}", *(f"/tac_messages?tac={PILE}&limit={limit}" for limit in (51, 199, 200, 201, 1000)))]
    found += [(f"/tac_search by {node}", node, "/tac_search?q=o", None) for node in "cdpx"]

    found += [(f"/tac_messages?tac={tac}", node, f"/tac_messages?tac={tac}", None) for node in "abdpx" for tac in (topic, "labeltac", "oldtac", uid(0, "4"), uid(1, "4"), uid(2, "4"))]
    found += [(f"/tac_messages?{query}", "a", f"/tac_messages?{query}", None) for query in (
        "", "tac=", "tac=topic", f"tac={topic.upper()}", f"tac={MISSING}", f"tac={MISSING}&node=", f"tac={MISSING}&node=b", f"tac={MISSING}&node=a", "tac=%20",
        *(f"tac={topic}&limit={limit}" for limit in ("0", "1", "2", "-5", "200", "201", "9" * 30, "x", "", "1_0", "%35")),
        "tac=&limit=x", "tac=topic&limit=x", f"tac={topic}&tac={uid(0, '4')}", f"tac={topic}&node=", f"tac={topic}&node=b", f"tac={uid(1, '5')}&node=a", f"tac={uid(1, '5')}&node=b")]
    found += [(f"catch up, {query}", node, f"/tac_messages?tac={topic}&{query}", None) for node, query in (
        ("a", "node=a&limit=1"), ("a", "node=a&limit=2"), ("a", "node=a"), ("a", "node=a"), ("b", "node=b"), ("x", "node=x"), ("d", "node=d"))]
    found += [(f"catch up a pile #{n}", "a", f"/tac_messages?tac={PILE}&node=a{limit}", None) for n, limit in enumerate(("", "&limit=1000", "&limit=1000"), 1)]
    return found


def without_ghost(answer):
    """The answer Python gives, without the member that is no node."""
    status, body = answer
    if "tacs" in (body or {}):
        body = {**body, "tacs": [{**t, "member_count": t["member_count"] - (t["tac_id"] == uid(1, "4"))} for t in body["tacs"]]}
    if GHOST in (body or {}).get("members", ()):
        body = {**body, "members": [m for m in body["members"] if m != GHOST]}
    return [status, body]


BAD_LIMIT = [400, {"error": "limit must be an integer from 1 to 200"}]
# {name of a case: the answer Rust must give}; Python must not give it.
INTENDED = {f"/tac_search?{query}": BAD_LIMIT for query in ("limit=x", "q=o&limit=", "q=o&limit=x", "q=&limit=x", "q=o&limit=%D9%A3", *CONTROL_LIMITS)}

if not KNOWS_NEW:
    INTENDED[f"/tac_search {ascii(NEW_LOWER)}"] = [200, {"hits": [{
        "kind": "message", "tac_id": uid(0, "4"), "id": NEW_LETTER, "subject": "new", "body": f"word {NEW_UPPER}", "at": "x"}]}]


def while_locked(side):
    """The answer to a catch-up of a tac that is not there, while another connection holds the
    write lock, and whether it came within LOCKED_LIMIT_SEC."""
    con = sqlite3.connect(side.world.db, isolation_level=None)
    con.execute("BEGIN IMMEDIATE")
    try:
        began = time.monotonic()
        answer = side.get("a", f"/tac_messages?tac={MISSING}&node=a")
        return [answer, time.monotonic() - began < LOCKED_LIMIT_SEC]
    finally:
        con.close()


def asked(prepared, directory, build, rust):
    """([(name, answer, {table the request changed: its rows after it})], the rows at the end, the log, while_locked)"""
    side = Side(prepared, directory, build, rust)
    topic = seed_tacs(side.world.db)
    seen = []
    with side.serving():
        rows = side.table_rows()
        for name, signer, target, by in cases(topic):
            answer = list(side.get(signer, target, by))
            after = side.table_rows()
            seen.append((name, answer, {table: after[table] for table in after if after[table] != rows[table]}))
            rows = after
        locked = while_locked(side)
    return seen, rows, side.log(), locked


def answer_problem(name, python, rust):
    want = INTENDED.get(name, without_ghost(python))
    if name in INTENDED and python == want:
        return "Python gives the intended answer too"
    return "" if rust == want else f"wanted {summary(want)}\n      rust   {summary(rust)}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261223)
    seed = ap.parse_args().seed
    python = harness.python_build("python", ROOT)
    rust = harness.Build("rust", (program("tabd"),), python.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-tacs-compare-") as work:
        work = os.path.realpath(work)
        found = [("the keys of names", key_problem(work, seed))]
        prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
        (ours, rows, _, locked), (theirs, rust_rows, log, rust_locked) = (asked(prepared, os.path.join(work, b.name), b, b is rust) for b in (python, rust))
    for (name, one, changed), (_, two, rust_changed) in zip(ours, theirs):
        found.append((name, answer_problem(name, one, two)))
        found.append((f"{name}: rows", "" if changed == rust_changed else f"python changed {summary(changed)}\n      rust changed   {summary(rust_changed)}"))
        if changed and not name.startswith("catch up"):
            found.append((name, f"a request that only reads changed {list(changed)}"))
    if not any(changed for _, _, changed in ours):
        raise harness.Unmeasured("no catch-up changed a row")
    if unknown := set(INTENDED) - {name for name, *_ in ours}:
        raise harness.Unmeasured(f"no case is named {unknown}")
    found.append(("a tac that is not there, while another writes", "" if locked == rust_locked and rust_locked[1] else f"python {locked}\n      rust   {rust_locked}"))
    found.append(("the start tells of a key that is not of its name", "" if "1 tac(s) have a stored key" in log else log[:600]))
    found.append(("the rows at the end", "" if rows == rust_rows else "the ledgers differ"))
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
