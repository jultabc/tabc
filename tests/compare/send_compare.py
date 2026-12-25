#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd answer POST /send and /send_check.

1. Each case runs on its own copy of one ledger, first as /send_check, then as /send. The two
   servers must give the same answers, and leave the same rows, the same search answers and the
   same doorbell lines. A refusal and a check change no row. INTENDED names the cases where the
   Rust server refuses on purpose what Python stores, drops or refuses with another code.
2. One request sent again, or many at the same time, store a letter once.
3. A server killed while it stores letters leaves each of them whole or not at all.

An id the server chose is written as <new>, a time of a server's own clock as <now>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/send_compare.py
"""

import contextlib
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time

import harness
from cases_send import OLD_TO_A, OLD_TO_B, PREPARATION
from reads_compare import NO_ANSWER, Side, at, summary
from rust_probe import ROOT, program
from serve_compare import OLD_TRACES, exchange, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
KILLS = 200
AT_ONCE, LEFT_ALONE, STORED_WITHIN_SEC = 12, 100, 10
MID = "33333333-3333-4333-8333-333333333333"
CLOSED, ALONE, WITH_PROGRAM, WAITING = (f"{n * 8}-0000-4000-8000-000000000000" for n in "5678")
NO_TAC = "99999999-0000-4000-8000-000000000000"
MOST_BODY, MOST_SUBJECT = 65_536, 1_024
HALF = '"\\ud83d"'
NO_PROGRAM = "DELETE FROM nodes WHERE node_id = 'p';"
PAIR = "44444444-0000-4000-8000-000000000000"
NAMED_ALL = f"""
INSERT INTO nodes(node_id, last_heartbeat_at, registered_at) VALUES ('all', 'x', 'x');
INSERT INTO tacs(tac_id, name, name_key, created_at) VALUES ('{PAIR}', 'pair', 'pair', 'x');
INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{PAIR}', 'a', 'x'), ('{PAIR}', 'all', 'x');
"""
GHOST_OF = "INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{tac}', 'ghost', 'x');"  # no row in nodes
WITH_OTHERS = f"INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{WITH_PROGRAM}', 'b', 'x'), ('{WITH_PROGRAM}', 'd', 'x');"
OTHERS_GONE = "INSERT INTO removed_nodes(node_id, removed_at) VALUES ('b', 'x'), ('c', 'x'), ('d', 'x');"
SEED = f"""
INSERT INTO tacs(tac_id, name, name_key, created_at, closed_at) VALUES
    ('{CLOSED}', 'closed', 'closed', '{at("08:00:00")}', '{at("09:00:00")}'),
    ('{ALONE}', 'alone', 'alone', '{at("08:00:00")}', NULL),
    ('{WITH_PROGRAM}', 'program', 'program', '{at("08:00:00")}', NULL),
    ('{WAITING}', 'waiting', 'waiting', '{at("08:00:00")}', NULL);
INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES
    ('{CLOSED}', 'a', 'x'), ('{CLOSED}', 'b', 'x'), ('{ALONE}', 'a', 'x'), ('{ALONE}', 'x', 'x'),
    ('{WITH_PROGRAM}', 'a', 'x'), ('{WITH_PROGRAM}', 'p', 'x'), ('{WAITING}', 'a', 'x'), ('{WAITING}', 'b', 'x');
"""


def seed(db, old_traces, more):
    """Adds the tacs of SEED, twelve unopened letters from b to d, and one in a tac from b to a."""
    with contextlib.closing(sqlite3.connect(db)) as con:
        if old_traces:
            con.executescript(OLD_TRACES)
        con.executescript(SEED)
        for n in range(13):
            mid, tac, to = f"{n:08x}-1111-4000-8000-000000000000", WAITING if n == 12 else None, "a" if n == 12 else "d"
            con.execute(
                "INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, thread_id, tac_id)"
                " VALUES (?, 'b', ?, ?, 'x', 'h', ?, ?)", (mid, at(f"07:00:{n % 5:02d}"), f"letter {n}", f"thread of {n}", tac))
            con.execute(
                "INSERT INTO deliveries(message_id, recipient_id, state, created_at, updated_at) VALUES (?, ?, ?, 'x', 'x')",
                (mid, to, "CLAIMED" if n % 2 else "ACCEPTED"))
        con.executescript(more)
        con.commit()


def body(raw="", **given):
    """The JSON of a letter from a to b; `given` replaces fields (None: null, ...: left out), and
    `raw` is more JSON text at the end, where a name written again counts."""
    fields = {"from": "a", "to": ["b"], "subject": "subject", "body": "hello", "message_id": MID, **given}
    text = json.dumps({k: v for k, v in fields.items() if v is not ...}, ensure_ascii=False)
    return text if not raw else text[:-1] + ", " + raw + "}"


def cases(topic):
    """{name: the bodies sent one after the other by their `from`}."""
    one = {
        "a letter": body(), "no id": body(message_id=...), "id null": body(message_id=None), "id empty": body(message_id=""),
        "an id that is no uuid": body(message_id="Any text, 한글"),
        "text of every kind": body(subject='제목 "q" | \' \\ \u2028', body="안녕 🐳\n둘째 줄\x01\0end"),
        "priority now": body(priority="now"), "priority batch": body(priority="batch"),
        "a thread": body(thread_id="any thread"), "a thread, empty": body(thread_id=""), "a thread, null": body(thread_id=None),
        "to a and b": body(to=["b", "a"]), "to two": body(to=["d", "b"]), "to a text": body(to="bd"), "to a text of one": body(to="b"),
        "to the word all": body(to="all"), "to one removed": body(to=["b", "x"]), "to an unknown": body(to=["b", "nobody"]),
        "to a program": body(to=["b", "p"]), "to programs twice": body(to=["p", "p"]), "to a removed node": body(to=["x"]),
        "to nobody": body(to=[]), "no to": body(to=...), "to the same twice": body(to=["b", "b"]), "to all": body(to=["all"]),
        "to all and one": body(to=["all", "b"]), "to c, who waits": body(to=["c"]), "to c twice": body(to=["c", "c"]), "to b and c": body(to=["b", "c"]),
        "from d to b, who waits": body(**{"from": "d"}), "from d to b and a": body(**{"from": "d"}, to=["b", "a"]),
        "from a program": body(**{"from": "p"}, to=["a"]), "from a removed node": body(**{"from": "x"}),
        "a reply": body(**{"from": "b"}, to=["a"], reply_to=OLD_TO_B, thread_id="ignored"),
        "a reply, short": body(**{"from": "b"}, to=["a"], reply_to=OLD_TO_B[:8]), "a reply, upper case": body(reply_to="0000000C-1111", thread_id="ignored"),
        "a reply to one unseen": body(**{"from": "b"}, to=["a"], reply_to=OLD_TO_A), "a reply to none": body(reply_to="77777777"),
        "a reply, too short": body(reply_to="1234567"), "a reply, empty": body(reply_to=""), "a reply, null": body(reply_to=None),
        "a reply, a number": body(reply_to=5), "a reply, a list": body(reply_to=["11111111"]),
        "a reply, ambiguous": body(**{"from": "b"}, to=["a"], reply_to="0000000"  + "0"), "a tac": body(tac=topic), "a tac, to not looked at": body(tac=topic, to=5),
        "a tac, null": body(tac=None), "a tac by its name": body(tac="topic"), "a tac, blank": body(tac=" "), "a tac that is none": body(tac=NO_TAC),
        "a tac, upper case": body(tac=topic.upper() + "A"), "a tac that is closed": body(tac=CLOSED), "a tac of its own": body(tac=ALONE),
        "a tac that waits": body(tac=WAITING), "a tac, a number": body(tac=5),
        "everyone": body(broadcast=True), "everyone, to not looked at": body(broadcast=True, to={"b": 1}), "not everyone": body(broadcast=False),
        "everyone, null": body(broadcast=None), "everyone and a tac": body(broadcast=True, tac=topic),
        "everyone from d": body(**{"from": "d"}, broadcast=True), "everyone from a program": body(**{"from": "p"}, broadcast=True),
        "body missing": body(body=...), "body null": body(body=None), "body empty": body(body=""), "body blank": body(body=" \n\x1f\u3000"),
        "body, a zero-width mark": body(body="\u200b"), "body a number": body(body=5), "body true": body(body=True), "body a list": body(body=[]),
        "body an object": body(body={}), "body the largest": body(body="가" * 21845 + "m"), "body too large": body(body="m" * (MOST_BODY + 1)),
        "subject missing": body(subject=...), "subject null": body(subject=None), "subject empty": body(subject=""), "subject blank": body(subject="\t"),
        "subject the largest": body(subject="s" * MOST_SUBJECT), "subject too large": body(subject="s" * (MOST_SUBJECT + 1)),
        "body and subject wrong": body(body=5, subject=5), "body blank, subject too large": body(body=" ", subject="s" * 2000),
        **{f"half a pair in {n}": body(f'"{n}": {HALF}') for n in ("body", "subject", "to", "tac", "priority", "message_id", "reply_to", "thread_id", "expires_at", "from", "other")},
        "half a pair in a list": body(f'"to": ["b", {HALF}]', tac=topic), "half a pair, body a number": body(f'"to": {HALF}', body=5),
        "half a pair, body null": body(f'"to": {HALF}', body=None), "a field twice": body('"body": "second"'),
        "expires": body(expires_at="2030-01-01T00:00:00+09:00"), "expires, a blank and no seconds": body(expires_at="2030-01-01 00:00Z"),
        "expires, a fraction": body(expires_at="2030-01-01T00:00:00.999999999-00:30"), "expires, past": body(expires_at="2020-01-01T00:00:00Z"),
        "expires, empty": body(expires_at=""), "expires, null": body(expires_at=None), "expires, no zone": body(expires_at="2030-01-01T00:00:00"),
        "expires, words": body(expires_at="soon"), "expires, no such day": body(expires_at="2030-02-29T00:00:00Z"),
        "expires wrong, from a removed node": body(**{"from": "x"}, expires_at="soon"),
        "sent as another": body(**{"from": "b"}).replace('"b"', '"c"', 1), "no from": body(**{"from": ...}), "from a number": body(**{"from": 5}),
        "not JSON": "hello", "not an object": "[1]", "no body at all": "", "a body in another encoding": body(subject="\ufffd"),
        "an unknown field": body(other=1), "a large number unused": body('"other": 1e999'),
    }
    found = {name: (text,) for name, text in one.items()}
    found.update({
        "the same twice": (body(), body()),
        "the same id, another body": (body(), body(body="other")), "the same id, another subject": (body(), body(subject="other")),
        "the same id, another priority": (body(), body(priority="now")), "the same id, another thread": (body(), body(thread_id="t")),
        "the same id, another expiry": (body(), body(expires_at="2030-01-01T00:00:00Z")), "the same id, another recipient": (body(), body(to=["d"])),
        "the same id, a reply": (body(), body(reply_to="0000000c")), "the same id, now a reply": (body(thread_id="thread of 12"), body(reply_to="0000000c")), "the same id, other order": (body(to=["b", "d"]), body(to=["d", "b"])),
        "the same id, then to the same twice": (body(), body(to=["b", "b"])), "the same id, then a tac": (body(), body(tac=topic)),
        "the same id, then everyone": (body(to=["b", "c", "d"], tac=None), body(broadcast=True)),
        "the same id, then blocked": (body(**{"from": "d"}, to=["a"]), body(**{"from": "d"}, to=["b"])),
        "the same id from another": (body(), body(**{"from": "c"})), "the id of an old letter": (body(message_id=OLD_TO_A),),
    })
    return found


# Where Rust refuses on purpose: the field that is written, its JSON, and the code of the refusal
# (or its sentence, for one without a code).
TYPE, VALUE, TAC_ID = "FIELD_TYPE_INVALID", "FIELD_VALUE_INVALID", "TAC_ID_INVALID"
INTENDED = (
    *(("priority", raw, VALUE) for raw in ('"x"', '""', '"NEXT"')), *(("priority", raw, TYPE) for raw in ("5", "null", "[]")),
    *(("message_id", raw, TYPE) for raw in ("5", "true", "[]", "0")), *(("thread_id", raw, TYPE) for raw in ("5", "[]", "false")),
    *(("expires_at", raw, TYPE) for raw in ("0", "5", "{}")),
    *(("to", raw, TYPE) for raw in ("5", "null", "true", '{"b": 1}', '["b", 5]', "[5]", "[null]")),
    *(("tac", raw, TAC_ID) for raw in ('""', "0", "false", "[]", "{}")),
    *(("broadcast", raw, TYPE) for raw in ('"no"', '""', "0", "1", "1e999", "[0]", "[]", "{}")),
    *(("expires_at", f'"{text}"', "malformed expiry") for text in (
        "20300101T000000Z", "2030-W01-1T00:00Z", "2030-01-01x00:00:00Z", "2030-01-01T00:00:00,5Z", "2030-01-01T00+00:00",
        "2030-01-01T00:00:00+09:00:30", "0001-01-01T00:00:00+09:00", "9999-12-31T23:59:59-00:01")),
)


def intended(topic):
    """{name: (body, code, status of /send)}. The tac cases of a sender that is no member are here too."""
    found = {f"{field} is {raw}": (body(f'"{field}": {raw}'), code, 400) for field, raw, code in INTENDED}
    found["no member of the tac"] = (body(**{"from": "c"}, tac=topic), "TAC_NOT_MEMBER", 403)
    found["a tac with a program alone"] = (body(tac=WITH_PROGRAM), f"tac '{WITH_PROGRAM}': no valid members once the sender is excluded", 400)
    found["no member of a closed tac"] = (body(**{"from": "c"}, tac=CLOSED), "TAC_NOT_MEMBER", 403)
    found["tac empty and everyone"] = (body('"tac": ""', broadcast=True), TAC_ID, 400)
    found["NaN unused"] = (body('"other": NaN'), "a node may send only as itself", 403)
    found["half a pair in an unused name"] = (body('"\\ud83d": 1'), "a node may send only as itself", 403)
    return found


def spool_lines(world):
    lines = []
    for name in sorted(os.listdir(world.spool)) if os.path.isdir(world.spool) else []:
        if name != time.strftime("%Y%m%d", time.gmtime()) + ".jsonl":  # the servers run with TZ=UTC
            raise harness.Unmeasured(f"unexpected doorbell file: {name}")
        with open(os.path.join(world.spool, name), encoding="utf-8") as fh:
            lines += [json.loads(line) for line in fh]
    return lines


def found_words(db):
    """The messages the search table gives for some words."""
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
        ask = "SELECT m.id FROM messages_fts f JOIN messages m ON m.rowid = f.rowid WHERE messages_fts MATCH ? ORDER BY m.id"
        return {word: [r[0] for r in con.execute(ask, (f'"{word}"',))] for word in ("hello", "안녕", "subject", "제목")}


class Senders:
    """Runs cases against one build, each on a fresh copy of the prepared state."""

    def __init__(self, prepared, work, build, rust):
        self.prepared, self.work, self.build, self.rust, self.runs = prepared, work, build, rust, 0

    @contextlib.contextmanager
    def side(self, old_traces=False, more="", env=None):
        self.runs += 1
        side = Side(self.prepared, os.path.join(self.work, f"{self.build.name}{self.runs}"), self.build, self.rust, seeded=False)
        side.world.server_env = env or {}
        seed(side.world.db, old_traces, more)
        shutil.rmtree(side.world.spool)  # the lines of the preparation
        with side.serving():
            yield side

    def post(self, side, path, text):
        if self.rust:
            side.world.epoch = int(time.time())
        try:
            sender = json.loads(text)["from"]
        except (ValueError, TypeError, KeyError):
            sender = "a"
        sender = sender if sender in tuple("abdpxc") else "a"
        if text == body(**{"from": "b"}).replace('"b"', '"c"', 1):
            sender = "b"  # signed by b, sent as c
        return exchange(side.world.port, [signed(side.world, sender, "POST", path, text)])

    def observe(self, texts, **state):
        """Everything one case leaves: answers, whether checks and refusals wrote, rows, lines."""
        with self.side(**state) as side:
            before = side.table_rows()
            check = self.post(side, "/send_check", texts[0])
            clean = side.table_rows() == before and not spool_lines(side.world)
            answers = []
            for text in texts:
                was = side.table_rows()
                answers.append(self.post(side, "/send", text))
                if answers[-1][0] != 200 and side.table_rows() != was:
                    clean = False
            seen = {"check": check, "answers": answers, "rows": side.table_rows(), "rings": spool_lines(side.world), "words": found_words(side.world.db)}
            text = json.dumps(side.clean(json.loads(json.dumps(seen))), ensure_ascii=False)
            for _, answer in answers:
                new = (answer or {}).get("id")
                if isinstance(new, str) and new not in "".join(texts):
                    text = text.replace(new, "<new>")
            seen = json.loads(text)
            for values in (*seen["rows"].values(), *seen["words"].values()):
                (values or []).sort(key=json.dumps)
            return {**seen, "clean": clean}


def differing(python, rust):
    """Why two observations differ, or ""."""
    for part in ("check", "answers", "rings", "words", "rows"):
        if python[part] != rust[part]:
            if part == "rows":
                table = next(t for t in rust[part] if python[part].get(t) != rust[part][t])
                return f"table {table}: python {summary(python[part][table])}\n      rust   {summary(rust[part][table])}"
            return f"{part}: python {summary(python[part])}\n      rust   {summary(rust[part])}"
    return "" if python["clean"] and rust["clean"] else f"a check or a refusal wrote: python {not python['clean']}, rust {not rust['clean']}"


def equal_cases(python, rust, topic):
    """[(name, problem)] of part 1."""
    found = []
    all_cases = cases(topic)
    for name, texts in all_cases.items():
        found.append((name, differing(python.observe(texts), rust.observe(texts))))
    for name in ("to all", "everyone", "a letter"):
        found.append((f"{name}, no program node", differing(*(b.observe(all_cases[name], more=NO_PROGRAM) for b in (python, rust)))))
    for name in ("a letter", "a tac", "everyone", "a reply", "the same twice", "from d to b, who waits"):
        found.append((f"{name}, the parts of older versions", differing(*(b.observe(all_cases[name], old_traces=True) for b in (python, rust)))))
    switch = {"TABC_DOORBELL_FAIL": "1"}
    found.append(("the doorbell has no directory", unnamed_spool(python, rust)))
    found.append(("the doorbell fails", differing(*(b.observe(all_cases["a letter"], env=switch) for b in (python, rust)))))
    for name, (text, code, status) in intended(topic).items():
        was, now = python.observe((text,)), rust.observe((text,))
        found.append((name, refusal_problem(was, now, code, status)))
    return found


def refusal_problem(python, rust, code, status):
    """Why Rust does not refuse with this code where Python does something else, or ""."""
    (got, answer), (checked, preview) = rust["answers"][0], rust["check"]
    codes = {(a or {}).get("code") or (a or {}).get("error") for a in (answer, preview)}
    if (got, codes) != (status, {code}) or not rust["clean"]:
        return f"wanted {status} {code}: {summary(answer)}, check {summary(preview)}, clean {rust['clean']}"
    if status == 403 and code.isupper() and answer.get("msg") != answer.get("error"):
        return f"no msg: {summary(answer)}"
    if code != "a node may send only as itself" and (checked, preview.get("would_send")) != (200, False):
        return f"check {checked} {summary(preview)}"
    return "" if python["answers"] != rust["answers"] else "Python gives the same answer: not a difference"


def unnamed_spool(python, rust):
    """Why a doorbell directory without a name is not a failed doorbell to both, or ""."""
    seen = [sender.observe((body(),), env={"TABC_DOORBELL_SPOOL": ""})["answers"][0] for sender in (python, rust)]
    for _, answer in seen:
        answer["info"]["doorbell_err"] = bool(answer["info"]["doorbell_err"])
    return "" if seen[0] == seen[1] and seen[0][1]["info"]["doorbell_ok"] is False else f"python {seen[0]}, rust {seen[1]}"


def unwritable_spool(python, rust):
    """Why a doorbell that cannot be written changes more than the answer's doorbell fields, or ""."""
    seen = []
    for sender in (python, rust):
        with sender.side() as side:
            with open(side.world.spool, "w", encoding="ascii"):
                pass  # a file where the directory should be
            status, answer = sender.post(side, "/send", body())
            info = answer["info"]
            seen.append((status, info["recipients"], info["doorbell_ok"], bool(info["doorbell_err"]), len(side.table_rows()["messages"])))
    return "" if seen[0] == seen[1] and seen[0][2] is False else f"python {seen[0]}, rust {seen[1]}"


def one_named_all(python, rust, given, more, spread):
    """Why a letter whose only recipient is a node with the name "all" does not go to it alone from
    Rust, or from Python not to `spread` (nobody: refused), or ""."""
    seen = []
    for sender in (python, rust):
        observed = sender.observe((given,), more=NAMED_ALL + more)
        (checked, preview), (status, _) = observed["check"], observed["answers"][0]
        to = sorted(d["recipient_id"] for d in observed["rows"]["deliveries"] if d["message_id"] == MID)
        rung = [line["recipient"] for line in observed["rings"]]
        seen.append((checked, preview["would_send"], preview.get("recipients"), status, to, rung, observed["clean"]))
    alone = (200, True, ["all"], 200, ["all"], ["all"], True)
    wide = (200, True, spread, 200, spread, [",".join(spread)], True) if spread else (200, False, None, 400, [], [], True)
    good = seen == [wide, alone]
    return "" if good else f"python {seen[0]}, rust {seen[1]}"


def past_a_program(python, rust):
    """Why a letter to a tac with a program node does not go to the other members alone from Rust,
    or why Python does not refuse it, or ""."""
    seen = []
    for sender in (python, rust):
        observed = sender.observe((body(tac=WITH_PROGRAM, to=...),), more=WITH_OTHERS)
        (checked, preview), (status, answer) = observed["check"], observed["answers"][0]
        to = sorted(d["recipient_id"] for d in observed["rows"]["deliveries"] if d["message_id"] == MID)
        rung = [line["recipient"] for line in observed["rings"]]
        seen.append((checked, preview["would_send"], preview.get("recipients"), status, answer.get("info", {}).get("recipients"), to, rung, observed["clean"]))
    good = seen == [(200, False, None, 400, None, [], [], True), (200, True, ["b", "d"], 200, ["b", "d"], ["b", "d"], ["b,d"], True)]
    return "" if good else f"python {seen[0]}, rust {seen[1]}"


def no_node_but_the_sender(python, rust):
    """Why a tac whose other members have no row in nodes is not refused with 400 and no change by
    both, each with its own sentence, or ""."""
    seen, given = [], body(tac=ALONE, to=...)
    for sender in (python, rust):
        observed = sender.observe((given,), more=GHOST_OF.format(tac=ALONE))
        (checked, preview), (status, answer) = observed["check"], observed["answers"][0]
        seen.append((checked, preview["would_send"], preview["error"], status, answer["error"], observed["clean"]))
    said = ("no valid recipients", f"tac '{ALONE}': no valid members once the sender is excluded")
    good = seen == [(200, False, text, 400, text, True) for text in said]
    return "" if good else f"python {seen[0]}, rust {seen[1]}"


def sent_again(python, rust):
    """Why one request without an id, sent twice, is not two letters to Python and one to Rust, or
    why the same letter signed a second later is not another one, or ""."""
    counts = []
    for sender in (python, rust):
        with sender.side() as side:
            if sender.rust:
                side.world.epoch = int(time.time())
            before = len(side.table_rows()["messages"])
            for skew in (0, 0, 1):
                exchange(side.world.port, [signed(side.world, "a", "POST", "/send", body(message_id=...), skew=skew)])
                counts.append(len(side.table_rows()["messages"]) - before)
            counts.append(len(spool_lines(side.world)))
    return "" if counts == [1, 2, 3, 3, 1, 1, 2, 2] else f"letters after each request, and lines: {counts}"


def without_waiting(python, rust):
    """Why letters of clients that reset the connection as soon as all is sent are lost by Rust
    where Python stores them all, or "". Where Python loses some too, prints that they are not
    compared and returns None."""
    stored = []
    for sender in (python, rust):
        with sender.side() as side:
            if sender.rust:
                side.world.epoch = int(time.time())
            before = len(side.table_rows()["messages"])
            for n in range(LEFT_ALONE):
                raw = signed(side.world, "a", "POST", "/send", body(message_id=f"{n:08x}-4444-4000-8000-000000000000"))
                with socket.create_connection(("127.0.0.1", side.world.port)) as s:
                    s.sendall(raw)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            until = time.monotonic() + STORED_WITHIN_SEC
            while (now := len(side.table_rows()["messages"]) - before) < LEFT_ALONE and time.monotonic() < until:
                time.sleep(0.2)
            stored.append(now)
    counts = f"stored of {LEFT_ALONE}: python {stored[0]}, rust {stored[1]}"
    if stored[0] != LEFT_ALONE:
        print(f"NOT COMPARED  clients that do not wait for the answer: {counts}")
        return None
    return counts if stored[1] != LEFT_ALONE else ""


def at_once(rust, name, texts, letters):
    """Sends texts at the same moment; returns why not exactly `letters` new messages came, or ""."""
    with rust.side() as side:
        before = len(side.table_rows()["messages"])
        rust.post(side, "/send_check", texts[0])
        side.world.epoch = int(time.time())
        raw = [signed(side.world, "a", "POST", "/send", text) for text in texts]
        start, answers = threading.Barrier(len(texts)), []

        def one(request):
            start.wait()
            answers.append(exchange(side.world.port, [request]))

        threads = [threading.Thread(target=one, args=(r,)) for r in raw]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        after, rings = len(side.table_rows()["messages"]), len(spool_lines(side.world))
    good = after - before == letters == rings and all(status == 200 for status, _ in answers)
    return "" if good else f"{name}: {after - before} stored, {rings} rung, answers {summary(answers)}"


def killed(rust):
    """Kills servers while they store letters, but for the first, which shows how long a letter
    takes; returns why a letter is there in part, or ""."""
    cut = whole = 0
    took = None
    with rust.side() as side:
        world = side.world
    tabd = world.server.tabd
    for number in range(KILLS):
        port = harness.server_harness.free_port()
        world.port = port
        process = subprocess.Popen([*tabd, "--port", str(port)], env=world._env(world.server, "server", {}), stdout=subprocess.PIPE, text=True)
        while "listening" not in (line := process.stdout.readline()):
            if not line:
                raise harness.Unmeasured(f"the server did not start again after {number} kills")
        world.epoch = int(time.time())
        mid = f"{number:08x}-2222-4000-8000-000000000000"
        text = body(message_id=mid, to=["b", "d"], body="word " * 12_000)
        answer = []
        sending = threading.Thread(target=lambda: answer.append(exchange(port, [signed(world, "a", "POST", "/send", text)])))
        began = time.monotonic()
        sending.start()
        if took is None:
            sending.join()
            took = time.monotonic() - began
        else:
            time.sleep(harness.kill_after(took, number))
        process.kill()
        process.wait()
        process.stdout.close()
        sending.join()
        with contextlib.closing(sqlite3.connect(world.db)) as con:
            message = con.execute("SELECT rowid FROM messages WHERE id = ?", (mid,)).fetchone()
            deliveries = con.execute("SELECT count(*) FROM deliveries WHERE message_id = ?", (mid,)).fetchone()[0]
            searched = con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH 'word'").fetchone()[0]
        whole += message is not None
        cut += message is None
        if deliveries != (2 if message else 0) or searched != whole:
            return f"kill {number}: message {message}, {deliveries} deliveries, {searched} in the search of {whole}"
        if answer[0][0] == 200 and not message:
            return f"kill {number}: answered 200 and is not there"
    if not cut or whole < 2:
        raise harness.Unmeasured(f"of {KILLS - 1} kills {cut} came before the letter was stored; one took {took:.4f} s")
    return ""


def main():
    python_build = harness.python_build("python", ROOT)
    rust_build = harness.Build("rust", (program("tabd"),), python_build.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-send-compare-") as work:
        work = os.path.realpath(work)
        prepared = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION)
        with contextlib.closing(sqlite3.connect(prepared.db)) as con:
            topic = con.execute("SELECT tac_id FROM tacs WHERE name = 'topic'").fetchone()[0]
        python, rust = Senders(prepared, work, python_build, False), Senders(prepared, work, rust_build, True)
        found = equal_cases(python, rust, topic)
        found.append(("a doorbell that cannot be written", unwritable_spool(python, rust)))
        for name, given, more, spread in (
            ("a tac with the node all", body(tac=PAIR, to=...), "", []),
            ("a tac with the node all, no program node", body(tac=PAIR, to=...), NO_PROGRAM, ["all", "b", "c", "d"]),
            ("everyone is the node all", body(broadcast=True), OTHERS_GONE, []),
        ):
            found.append((name, one_named_all(python, rust, given, more, spread)))
        found.append(("a tac with a program among others", past_a_program(python, rust)))
        found.append(("a tac whose other members are no nodes", no_node_but_the_sender(python, rust)))
        ghost = GHOST_OF.format(tac=topic)
        found.append(("a tac with a member that is no node", differing(*(b.observe((body(tac=topic, to=...),), more=ghost) for b in (python, rust)))))
        found.append(("a request without an id, sent again", sent_again(python, rust)))
        found.append(("clients that do not wait for the answer", without_waiting(python, rust)))
        found.append(("one id at the same time", at_once(rust, "one id", [body()] * AT_ONCE, 1)))
        found.append(("one signature at the same time", at_once(rust, "one signature", [body(message_id=...)] * AT_ONCE, 1)))
        others = [body(message_id=f"{n:08x}-3333-4000-8000-000000000000") for n in range(AT_ONCE)]
        found.append(("many letters at the same time", at_once(rust, "many", others, AT_ONCE)))
        found.append(("a server killed while it stores", killed(rust)))
    found = [(name, problem) for name, problem in found if problem is not None]
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong, {len(intended(topic))} intended differences")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
