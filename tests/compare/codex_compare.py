#!/usr/bin/env python3
"""Compare the Python doorbell and `tabd doorbell`, for bells in the queues of Codex threads.

1. Stories: letters come and are read, nodes ask for quiet, are removed and change their routes,
   Codex takes our text or loses it, others edit it, the server refuses, breaks off or is away,
   and time passes. Each step starts a doorbell for one round. Three tell the same story:
   Python, Rust, and both in turns. What they asked of the server and wrote in the ledger
   of receipts, in the ledger of rings and in the diary must be the same.
2. Set pieces: the same for what happens in few stories, each told step by step.
3. Lost answers: our text was put there, or not, or is seen later in the queue or in a turn. It is
   never put there twice, and what cannot be told is looked for again after a minute.
4. One thread that fails does not stop the others, nor the bells in terminals.
5. Killed anywhere in a round and started again: every letter is told, and by one text.

The app-server is made up here. Every ledger is in a new temporary directory.
Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/codex_compare.py
"""

import contextlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ProcessPoolExecutor

import doorbell_compare as bells
from codex_server import Codex
from doorbell_compare import EXIT_OK, EXIT_UNMEASURED, EXIT_WRONG, LIMIT_SEC, OLD, PYTHON, RUST, PythonFailed, World, wait, without_end
from harness import Unmeasured

STORIES, STEPS, KILLS, AT_ONCE = 24, 24, 40, 14
THREADS = [f"0a1b2c3d-0000-4000-8000-00000000000{n}" for n in range(2)]
NODES = "abc"
OTHER_HOME = "/another/home"
METHODS = ("queue/list", "queue/add", "queue/update", "queue/delete", "turns/list", "resume")
RESUMED_AFTER_SEC, REFUSED_SEC = 180, 600  # RESUMED_AFTER and REFUSED_WAIT of thread.rs
ROUNDS_APART_SEC = 2  # more than CLOCK_APART of thread.rs, however fast the rounds follow
NEAR_BYTES = 100  # less than one record has
NEAR_SEC = 15  # longer than a round takes on a computer that is busy
DIARY_BYTES = 5 * 1024 * 1024  # BYTES_MOST of diary.rs
LOOK_AGAIN_SEC = 60  # UNKNOWN_WAIT of thread.rs
KILL_CALLS, KILLED_BY_SEC = 5, 0.05
KILL_MOMENTS = 6  # so many different numbers of calls made before a kill
# The phases and events that the stories must have.
HAPPENED = {
    "ADD_REFUSED", "DELETE_INTENT", "DELETE_REFUSED", "EDITED_OUTSIDE", "GONE", "HELD", "IDLE", "LEGACY", "NOT_OWNER", "RESUME_ERROR",
    "RESUME_OK", "RESUME_REFUSED", "RESUME_TRY", "RETIRED", "UPDATE_INTENT", "UPDATE_REFUSED",
}
# How far the times of what is noted go back at once: past the wait after a refusal and of a load.
LATER_SEC = 700
# The columns of the tables that hold a time or an id that is new each time.
TIMES = {"held_added_at", "intent_added_at", "refused_at", "updated_at", "created_at", "at", "last_failure_at"}
NEW_ID = re.compile(r"tabc-[0-9a-f]{8}-[0-9a-f-]{27}")
SECRET = "belong in no record"
# Each phase that is taken over from each program. unknown_taken_over has the last one.
TAKEN_OVER = {(phase, program) for phase in ("NEW", "IDLE", "ADD_INTENT", "HELD", "UPDATE_INTENT", "DELETE_INTENT", "GONE", "LEGACY") for program in ("Python", "Rust")}


class Threads(World):
    """A state directory whose nodes are told in threads of Codex."""

    def __init__(self, work, name):
        super().__init__(work, name)
        self.codex = Codex()
        # Several nodes can then be told in one thread.
        self.con.execute("DROP INDEX ux_tab_routes_target_active")
        self.owners = os.path.join(self.dir, "owners")
        self.receipts = os.path.join(self.home, "codex_queue_receipts.db")
        self.more = {}
        self.diary = os.path.join(self.home, "logs", "codex-diag.jsonl")

    def env(self, **more):
        return super().env(**{"CODEX_APP_SERVER_SOCKET": self.codex.path, "TABC_CODEX_OWNER_DIR": self.owners, **self.more, **more})

    def route_to(self, node, thread, enter=1):
        self.con.execute("DELETE FROM tab_routes WHERE node_id = ?", (node,))
        self.con.execute(
            "INSERT INTO tab_routes(node_id, adapter, target, registered_at, last_seen_at, auto_enter)"
            " VALUES (?, 'codex-queue', ?, ?, ?, ?)", (node, thread, OLD, OLD, enter))

    def told_before(self, texts):
        """What version 0.2.10 left: its texts in the first queue, their receipts and the bells."""
        with contextlib.closing(sqlite3.connect(self.receipts, isolation_level=None)) as con:
            con.execute("CREATE TABLE IF NOT EXISTS codex_queue_receipts(thread_id TEXT, state TEXT, submission_id TEXT)")
            for n in range(texts):
                item = self.codex.put(THREADS[0], f"old{n}", f"a: {n} unread")
                con.execute("INSERT INTO codex_queue_receipts VALUES (?, 'QUEUED', ?)", (THREADS[0], item["id"]))
        self.letter("a")
        with contextlib.closing(sqlite3.connect(self.rings, isolation_level=None)) as con:
            con.execute("INSERT INTO rings(at, mode, recipient, high_id, unread, outcome) VALUES (?, 'LIVE', 'a', 1, 1, 'QUEUED')", (OLD,))

    def route_all(self, is_new=False):
        """Routes the nodes to the threads by turns; `is_new`: only when none has a route."""
        if is_new and self.con.execute("SELECT count(*) FROM tab_routes").fetchone()[0]:
            return
        for n, node in enumerate(NODES):
            self.route_to(node, THREADS[n % len(THREADS)])

    def has_receipts(self):
        try:
            return bool(self.rows("SELECT 1 FROM sqlite_schema WHERE name = 'codex_threads'"))
        except sqlite3.OperationalError:
            return False

    def has_owners(self):
        return os.path.isdir(self.owners) and len(os.listdir(self.owners)) == len(THREADS)

    def read_all(self, node):
        self.con.execute("UPDATE deliveries SET state = 'READ' WHERE recipient_id = ?", (node,))

    def rows(self, sql, *params):
        with contextlib.closing(sqlite3.connect(self.receipts, timeout=5)) as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql, params)]

    def phases(self):
        return {row["thread_id"]: row["phase"] for row in self.rows("SELECT * FROM codex_threads")}

    def later(self, seconds=LATER_SEC):
        """Time passes for what is noted, and for the turns."""
        if not os.path.exists(self.receipts):
            return
        with contextlib.closing(sqlite3.connect(self.receipts, timeout=5, isolation_level=None)) as con:
            con.execute(
                "UPDATE codex_threads SET held_added_at = held_added_at - ?1, intent_added_at = intent_added_at - ?1,"
                " refused_at = refused_at - ?1", (seconds,))
        for turns in self.codex.turns.values():
            for turn in turns:
                turn["startedAt"] -= seconds

    def told(self):
        """What the doorbells did, with nothing of when, and with new ids in the order they came."""
        ids = {}

        def plain(value):
            if isinstance(value, str):
                return NEW_ID.sub(lambda found: ids.setdefault(found.group(), f"id{len(ids)}"), value)
            return value

        def table(sql):
            return [{k: (value is not None) if k in TIMES else plain(value) for k, value in row.items()} for row in self.rows(sql)]

        asked = [tuple(plain(part) for part in one) for one in self.codex.asked]
        found = {
            "asked": asked,
            "threads": table("SELECT * FROM codex_threads ORDER BY thread_id"),
            "nodes": table("SELECT * FROM codex_thread_nodes ORDER BY thread_id, node_id"),
            "versions": table("SELECT * FROM codex_item_versions ORDER BY thread_id, item_seq, version"),
            "events": table("SELECT * FROM codex_thread_events ORDER BY id"),
            "rings": self.read("SELECT recipient, high_id, unread, mode, outcome FROM rings ORDER BY id"),
            "owners": sorted((name, open(os.path.join(self.owners, name), encoding="utf-8").read().replace(self.home, "HOME")) for name in (os.listdir(self.owners) if os.path.isdir(self.owners) else ())),
            "diary": [],
            "diary failures": table("SELECT failures > 0 AS failures FROM codex_diag_health") if self.rows("SELECT 1 FROM sqlite_schema WHERE name = 'codex_diag_health'") else [],
        }
        if not os.path.exists(self.diary):
            return found
        found["diaries"] = sorted((name, os.path.getsize(os.path.join(os.path.dirname(self.diary), name)) > DIARY_BYTES // 2) for name in os.listdir(os.path.dirname(self.diary)))
        with open(self.diary, encoding="utf-8") as fh:
            for line in fh:
                record = json.loads(line)
                if line != json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n":
                    raise Unmeasured(f"a line of the diary is spaced in another way: {line!r}")
                record.pop("round", None)
                for name in ("at", "ms", "retry_at", "first_seen_at", "observed_at", "since", "server_started_at"):
                    if name in record:
                        record[name] = re.sub(r"\d", "0", record[name]) if isinstance(record[name], str) else type(record[name]).__name__
                found["diary"].append({k: plain(value) for k, value in record.items()})
        return found

    def close(self):
        self.codex.close()
        super().close()


def step(world, dice):
    """Something happens; returns the mode of the next round."""
    codex, node, thread = world.codex, dice.choice(NODES), dice.choice(THREADS)
    codex.faults = {}

    def letter():
        world.letter(node, dice.choice("ef"), broadcast=int(dice.random() < 0.2))

    def quiet(until="2999-01-01T00:00:00+00:00"):
        world.con.execute("UPDATE nodes SET snooze_until = ? WHERE node_id = ?", (until, node))

    def fault():
        """A call of the next round goes wrong, after what makes that call likely."""
        method = dice.choice(["queue/list", "queue/add", "queue/update", "queue/delete", "turns/list", "resume"])
        if method == "queue/delete":
            for one in NODES:
                world.read_all(one)
        elif method == "turns/list":
            dice.choice([codex.take, codex.lose])(thread)
        elif method == "resume":
            world.later()
        else:
            letter()
        # What a text that was not put there leaves behind is told of in lost_answer, and an
        # answer that is no refusal and no result in other_shapes.
        codex.faults = {method: dice.choice(["refuse", "done"] + (["close"] if method != "queue/add" else []) + (["shape"] if method not in ("queue/add", "queue/update") else []) + ["writer"])}

    def edit():
        codex.edit(thread, "written by hand")
        if dice.random() < 0.5:
            codex.take(thread)

    def owner():
        """The thread belongs to another state directory, or to this one again."""
        path = os.path.join(world.owners, thread)
        with open(path, encoding="utf-8") as fh:
            mine = fh.read() == OTHER_HOME
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(world.home if mine else OTHER_HOME)

    happens = {
        letter: 9, fault: 6, quiet: 2, edit: 1.5, codex.down: 0.7, world.later: 1.5,
        lambda: world.read_all(node): 3,
        lambda: quiet(None): 3,
        lambda: world.route_to(node, thread): 1.5,
        lambda: world.route_to(node, thread, enter=0): 0.7,
        lambda: world.con.execute("UPDATE tab_routes SET revoked_at = ? WHERE node_id = ?", (OLD, node)): 0.7,
        lambda: world.con.execute("INSERT OR IGNORE INTO removed_nodes(node_id, removed_at) VALUES (?, ?)", (node, OLD)): 0.2,
        lambda: codex.take(thread): 4,
        lambda: codex.take(thread, is_before=True): 3,
        lambda: codex.take(thread, is_text=False): 0.7,
        lambda: codex.lose(thread): 2,
        lambda: codex.turn(thread): 0.7,
        lambda: None: 1,
    }
    if world.has_owners():
        happens[owner] = 1
    # Often two things happen before the doorbell looks again.
    for one in dice.choices(list(happens), list(happens.values()), k=dice.choice([1, 1, 2])):
        if one != codex.down or os.path.exists(codex.path):
            one()
    return "SHADOW" if dice.random() < 0.08 else "LIVE"


def set_pieces():
    """The steps of a set piece: each a list of what happens before one round."""
    a, c, first = "a", "c", THREADS[0]
    mute = "UPDATE nodes SET snooze_until = ? WHERE node_id = 'a'"
    until = "2999-01-01T00:00:00+00:00"

    def fault(method, kind):
        return lambda w: w.codex.faults.update({method: kind})

    def moved(method):
        """The thread gets another owner while the call of a method is made."""
        def other(w):
            with open(os.path.join(w.owners, first), "w", encoding="utf-8") as fh:
                fh.write(OTHER_HOME)
        return lambda w: w.codex.meanwhile.update({method: lambda: other(w)})

    letter, more, read = lambda w: w.letter(a), lambda w: w.letter(c), lambda w: w.read_all(a)
    quiet, loud = lambda w: w.con.execute(mute, (until,)), lambda w: w.con.execute(mute, (None,))
    lose, later = lambda w: w.codex.lose(first), lambda w: w.later()
    old = lambda n: lambda w: w.told_before(n)
    refused = fault("queue/add", "refuse")

    def back(w):
        added = [one for one in w.codex.asked if one[:2] == ("queue/add", first)]
        w.codex.put(first, *added[-1][3:])

    def c_bell(muted_until):
        return lambda w: w.con.execute("UPDATE nodes SET snooze_until = ? WHERE node_id = 'c'", (muted_until,))

    def full_diary(w):
        with open(w.diary, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"filled": "x" * (DIARY_BYTES - fh.tell() - NEAR_BYTES)}) + "\n")

    def no_diary(w):
        shutil.rmtree(os.path.dirname(w.diary))
        with open(os.path.dirname(w.diary), "w", encoding="utf-8"):
            pass
    return {
        "its bell is on again after the text was lost": [[letter], [lose], [quiet], [loud], []],
        "its bell is on again while the text of another was lost": [[letter], [lambda w: w.codex.take(first), quiet, more], [lose], [loud], []],
        "its bell is on again, and a turn has the text from before it was off": [[letter, more], [quiet], [loud, lambda w: w.codex.take(first, is_before=True)], []],
        "read after an update without an answer was lost": [[letter], [letter, fault("queue/update", "done")], [lose], [read], [letter]],
        "its bell is on again while the text still tells of it": [[letter, more], [quiet, fault("queue/update", "refuse")], [loud], []],
        "a text of the version before is refused to be taken away": [[], [old(3), fault("queue/delete", "refuse")], [], [later], [later], []],
        "another owner before a text is put there": [[letter], [read], [letter, moved("queue/add")], []],
        "another owner before a text is taken away": [[letter], [read, moved("queue/list")], []],
        "another owner before a text is changed": [[letter], [letter, moved("queue/list")], []],
        "another owner before a thread is loaded": [[letter], [later, moved("queue/list")], []],
        "another owner before an old text is taken away": [[], [old(2), moved("queue/list")], []],
        "lost, and the next one is refused": [[letter], [lose], [letter, fault("queue/add", "refuse")], [later], [letter], []],
        "no answer to a text that was put there": [[letter], [read], [letter, fault("queue/add", "done")], [], [letter, fault("queue/update", "done")], [], []],
        "no answer to a text that was put there, twice": [[letter, fault("queue/add", "done")], [], [letter, fault("queue/update", "close")], [], []],
        "the lost text is back when the next letter comes": [[letter], [lose], [letter, back], [], [letter], []],
        "its bell is on again after an update without an answer was lost": [[letter], [more, fault("queue/update", "close")], [lose], [c_bell(until)], [c_bell(None)], []],
        "no answer to the first question": [[letter, fault("queue/list", "close")], [], [letter]],
        "a target that is no thread": [[letter, more, lambda w: w.route_to(c, "%5")], [lambda w: w.route_to(c, first.upper())], []],
        "the diary is full": [[letter], [full_diary], [letter], [full_diary], [letter], [full_diary], [letter], [full_diary], [letter]],
        "the diary cannot be written": [[letter], [no_diary, letter], [letter]],
        "another program writes to the thread for long": [[letter, lambda w: w.codex.written_elsewhere.add(first)], [later], [later], [], [lambda w: w.codex.take(first)], [read], []],
        "no thread is to be loaded": [[letter, lambda w: w.more.update(TABC_CODEX_RESUME="0")], [later], []],
        "right before a thread is loaded": [[letter], [lambda w: w.later(RESUMED_AFTER_SEC - NEAR_SEC)], [lambda w: w.later(NEAR_SEC)]],
        "right before a refusal ends": [[letter, refused], [lambda w: w.later(REFUSED_SEC - NEAR_SEC)], [lambda w: w.later(NEAR_SEC)]],
        "letters by hundreds": [[*[letter] * 150, *[more] * 101], [letter], [read]],
        "no app-server for a while": [[letter, lambda w: w.codex.down()], [], [lambda w: w.codex.down()], [read]],
    }


def story(work, number):
    """Problems of one story, and the phases and events in it."""
    pieces = list(set_pieces().items())
    name, steps = pieces[number - STORIES] if number >= STORIES else (f"story {number}", None)
    for _ in range(bells.TOLD_AGAIN + 1):
        try:
            return story_told(tempfile.mkdtemp(prefix=f"story {number} ", dir=work), name, number, steps)
        except PythonFailed as e:
            last = e
    raise Unmeasured(f"{name}: Python failed too often: {last}")


def story_told(work, title, number, steps):
    """Tells a story: a set piece has steps, any other is made with its number."""
    both = {"both": (PYTHON, RUST), "both, Rust first": (RUST, PYTHON)}
    if steps is None:
        del both[list(both)[number % 2]]
    tellers = {"python": (PYTHON,), "rust": (RUST,), **both}
    found, seen = {}, set()
    for name, commands in tellers.items():
        world, dice = Threads(work, name), random.Random(number)
        try:
            if steps is None and number % 3 == 0:
                world.one_round(commands[0])
                world.told_before(dice.choice([1, 1, 2, 3]))
            if steps is None or steps[0]:
                world.route_all()
            parts = []
            for n in range(STEPS if steps is None else len(steps)):
                world.later(ROUNDS_APART_SEC)
                mode = "LIVE"
                if steps is None:
                    mode = step(world, dice)
                for happens in steps[n] if steps else ():
                    happens(world)
                if n == 1:
                    world.route_all(is_new=True)
                is_away = not os.path.exists(world.codex.path)
                command, before = commands[n % len(commands)], commands[n % len(commands) - 1]
                if command != before and world.has_receipts():
                    seen |= {(phase, "Rust" if before == RUST else "Python") for phase in world.phases().values()}
                world.one_round(command, DOORBELL_MODE=mode)
                if is_away:
                    world.codex.up()
                world.python_worked()
                if world.has_receipts():
                    parts.append(world.told())
                    seen |= set(world.phases().values()) | {row["kind"] for row in parts[-1]["events"]}
            found[name] = parts
            if SECRET in json.dumps([parts[-1]["diary"], parts[-1]["events"]]) + world.said():
                return [f"{title}, {name}: words of the server were noted"], seen
        except (Unmeasured, subprocess.TimeoutExpired) as e:
            world.python_worked()
            if name == "python":
                raise
            return [f"{title}, {name}, step {n}: {e}"], seen
        finally:
            world.close()
        if len(found[name]) != len(found["python"]):
            return [f"{title}, {name}: a ledger of receipts in {len(found[name])} rounds, not in {len(found['python'])}"], seen
        for n, (want, got) in enumerate(zip(found["python"], found[name])):
            for part, w in want.items():
                g = got[part]
                if w != g:
                    pairs = [(one, two) for one, two in zip(w, g) if one != two][:1] or (w[len(g):] or g[len(w):])[:2]
                    return [f"{title}, {name}, round {n}: {part} differ ({len(w)} and {len(g)}): {pairs}"], seen
    return [], seen


def with_routes(work, name, **letters):
    """A state directory whose nodes have their routes and this many letters."""
    world = Threads(work, name)
    world.route_all()
    for node, count in letters.items():
        for _ in range(count):
            world.letter(node)
    return world


def problems_of(name, checks):
    return [f"{name}: {what}" for what, is_right in checks if not is_right], len(checks)


def lost_answer(work, kind):
    """An answer to a text that was to be put there does not come; what is seen later decides."""
    world, thread = with_routes(work, f"lost {kind}", a=1), THREADS[0]
    codex, checks = world.codex, []

    def added():
        return [one for one in codex.asked if one[:2] == ("queue/add", thread)]

    def unknown_threads():
        with open(os.path.join(world.home, "doorbell.json"), encoding="utf-8") as fh:
            return [one["thread"] for one in json.load(fh)["unknown_threads"]]

    try:
        codex.faults = {"queue/add": "close"}
        world.one_round(RUST)
        client_id, text = added()[0][3:]
        world.letter("a")
        world.one_round(RUST)
        checks += [("it is unknown", world.phases()[thread] == "UNKNOWN"), ("the state file has it", unknown_threads() == [thread])]
        if kind == "queue":
            codex.put(thread, client_id, text)
        if kind == "turn":
            codex.put(thread, client_id, text)
            codex.take(thread)
        world.one_round(RUST)
        world.one_round(RUST)
        waiting = [one["input"][0]["text"] for one in codex.queues.get(thread, [])]
        if kind == "never":
            checks += [("it stays unknown", world.phases()[thread] == "UNKNOWN"), ("it is not put there again", len(added()) == 1 and not waiting)]
        else:
            checks += [
                ("our text waits", world.phases()[thread] == "HELD"), ("the state file is empty", unknown_threads() == []),
                ("one text waits and tells of both letters", len(waiting) == 1 and "2 unread" in waiting[0]),
                ("only a text that was taken is followed by another", len(added()) == (2 if kind == "turn" else 1)),
            ]
    finally:
        world.close()
    return problems_of(f"no answer, {kind}", checks)


SUBMISSION = {"id": "other", "clientUserMessageId": "other", "input": []}
OTHER_SHAPES = [
    {"error": None}, {"error": {}}, {"error": {"message": "unknown"}}, {"error": {"code": "-32600", "message": "x"}}, {"error": {"code": -32600}},
    {"error": {"code": -32600, "message": "x"}, "result": {}}, {"result": None}, {"result": {}}, {"result": {"queuedSubmission": SUBMISSION, "data": None, "deleted": 1}}, {},
    {"result": {"queuedSubmission": {"id": "item1", "clientUserMessageId": "other", "input": [{}]}, "data": [{"id": "item1", "clientUserMessageId": "other", "input": [{}], "items": [{}]}], "deleted": None}},
]


def other_shapes(work, method):
    """An answer that is no refusal and no result says nothing of what was done: no second text is put there."""
    before = {"queue/add": "ADD_INTENT", "queue/update": "UPDATE_INTENT", "queue/delete": "DELETE_INTENT", "queue/list": "HELD", "turns/list": "HELD"}[method]
    problems = []
    for n, shape in enumerate(OTHER_SHAPES):
        world, thread = with_routes(work, f"shape {method.replace('/', ' ')} {n}", a=1), THREADS[0]
        codex = world.codex
        try:
            if method != "queue/add":
                world.one_round(RUST)
            if method == "queue/delete":
                world.read_all("a")
            elif method != "queue/add":
                world.letter("a")
            if method == "turns/list":
                codex.take(thread)
            codex.faults = {method: shape}
            world.one_round(RUST)
            checks = [("nothing is taken for known", world.phases()[thread] == before), ("the fault was told", not codex.faults)]
            world.later(610)
            world.one_round(RUST)
            world.one_round(RUST)
            adds = sum(one[:2] == ("queue/add", thread) for one in codex.asked)
            waiting = [one["input"][0]["text"] for one in codex.queues.get(thread, [])]
            checks += [
                ("no second text", adds == (2 if method == "turns/list" else 1) and len(waiting) == (0 if method == "queue/delete" else 1)),
                ("the text is right", method == "queue/delete" or f"{1 if method == 'queue/add' else 2} unread" in waiting[0]),
                ("it is known in the end", world.phases()[thread] == ("IDLE" if method == "queue/delete" else "HELD")),
            ]
        finally:
            world.close()
        problems += problems_of(f"{shape} for {method}", checks)[0]
    return problems, len(OTHER_SHAPES)


def misshapen_once(work, name, spoil):
    """A turn took our text as it was before the last update, and an answer that tells of that is spoiled once.

    The next good answer decides: the letter that the taken text did not tell of is told again.
    """
    world, thread = with_routes(work, f"spoiled {name}", a=1), THREADS[0]
    codex = world.codex
    try:
        world.one_round(RUST)
        world.letter("a")
        world.one_round(RUST)
        codex.take(thread, is_before=True)
        turn = json.loads(json.dumps(codex.turns[thread][-1]))
        spoil(turn)
        codex.faults = {"turns/list": {"result": {"data": [turn], "nextCursor": None}}}
        world.one_round(RUST)
        checks = [("nothing is taken for known", world.phases()[thread] == "HELD"), ("the fault was told", not codex.faults)]
        world.later(610)
        world.one_round(RUST)
        waiting = [one["input"][0]["text"] for one in codex.queues.get(thread, [])]
        checks += [("one text waits", world.phases()[thread] == "HELD" and len(waiting) == 1), ("it tells of both letters", "2 unread" in "".join(waiting))]
    finally:
        world.close()
    return problems_of(f"spoiled {name}", checks)


def without_kind_of_text(turn):
    del turn["items"][-1]["content"][0]["type"]


def without_kind_of_items(turn):
    for one in turn["items"]:
        del one["type"]


def without_items(turn):
    turn.update(items=[], itemsView="notLoaded")


SPOILED = {"kind of a text": without_kind_of_text, "kind of items": without_kind_of_items, "items": without_items}


def turn_without_a_time(work):
    """A turn that does not tell when it began is passed over, and our text is found in the one before."""
    world, thread = with_routes(work, "turn without a time", a=1), THREADS[0]
    codex = world.codex
    try:
        world.one_round(RUST)
        codex.take(thread)
        codex.turn(thread)
        codex.turns[thread][-1]["startedAt"] = None
        world.one_round(RUST)
        checks = [("our text was found", world.phases()[thread] == "IDLE")]
    finally:
        world.close()
    return problems_of("turn without a time", checks)


def unknown_taken_over(work, name, first, then):
    """One doorbell does not know whether a text was put there, and the other goes on."""
    world, thread = with_routes(work, f"unknown {name}", a=1), THREADS[0]
    codex = world.codex
    try:
        codex.faults = {"queue/add": "close"}
        world.one_round(first)
        client_id, text = next(one for one in codex.asked if one[0] == "queue/add")[3:]
        world.one_round(first)
        checks = [("the first does not know", world.phases()[thread] == "UNKNOWN")]
        world.letter("a")
        world.one_round(then)
        added = [one[0] for one in codex.asked].count("queue/add")
        checks += [("the other does not know", world.phases()[thread] == "UNKNOWN"), ("it is not put there again", added == 1)]
        codex.put(thread, client_id, text)
        world.one_round(then)
        world.one_round(then)
        waiting = [one["input"][0]["text"] for one in codex.queues[thread]]
        # Python leaves such a thread to a command.
        phase, letters = ("HELD", "2 unread") if then == RUST else ("UNKNOWN", "1 unread")
        checks += [("what the other makes of it", world.phases()[thread] == phase), ("one text waits", len(waiting) == 1 and letters in waiting[0])]
    finally:
        world.close()
    return problems_of(f"unknown {name}", checks)


def looked_again(work):
    """A doorbell that runs on looks again for a text after a minute."""
    world, thread = with_routes(work, "looked again", a=1), THREADS[0]
    codex = world.codex
    codex.faults = {"queue/add": "close"}
    process = world.start(RUST, DOORBELL_POLL_SEC="0.2")

    def times(name):
        return sum(one[:2] == (name, thread) for one in codex.asked)

    try:
        wait(lambda: world.has_receipts() and world.phases().get(thread) == "UNKNOWN", "unknown thread")
        began, (_, _, _, client_id, text) = time.monotonic(), next(one for one in codex.asked if one[0] == "queue/add")
        looked = times("queue/list")
        codex.put(thread, client_id, text)
        wait(lambda: world.phases()[thread] == "HELD", "second look", LOOK_AGAIN_SEC + LIMIT_SEC)
        took = time.monotonic() - began
        checks = [("it looks after a minute", took > LOOK_AGAIN_SEC - 5), ("it looked once", times("queue/list") <= looked + 2), ("it was not put there again", times("queue/add") == 1)]
    finally:
        process.kill()
        process.wait()
        world.close()
    return problems_of("unknown", checks)


def one_run(work, name, command):
    """What the diary has when a doorbell runs on while things happen, with whether each line is as old as the next of its thread, or older."""
    world, (thread, held) = with_routes(work, f"runs on {name}", b=1), THREADS
    world.con.execute("UPDATE tab_routes SET revoked_at = ? WHERE node_id = 'c'", (OLD,))
    codex = world.codex
    state = "UPDATE deliveries SET state = ? WHERE recipient_id = 'a' AND id = (SELECT max(id) FROM deliveries WHERE recipient_id = 'a' AND state = 'ACCEPTED')"

    def moved_and_read():
        world.con.execute("BEGIN IMMEDIATE")
        world.read_all("a")
        world.con.execute("UPDATE tab_routes SET target = ? WHERE node_id = 'a'", (held,))
        world.con.execute("COMMIT")

    happens = [
        lambda: world.letter("a"), lambda: world.letter("a"), lambda: world.con.execute(state, ("READ",)), lambda: world.con.execute(state, ("DEAD",)),
        lambda: world.letter("a"), lambda: codex.take(thread), lambda: world.letter("a"), lambda: world.read_all("a"),
        lambda: world.letter("a"), moved_and_read, lambda: world.letter("a"), lambda: world.con.execute(state, ("PROCESSED",)),
    ]
    process = world.start(command, DOORBELL_POLL_SEC="0.2")

    def rounds_pass():
        """A round begins that sees all that happened, and ends: each asks for the queue where a text waits."""
        asked = lambda: sum(one[:2] == ("queue/list", held) for one in codex.asked)
        last = asked() + 3
        wait(lambda: asked() >= last, "more rounds")

    try:
        for one in [lambda: None, *happens]:
            rounds_pass()
            one()
        rounds_pass()
        codex.down()
        wait(lambda: "unavailable_connect_failed" in open(world.diary, encoding="utf-8").read(), "word of the server")
        codex.up()
        rounds_pass()
    finally:
        process.kill()
        process.wait()
        diary = world.told()["diary"]
        with open(world.diary, encoding="utf-8") as fh:
            times = [(record.get("thread"), record["at"]) for record in map(json.loads, fh)]
        world.close()
    for n, record in enumerate(diary):
        if "count" in record:
            record["count"] = record["count"] > 1
        after = next((at for of, at in times[n + 1:] if of == times[n][0]), None)
        record["is_older"] = after is None or times[n][1] <= after
    return diary


def runs_on(work):
    """What a doorbell remembers from one round to the next shows in the same lines."""
    want, got = one_run(work, "python", PYTHON), one_run(work, "rust", RUST)
    differ = next(((n, *pair) for n, pair in enumerate(zip(want, got)) if pair[0] != pair[1]), (len(want), len(got)))
    events = {record["event"] for record in want}
    checks = [("letters were read, and quiet rounds ended", {"read", "unread_snapshot_changed", "suppressed", "suppressed_end"} <= events), (f"the diaries are the same: {differ}", want == got)]
    return problems_of("runs on", checks)


def nothing_unwritten(work):
    """What cannot be noted is not asked, and a node whose senders cannot be read is not told; the others are."""
    world, thread = with_routes(work, "nothing unwritten", a=1), THREADS[0]
    world.one_round(RUST)
    asked = lambda name, of: sum(one[:2] == (name, of) for one in world.codex.asked)
    failed = lambda: world.read("SELECT count(*) FROM rounds WHERE status = 'ERROR'")[0][0]
    con = sqlite3.connect(world.receipts, timeout=5, isolation_level=None)
    con.execute("BEGIN IMMEDIATE")
    world.letter("a")
    world.letter("b")
    process = world.start(RUST, DOORBELL_POLL_SEC="0.2")
    try:
        wait(failed, "failed round")
        checks = [("nothing is asked that is not noted", asked("queue/update", thread) == asked("queue/add", THREADS[1]) == 0)]
        con.execute("ROLLBACK")
        wait(lambda: asked("queue/update", thread) == asked("queue/add", THREADS[1]) == 1, "calls after that")
        failures = failed()
        world.con.execute("UPDATE messages SET sender_id = x'ff' WHERE id = 'letter1'")
        world.letter("a")
        world.letter("b")
        wait(lambda: asked("queue/update", THREADS[1]) == 1, "word to the other node")
        wait(lambda: failed() > failures, "failed round for the sender")
        checks += [("a node whose senders cannot be read is not told", asked("queue/update", thread) == 1), ("the log has it", "paused" in world.said())]
    finally:
        con.close()
        process.kill()
        process.wait()
        world.close()
    return problems_of("nothing unwritten", checks)


def receipts_go_away(work):
    """While a doorbell runs its ledger of receipts loses a table, and then its file."""
    world, thread = with_routes(work, "receipts go away", a=1), THREADS[0]
    process = world.start(RUST, DOORBELL_POLL_SEC="0.2")

    def is_there():
        return os.path.exists(world.receipts) and world.rows("SELECT 1 FROM sqlite_schema WHERE name = 'codex_threads'") and thread in world.phases()

    try:
        wait(is_there, "row of the thread")
        with contextlib.closing(sqlite3.connect(world.receipts, timeout=5, isolation_level=None)) as con:
            con.execute("DROP TABLE codex_threads")
        wait(is_there, "row after the table was gone")
        os.rename(world.receipts, world.receipts + ".away")
        wait(is_there, "row in a new ledger")
        checks = [("it runs on", process.poll() is None), ("the failed round was noted", ("ERROR",) in world.read("SELECT status FROM rounds"))]
    finally:
        process.kill()
        process.wait()
        world.close()
    return problems_of("receipts go away", checks)


def no_ledger_of_rings(work):
    """The ledger of rings cannot be opened after rounds that were made: nobody is told until it is back."""
    world, thread = with_routes(work, "no rings", a=1), THREADS[0]
    world.one_round(RUST)
    ends = ("", "-wal", "-shm")

    def told():
        return [one for one in world.codex.asked if one[0] in ("queue/add", "queue/update", "queue/delete")]

    for end in ends:
        if os.path.exists(world.rings + end):
            os.rename(world.rings + end, world.rings + end + ".away")
    os.mkdir(world.rings)
    before = len(told())
    world.letter("a")
    world.letter("b")
    process = world.start(RUST, DOORBELL_POLL_SEC="0.2")
    try:
        wait(lambda: "round failed" in world.said(), "round that failed")
        time.sleep(1.5)
        with open(os.path.join(world.home, "doorbell.json"), encoding="utf-8") as fh:
            failing = json.load(fh)["failing"]
        checks = [("nobody is told", len(told()) == before), ("the state names the ledger", (failing or {}).get("ledger") == "rings")]
        if len(told()) != before:
            return problems_of("no ledger of rings", checks)
        os.rmdir(world.rings)
        for end in ends:
            if os.path.exists(world.rings + end + ".away"):
                os.rename(world.rings + end + ".away", world.rings + end)
        wait(lambda: world.read("SELECT 1 FROM rings WHERE recipient = 'b' AND outcome = 'QUEUED'"), "ring that is noted")
        wait(lambda: world.read("SELECT 1 FROM rings WHERE recipient = 'a' AND outcome = 'UPDATED'"), "ring of the update")
        checks += [("each is told once", len(told()) == before + 2)]
    finally:
        process.kill()
        process.wait()
        world.close()
    return problems_of("no ledger of rings", checks)


def one_thread_fails(work):
    """The record of the owner of one thread cannot be read."""
    world = with_routes(work, "one fails", a=1, b=1)
    world.route("d", "tmux", "/s\t%1", enter=1)
    world.letter("d")
    os.makedirs(os.path.join(world.owners, THREADS[0]))
    process = world.start(RUST, DOORBELL_POLL_SEC="0.2")
    try:
        wait(lambda: world.read("SELECT 1 FROM rings WHERE recipient = 'd' AND outcome = 'SUCCESS'"), "bell in a terminal")
        wait(lambda: world.codex.queues.get(THREADS[1]), "text in the other thread")
        time.sleep(1)
        told = sum(THREADS[0] in line and "failed" in line for line in world.said().splitlines())
        rounds = {row[0] for row in world.read("SELECT status FROM rounds")}
        os.rmdir(os.path.join(world.owners, THREADS[0]))
        wait(lambda: world.codex.queues.get(THREADS[0]), "text after the repair")
        checks = [("it is told once", told == 1), ("the rounds failed", rounds == {"ERROR"}), ("it is asked for one text each", sum(one[0] == "queue/add" for one in world.codex.asked) == 2)]
    finally:
        process.kill()
        process.wait()
        world.close()
    return problems_of("one thread fails", checks)


def killed(work, method, is_done):
    """Killed while a call of a method is made, which the server does (`is_done`) or not."""
    world, thread = with_routes(work, f"killed {method.replace('/', ' ')} {is_done}", a=1), THREADS[0]
    codex, process = world.codex, None
    try:
        if method != "queue/add":
            world.one_round(RUST)
        if method == "queue/update":
            world.letter("a")
        elif method == "queue/delete":
            world.read_all("a")
        elif method == "turns/list":
            codex.take(thread)
        elif method == "resume":
            world.later()
        process = world.start(RUST)
        codex.meanwhile = {method: process.kill}
        codex.faults = {method: "done" if is_done else "close"}
        process.wait(LIMIT_SEC)
        came = method not in codex.meanwhile
        world.letter("a")
        world.one_round(RUST)
        world.one_round(RUST)
        waiting = [one["input"][0]["text"] for one in codex.queues.get(thread, [])]
        phase, told = world.phases()[thread], world.rows("SELECT notified FROM codex_thread_nodes WHERE thread_id = ? AND node_id = 'a'", thread)[0]["notified"]
        is_lost = method == "queue/add" and not is_done
        checks = [("it was killed there", came)]
        checks += [("nothing is put there again", (phase, waiting) == ("UNKNOWN", []))] if is_lost else [
            ("one text waits", (phase, len(waiting)) == ("HELD", 1)), ("the last letter is told", told == world.letters)]
    finally:
        if process:
            process.kill()
        world.close()
    return problems_of(f"killed in {method}, done {is_done}", checks)


def killed_anywhere(work, number):
    """Killed some time after one of the next calls, or before any, three times."""
    world, dice, thread = with_routes(work, f"killed {number}", a=1), random.Random(number), THREADS[0]
    codex, moments = world.codex, set()
    try:
        for _ in range(3):
            process = world.start(RUST, DOORBELL_POLL_SEC="0.05")
            until, calls = time.monotonic() + LIMIT_SEC, len(codex.asked) + dice.randrange(KILL_CALLS)
            while len(codex.asked) < calls and time.monotonic() < until:
                time.sleep(0.001)
            time.sleep(dice.uniform(0, KILLED_BY_SEC))
            process.kill()
            process.wait()
            moments.add(len(codex.asked))
            dice.choice([lambda: world.letter("a"), lambda: world.read_all("a"), lambda: codex.take(thread)])()
        world.letter("a")
        world.one_round(RUST)
        world.one_round(RUST)
        waiting, phase = codex.queues.get(thread, []), world.phases()[thread]
        told = world.rows("SELECT notified FROM codex_thread_nodes WHERE thread_id = ? AND node_id = 'a'", thread)[0]["notified"]
        # A text that did not come to the server stays unknown.
        checks = [("one text waits", len(waiting) == (phase != "UNKNOWN")), ("the last letter is told", phase == "UNKNOWN" or (phase, told) == ("HELD", world.letters))]
    finally:
        world.close()
    return *problems_of(f"killed {number}", checks), moments


def main():
    if not os.path.exists(RUST[0]):
        print(f"no program at {RUST[0]}: build it first")
        return EXIT_UNMEASURED
    work = tempfile.mkdtemp(prefix="tabc-compare-codex-")
    try:
        with ProcessPoolExecutor(AT_ONCE) as pool:
            alone = [pool.submit(without_end, looked_again, work), pool.submit(without_end, one_thread_fails, work), pool.submit(without_end, no_ledger_of_rings, work), pool.submit(without_end, runs_on, work), pool.submit(without_end, receipts_go_away, work), pool.submit(without_end, nothing_unwritten, work), pool.submit(without_end, turn_without_a_time, work)]
            alone += [
                pool.submit(without_end, unknown_taken_over, work, "Python to Rust", PYTHON, RUST),
                pool.submit(without_end, unknown_taken_over, work, "Rust to Python", RUST, PYTHON),
            ]
            alone += [pool.submit(without_end, lost_answer, work, kind) for kind in ("queue", "turn", "never")]
            alone += [pool.submit(without_end, misshapen_once, work, name, spoil) for name, spoil in SPOILED.items()]
            alone += [pool.submit(without_end, other_shapes, work, method) for method in ("queue/add", "queue/update", "queue/delete", "queue/list", "turns/list")]
            stories = [pool.submit(story, work, n) for n in range(STORIES + len(set_pieces()))]
            alone += [pool.submit(without_end, killed, work, method, is_done) for method in METHODS for is_done in (True, False)]
            kills = [pool.submit(without_end, killed_anywhere, work, n) for n in range(KILLS)]
            stories, alone, kills = ([one.result() for one in part] for part in (stories, alone, kills))
    except Unmeasured as e:
        print(f"not measured: {e}")
        return EXIT_UNMEASURED
    except Exception:
        traceback.print_exc()
        return EXIT_UNMEASURED
    finally:
        shutil.rmtree(work, ignore_errors=True)
    problems = [p for found, *_ in stories + alone + kills for p in found]
    if not problems and (missing := (HAPPENED | TAKEN_OVER) - set().union(*(words for _, words in stories))):
        print(f"not measured: no story had {sorted(map(str, missing))}")
        return EXIT_UNMEASURED
    moments = {moment for _, _, *more in kills for moment in more[0]} if not problems else ()
    if not problems and len(moments) < KILL_MOMENTS:
        print(f"not measured: killed only after {sorted(moments)} calls")
        return EXIT_UNMEASURED
    print("\n".join(problems[:40]))
    print(f"RESULT: {STORIES} stories of {STEPS} rounds and {len(stories) - STORIES} set pieces told in 3 ways, {sum(n for _, n, *_ in alone + kills)} checks, {len(problems)} wrong")
    return EXIT_WRONG if problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
