#!/usr/bin/env python3
"""Compare `tabm codex-…` and `tabd admin codex-…`, the commands for the threads of Codex.

1. Every phase, owner and command, with and without a text that waits, a refusal and the option that
   confirms: the exit code, the words, the ledger of receipts, the owners and the diary. Where our text
   is in the queue Python has the thread held, and Rust changes nothing.
2. What is shown of the threads and of the diary, with every option, and what is wrong with an option.
3. A thread that one program left unknown is given up with the other, and the next letter is told once.
4. Our text is in the queue: the command changes nothing, and the doorbell finds it and notes one bell.
5. Something cannot be read, asked or written: nothing is changed, and the command says why.
6. The commands are given while a doorbell works: no text is put there twice, and the last is told.

A value in the diary that is no text is written as Python writes it by the one and as JSON by the other.
The app-server is made up here. Every ledger is in a new temporary directory.
Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/codex_admin_compare.py
"""

import contextlib
import itertools
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ProcessPoolExecutor

from codex_compare import OTHER_HOME, PYTHON, RUST, THREADS, Threads, problems_of, with_routes
from doorbell_compare import EXIT_OK, EXIT_UNMEASURED, EXIT_WRONG, LIMIT_SEC, wait, without_end
from harness import Unmeasured
from rust_probe import ROOT

BY_PYTHON, BY_RUST = (sys.executable, "-m", "tabus.admin"), (RUST[0], "admin")
AT_ONCE = 12
TABLES = os.path.join(ROOT, "rust", "tabc-core", "src", "codex_receipts.sql")
PHASES = ("NEW", "IDLE", "ADD_INTENT", "UPDATE_INTENT", "DELETE_INTENT", "HELD", "GONE", "LEGACY", "UNKNOWN", None)
OWNERS = ("own", "other", "gone", None)
NOTED_AT = 1_790_000_000.25
BUSY_SEC = 5  # BUSY_WAIT of kept_ledger.rs
STARTED_SEC = 1.5  # by then a command waits for the ledger, and less than BUSY_SEC
REPEATED = 12
# What goes wrong beside the commands, and whether Codex takes the text before the next letter.
HAPPENS = ((None, True), (("queue/add", "refuse"), True), (("queue/update", "refuse"), False), (("queue/add", "done"), True))
# A command, whether its thread's text waits in the queue, and the options that confirm.
GIVEN = {
    "resolve": ("codex-resolve", False, ()),
    "resolve, confirmed": ("codex-resolve", False, ("--confirm-idle",)),
    "resolve, waits": ("codex-resolve", True, ()),
    "resolve, waits, confirmed": ("codex-resolve", True, ("--confirm-idle",)),
    "retry": ("codex-retry", False, ()),
    "release": ("codex-release", False, ()),
    "take": ("codex-take", False, ()),
    "take, confirmed": ("codex-take", False, ("--yes",)),
}
# The words that both begin with; what follows them is not the same.
ALIKE = ("cannot be seen from here.", " released", " -> IDLE", " -> GONE")
TWICE = "told twice"
WAITS, NOT_THERE = "the text waits in the queue, and nothing was changed", "the text is not in the queue, and nothing was changed"


def ordered(world, program, *words, limit=LIMIT_SEC):
    """The exit code of a command, and what it printed."""
    done = subprocess.run([*program, *words], env=world.env(), cwd=world.dir, capture_output=True, text=True, timeout=limit, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout, done.stderr


def of_thread(program, command, thread, *more):
    return (command, thread, *more) if program == BY_PYTHON else (command, "--thread", thread, *more)


def filled(work, name, waits):
    """A state directory with a thread for each phase, owner, text that waits and refusal; returns it and the threads."""
    world, threads = Threads(work, name), {}
    with contextlib.closing(sqlite3.connect(world.receipts)) as con, open(TABLES, encoding="utf-8") as fh:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(fh.read())
        os.makedirs(world.owners)
        for n, (phase, owner, is_held, is_refused) in enumerate(itertools.product(PHASES, OWNERS, (0, 1), (0, 1))):
            thread = f"0a1b2c3d-0000-4000-8000-{n:012x}"
            threads[thread] = (phase, owner)
            if owner:
                with open(os.path.join(world.owners, thread), "w", encoding="utf-8") as record:
                    record.write({"own": world.home, "other": work, "gone": OTHER_HOME}[owner])
            if phase is None:
                continue
            held = (1, "tabc-held", NOTED_AT, "item0", "hash") if is_held else (None,) * 5
            intent = (1 if is_held and n % 3 else 2, 1, f"tabc-{n}", NOTED_AT, "add")
            refusal = ("REFUSED", "hash", NOTED_AT) if is_refused else (None,) * 3
            con.execute(
                "INSERT INTO codex_threads(thread_id, phase, held_item_seq, held_client_msg_id, held_added_at, submission_id, body_hash,"
                " intent_item_seq, intent_version, intent_client_msg_id, intent_added_at, intent_reason, noted, refused_hash, refused_at,"
                " next_item_seq, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 3, ?)",
                (thread, phase, *held, *intent, *refusal, NOTED_AT))
            con.execute("INSERT INTO codex_thread_nodes(thread_id, node_id) VALUES (?, 'a')", (thread,))
            for item in (1, 2):
                con.execute(
                    "INSERT INTO codex_item_versions VALUES (?, ?, 1, ?, NULL, 'text', '{\"a\": 1}', 'intent', ?)",
                    (thread, item, f"tabc-{n}", NOTED_AT))
            con.execute("INSERT INTO codex_thread_events(thread_id, kind, detail, at) VALUES (?, 'NOTED', NULL, ?)", (thread, NOTED_AT))
            if waits:
                world.codex.put(thread, "other", "other")
                world.codex.put(thread, f"tabc-{n}", "text")
        con.commit()
    return world, threads


def kept_of(world, thread=None):
    """The rows of a thread, or of all, with the owners."""
    names = ("codex_threads", "codex_thread_nodes", "codex_item_versions", "codex_thread_events")
    rows = {name: [row for row in world.rows(f"SELECT * FROM {name}") if thread in (None, row["thread_id"])] for name in names}
    for row in rows["codex_threads"]:
        row.pop("updated_at")
    owners = {}
    for name in os.listdir(world.owners):
        with open(os.path.join(world.owners, name), encoding="utf-8") as fh:
            owners[name] = fh.read()
    return rows, owners


def hand_over(world, thread, owner):
    """The record of the owner of a thread has this home, or is gone."""
    path = os.path.join(world.owners, thread)
    if owner is None:
        os.unlink(path)
        return
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(owner)


def diary_size(world):
    return os.path.getsize(world.diary) if os.path.exists(world.diary) else 0


def words_of(world, out, err):
    said = (out + err).replace(world.home, "HOME")
    for end in ALIKE:
        head, found, _ = said.partition(end)
        said = head + found
    return said.strip()


def every_thread(work, name):
    """One command for every thread, given by Python in one state directory and by Rust in another."""
    command, waits, more = GIVEN[name]
    found, checks, resolved = [], [], 0
    worlds = {}
    try:
        for program in (BY_PYTHON, BY_RUST):
            worlds[program], threads = filled(work, f"every {name} {program[-1]}", waits)
        for thread, (phase, owner) in threads.items():
            title = f"{name}, {phase}, {owner}"
            is_unknown = command == "codex-resolve" and (phase, owner) == ("UNKNOWN", "own")
            before = kept_of(worlds[BY_RUST], thread)
            answers = {p: ordered(world, p, *of_thread(p, command, thread, *more)) for p, world in worlds.items()}
            (code, *said), (rust_code, *rust_said) = answers[BY_PYTHON], answers[BY_RUST]
            checks.append((f"{title}: exit {code} and {rust_code}: {rust_said}", code == rust_code))
            if is_unknown and more and not waits:
                checks.append((f"{title}: no word of the mail: {rust_said}", TWICE in rust_said[0]))
            if not is_unknown or (more and not waits):
                said, rust_said = (words_of(worlds[p], *one) for p, one in ((BY_PYTHON, said), (BY_RUST, rust_said)))
                checks.append((f"{title}: {said!r} and {rust_said!r}", said == rust_said))
            else:
                words = (WAITS, "tabm codex-resolve") if waits else (NOT_THERE, TWICE)
                checks.append((f"{title}: {rust_said}", all(one in rust_said[0] for one in words)))
            if code or is_unknown and not (more and not waits):
                checks.append((f"{title}: something was changed", kept_of(worlds[BY_RUST], thread) == before))
            resolved += is_unknown
        told = {p: world.told() for p, world in worlds.items()}
        if waits:
            # Python has these held.
            for one, part in itertools.product(told.values(), ("threads", "nodes", "versions", "events")):
                one[part] = [row for row in one[part] if threads[row["thread_id"]] != ("UNKNOWN", "own")]
            for record in told[BY_PYTHON]["diary"]:
                record["phase_after"] = "UNKNOWN"
        for part, value in told[BY_PYTHON].items():
            checks.append((f"{name}: the {part} differ", value == told[BY_RUST].get(part)))
        if command == "codex-resolve" and not resolved:
            raise Unmeasured("no thread was to be resolved")
    finally:
        for world in worlds.values():
            world.close()
    return problems_of("every thread", checks)


def as_json(line):
    """A line of Python's with the values that are no text written as JSON."""
    return line.replace("=True", "=true").replace("=False", "=false").replace("=None", "=null")


def shown(work):
    """What is shown of the threads and of the diary, for one state directory."""
    world, _ = filled(work, "shown", False)
    checks = []
    try:
        world.route_all()
        world.letter("a")
        world.one_round(RUST)
        thread = THREADS[0]
        ordered(world, BY_RUST, "codex-release", "--thread", "0a1b2c3d-0000-4000-8000-000000000010")
        with open(world.diary, encoding="utf-8") as fh:
            lines = fh.read()
        records = [{"at": f"2026-12-0{n}T01:02:03.000Z", "event": "made up", "thread": thread, "is_so": True, "at_all": None, "round": n} for n in range(1, 6)]
        for n, record in enumerate(records[:3]):
            with open(f"{world.diary}.{3 - n}", "w", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        with open(world.diary, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(record) + "\n" for record in records[3:]) + lines + "{not whole\n")
        before = kept_of(world)
        for words in ((), ("--events", "0"), ("--events", "1"), ("--events=99",)):
            python, rust = (ordered(world, program, "codex-status", *words) for program in (BY_PYTHON, BY_RUST))
            checks.append((f"status {words}: {python} and {rust}", python == rust and python[0] == 0 and thread in rust[1]))
        many = 0
        for words in (
            (), ("--limit", "0"), ("--limit", "2"), ("--limit", "9999"), ("--thread", thread), ("--thread", thread, "--limit=1"), ("--thread", "x"), ("--thread", THREADS[1].upper()),
            ("--since", "2026-12-03"), ("--since", "2026-12-03T01"), ("--since", "2026-12-03T01:02:03", "--limit", "0"), ("--since", "2026-12-03T01:02:03.001Z"), ("--since", "2099-01-01", "--limit", "0"),
        ):
            (code, out, err), (rust_code, rust_out, rust_err) = (ordered(world, program, "codex-diag", *words) for program in (BY_PYTHON, BY_RUST))
            unread = "1 lines could not be read\n" if code == 0 else err
            checks.append((f"diary {words}: {(code, out, err)} and {(rust_code, rust_out, rust_err)}", (code, as_json(out), unread) == (rust_code, rust_out, rust_err)))
            many = max(many, len(out.splitlines()))
        if many < len(records) + 2:
            raise Unmeasured(f"only {many} records were shown")
        for words in (
            ("codex-status", "--events", "-1"), ("codex-status", "--events", "x"), ("codex-status", "more"), ("codex-diag", "--limit", "1.5"), ("codex-diag", "--since", "yesterday"),
            ("codex-diag", "--since", "2026-02-30"), ("codex-diag", "--limit"), ("codex-resolve",), ("codex-retry", "--thread"), ("codex-release", "--thread", thread, "--yes"),
            ("codex-take", "--confirm-idle", "--thread", thread), ("codex-other",),
        ):
            code, out, err = ordered(world, BY_RUST, *words)
            checks.append((f"{words}: exit {code}, {err}", code == 2 and not out and "usage: " in err and "error: " in err))
        checks.append(("showing changed something", kept_of(world) == before))
    finally:
        world.close()
    return problems_of("shown", checks)


def given_up(work, left_by, given_by):
    """A text that one doorbell lost is given up with the command of the other."""
    world, thread = with_routes(work, f"given up {left_by[-1]} {given_by[-1]}", a=1), THREADS[0]
    codex = world.codex
    try:
        codex.faults = {"queue/add": "close"}
        world.one_round(left_by)
        world.one_round(left_by)
        checks = [("it is unknown", world.phases()[thread] == "UNKNOWN")]
        answer = ordered(world, given_by, *of_thread(given_by, "codex-resolve", thread, "--confirm-idle"))
        checks += [(f"it is given up: {answer}", answer[0] == 0 and world.phases()[thread] == "IDLE")]
        world.letter("a")
        for _ in range(2):
            world.one_round(left_by)
        waiting = [one["input"][0]["text"] for one in codex.queues[thread]]
        checks.append((f"the next letter is told once: {waiting}", len(waiting) == 1 and "2 unread" in waiting[0]))
    finally:
        world.close()
    return problems_of(f"given up, {left_by[-1]}, {given_by[-1]}", checks)


def found_by_the_doorbell(work):
    """The text waits in the queue: the command leaves it, and the doorbell goes on with it."""
    world, thread = with_routes(work, "found", a=1), THREADS[0]
    codex = world.codex
    try:
        codex.faults = {"queue/add": "done"}
        world.one_round(RUST)
        if world.phases()[thread] == "HELD":
            raise Unmeasured("the answer was not lost")
        with contextlib.closing(sqlite3.connect(world.receipts, isolation_level=None)) as con:
            con.execute("UPDATE codex_threads SET phase = 'UNKNOWN' WHERE thread_id = ?", (thread,))
        code, out, _ = ordered(world, BY_RUST, "codex-resolve", "--thread", thread, "--confirm-idle")
        checks = [(f"it is left: {out}", code == 0 and WAITS in out and world.phases()[thread] == "UNKNOWN")]
        world.one_round(RUST)
        rings = world.read("SELECT outcome FROM rings WHERE recipient = 'a'")
        checks += [("it is held", world.phases()[thread] == "HELD"), (f"one bell is noted: {rings}", rings == [("QUEUED",)])]
        checks.append(("one text waits", len(codex.queues[thread]) == 1))
    finally:
        world.close()
    return problems_of("found by the doorbell", checks)


def nothing_there(work):
    """No ledger: none is made."""
    world, checks = Threads(work, "nothing there"), []
    try:
        os.makedirs(world.owners)
        for name in THREADS:
            with open(os.path.join(world.owners, name), "w", encoding="utf-8") as fh:
                fh.write(world.home)
        for command, missing in (("codex-status", world.receipts), ("codex-diag", world.diary)):
            answer = ordered(world, BY_RUST, command)
            checks.append((f"{command}: {answer}", answer == (0, f"no {missing}\n", "")))
        for command in ("codex-resolve", "codex-retry", "codex-release"):
            answer = ordered(world, BY_RUST, command, "--thread", THREADS[0])
            checks.append((f"{command}: {answer}", answer == (1, "", f"failed: there is no {world.receipts}\n")))
        checks += [("a ledger was made", not os.path.exists(world.receipts)), ("a diary was made", not os.path.exists(world.diary)), ("an owner is gone", len(os.listdir(world.owners)) == 2)]
    finally:
        world.close()
    return problems_of("nothing there", checks)


def not_known(work):
    """Something cannot be read, asked or written."""
    world, threads = filled(work, "not known", False)
    codex, checks = world.codex, []
    unknown, idle, gone = (next(thread for thread, one in threads.items() if one == wanted) for wanted in (("UNKNOWN", "own"), ("IDLE", "own"), ("IDLE", "gone")))
    declined = next(row["thread_id"] for row in world.rows("SELECT * FROM codex_threads") if row["refused_hash"] and threads[row["thread_id"]] == ("IDLE", "own"))
    give_up = ("codex-resolve", "--thread", unknown, "--confirm-idle")

    def refused(title, words, why, unchanged=True):
        before = kept_of(world)
        code, out, err = ordered(world, BY_RUST, *words, limit=LIMIT_SEC + BUSY_SEC)
        checks.append((f"{title}: exit {code}, {out}{err}", code == 1 and not out and why in err))
        if unchanged:
            checks.append((f"{title}: something was changed", kept_of(world) == before))

    try:
        for fault, why in (("close", "app-server of Codex: "), ("refuse", "refused -32600"), ("shape", "bad_shape"), ({"result": {"data": [{"id": 1}]}}, "bad_shape")):
            codex.faults = {"queue/list": fault}
            refused(f"the server answers {fault}", give_up, why)
        codex.down()
        refused("no server", give_up, "connect_failed")
        codex.up()

        def changes(column):
            def change():
                with contextlib.closing(sqlite3.connect(world.receipts, isolation_level=None)) as con:
                    con.execute(f"UPDATE codex_threads SET {column} WHERE thread_id = ?", (unknown,))
            return change

        for column, back, then in (("phase = 'HELD'", "phase = 'UNKNOWN'", "HELD"), ("intent_client_msg_id = 'tabc-new'", "intent_client_msg_id = 'tabc-old'", "UNKNOWN")):
            codex.meanwhile["queue/list"] = changes(column)
            refused(f"meanwhile {column}", give_up, "thread changed while resolving", unchanged=False)
            now = next(row for row in world.rows("SELECT * FROM codex_threads") if row["thread_id"] == unknown)
            checks.append((f"meanwhile {column}: {now}", now["intent_client_msg_id"] is not None and now["phase"] == then))
            changes(back)()

        no_owner = "this home does not own the thread"
        for left in (None, OTHER_HOME):
            before, noted = kept_of(world)[0], diary_size(world)
            codex.meanwhile["queue/list"] = lambda: hand_over(world, unknown, left)
            refused(f"meanwhile {left} owns it", give_up, no_owner, unchanged=False)
            checks.append((f"meanwhile {left} owns it: something was changed", (kept_of(world)[0], diary_size(world)) == (before, noted)))
            hand_over(world, unknown, world.home)

            with contextlib.closing(sqlite3.connect(world.receipts, isolation_level=None)) as con:
                con.execute("BEGIN IMMEDIATE")
                process = subprocess.Popen([*BY_RUST, "codex-retry", "--thread", declined], env=world.env(), cwd=world.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                time.sleep(STARTED_SEC)
                hand_over(world, declined, left)
                con.execute("COMMIT")
                out, err = process.communicate(timeout=LIMIT_SEC)
            checks.append((f"retry waits, and {left} owns it: exit {process.returncode}, {out}{err}", process.returncode == 1 and no_owner in err))
            checks.append((f"retry waits, and {left} owns it: something was changed", (kept_of(world)[0], diary_size(world)) == (before, noted)))
            hand_over(world, declined, world.home)

        with contextlib.closing(sqlite3.connect(world.receipts, isolation_level=None)) as con:
            con.execute("BEGIN IMMEDIATE")
            refused("another program holds the ledger", ("codex-release", "--thread", idle), "locked")
            con.execute("ROLLBACK")

        record = os.path.join(world.owners, idle)
        os.chmod(record, 0)
        code, _, err = ordered(world, BY_RUST, "codex-release", "--thread", idle)
        checks.append((f"the owner cannot be read: {err}", code == 1 and "the record of the owner" in err))
        os.chmod(record, 0o600)

        shut = os.path.join(world.dir, "shut")
        os.makedirs(os.path.join(shut, "home"))
        with open(os.path.join(world.owners, gone), "w", encoding="utf-8") as fh:
            fh.write(os.path.join(shut, "home"))
        os.chmod(shut, 0)
        refused("whether the owner is gone cannot be seen", ("codex-take", "--thread", gone, "--yes"), "is gone: ")
        os.chmod(shut, 0o700)
        refused("the owner is there", ("codex-take", "--thread", gone, "--yes"), "exists")

        logs = os.path.dirname(world.diary)
        shutil.rmtree(logs, ignore_errors=True)
        with open(logs, "w", encoding="utf-8"):
            pass
        code, out, err = ordered(world, BY_RUST, "codex-release", "--thread", idle)
        checks.append((f"the diary cannot be written: exit {code}, {out}{err}", code == 0 and "released" in out and "could not be noted" in err and not os.path.exists(record)))

        with open(world.receipts, "r+b") as fh:
            fh.write(b"no ledger at all")
        code, _, err = ordered(world, BY_RUST, "codex-status")
        checks.append((f"it is no ledger: exit {code}, {err}", code == 1 and "failed: codex_queue_receipts.db" in err))
    finally:
        world.close()
    return problems_of("not known", checks)


def while_it_works(work):
    """The commands that never tell mail twice are given again and again beside a doorbell."""
    world, checks = with_routes(work, "while it works", a=1, b=1), []
    codex = world.codex
    process = world.start(RUST, DOORBELL_POLL_SEC="0.05")

    def state(thread):
        row = next(row for row in world.rows("SELECT * FROM codex_threads") if row["thread_id"] == thread)
        return row["phase"], row["refused_hash"]

    def all_told():
        """In each thread waits a text with the number of its node's letters, none of which is read."""
        letters = [world.con.execute("SELECT count(*) FROM deliveries WHERE recipient_id = ?", (node,)).fetchone()[0] for node in "ab"]
        texts = ["".join(one["input"][0]["text"] for one in codex.queues.get(thread, [])) for thread in THREADS]
        return all(f" {count} unread" in text and state(thread) == ("HELD", None) for count, text, thread in zip(letters, texts, THREADS))

    try:
        wait(lambda: world.has_receipts() and len(world.phases()) == len(THREADS), "threads")
        done = {}
        for n in range(REPEATED):
            thread = THREADS[n % len(THREADS)]
            fault, is_taken = HAPPENS[n % len(HAPPENS)]
            wait(all_told, f"word of all letters, {n}")
            codex.faults = dict([fault]) if fault else {}
            if is_taken:
                codex.take(thread)
            world.letter("ab"[n % 2])
            if fault and fault[1] == "refuse":
                wait(lambda: state(thread)[1] is not None, f"refusal, {n}")
            for command in ("codex-resolve", "codex-retry", "codex-release"):
                code, _, err = ordered(world, BY_RUST, command, "--thread", thread)
                done[command, code] = done.get((command, code), 0) + 1
                checks.append((f"{command}: exit {code}, {err}", code == 0 or err.startswith("refused: ")))
        for node in "ab":
            world.letter(node)
        wait(all_told, "word of the last letters")
        added = [one[3] for one in codex.asked if one[0] == "queue/add"]
        checks.append((f"a text was put there twice: {added}", len(added) == len(set(added))))
        checks.append((f"more than one text waits: {codex.queues}", all(len(codex.queues[thread]) <= 1 for thread in THREADS)))
        checks.append((f"the doorbell ended: {world.said()[-500:]}", process.poll() is None))
        refusals = sum(HAPPENS[n % len(HAPPENS)][0] is not None and HAPPENS[n % len(HAPPENS)][0][1] == "refuse" for n in range(REPEATED))
        checks.append((f"each refusal is forgotten: {done}", done.get(("codex-retry", 0)) == refusals))
    finally:
        process.kill()
        process.wait()
        world.close()
    return problems_of("while it works", checks)


def main():
    if not os.path.exists(RUST[0]):
        print(f"no program at {RUST[0]}: build it first")
        return EXIT_UNMEASURED
    work = tempfile.mkdtemp(prefix="tabc-compare-codex-admin-")
    parts = [(every_thread, name) for name in GIVEN]
    parts += [(given_up, PYTHON, BY_RUST), (given_up, RUST, BY_PYTHON), (given_up, RUST, BY_RUST)]
    parts += [(part,) for part in (shown, found_by_the_doorbell, nothing_there, not_known, while_it_works)]
    try:
        with ProcessPoolExecutor(AT_ONCE) as pool:
            done = [pool.submit(without_end, part, work, *more) for part, *more in parts]
            done = [one.result() for one in done]
    except Exception:
        traceback.print_exc()
        return EXIT_UNMEASURED
    finally:
        shutil.rmtree(work, ignore_errors=True)
    problems = [problem for found, _ in done for problem in found]
    print("\n".join(problem[:1500] for problem in problems[:40]))
    print(f"RESULT: {len(GIVEN)} commands for {len(PHASES) * len(OWNERS) * 4} threads and {len(parts) - len(GIVEN)} other parts, {sum(n for _, n in done)} checks, {len(problems)} wrong")
    return EXIT_WRONG if problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
