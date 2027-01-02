#!/usr/bin/env python3
"""Compare the Python doorbell and `tabd doorbell`, for bells that ring in a terminal.

1. Stories: letters come and are read, nodes ask for quiet, are removed and change their routes,
   the terminals answer in every way. Each step starts a doorbell for one round. Three tell the
   same story: Python, Rust, and both in turns on one ledger of rings. What they asked of the
   terminals, wrote in that ledger and said of each bell must be the same.
2. Starting: the exit codes, the lock between the two, the mode, the config, a signal.
3. One doorbell that runs on: a bell with an unknown outcome waits 30 seconds, rounds that are
   alike are noted once a minute, a ledger that cannot be opened is named and found again.
4. A ledger of letters without a column or a table, or with a route that cannot be read: the
   round failed, nothing is noted of that node, and its bell rings when the ledger is whole.
5. A ledger of rings that takes no new bell: nothing is typed. One that does not take what came of
   a bell: nothing is typed again within 30 seconds.
6. Killed anywhere in a round and started again: no letter stays without a bell.

`osascript` and `tmux` are scripts made here. Every ledger is in a new temporary directory.
Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/doorbell_compare.py
"""

import contextlib
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from harness import Unmeasured
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
SHAPE = os.path.join(ROOT, "rust", "tabc-core", "src", "ledger", "shape.sql")
PYTHON, RUST = (sys.executable, "-m", "tabus.doorbell"), (program("tabd"), "doorbell")
STORIES, STEPS, KILLS, AT_ONCE = 12, 14, 40, 12
LIMIT_SEC, LOOK_SEC = 30, 0.02
NODES = "abcdef"
THREAD = "0a1b2c3d-0000-4000-8000-0123456789ab"
TOLD_AGAIN = 5
KILLS_WRONG = 3  # after so many that are wrong, no more are made
PYTHON_FAILED = re.compile(r"round failed, \d+ in a row: (?:OperationalError: database is locked|RuntimeError: reentrant call).*")
OLD = "2026-01-01T00:00:00+00:00"
RING_WORD = re.compile(r"\] (?:LIVE |SHADOW |would ring )?(\S+) unread=(\d+)(?: -> (\w+) \(adapter ([^,]+), (\S+) matched\))?")

# Answers as the file `say` of the world tells it, and notes how it was called.
TOOL = f"""#!{sys.executable}
import json, os, sys, time
here = os.environ["FAKE_DIR"]
name = os.path.basename(sys.argv[0])
say = json.load(open(os.path.join(here, "say")))
if 'is ""' in sys.argv[-1]:
    print(0)  # no session of a terminal is without an identifier
    sys.exit()
last = sys.argv[-1] == "Enter"
with open(os.path.join(here, "asked"), "a") as fh:
    fh.write(json.dumps([name, *sys.argv[1:]]) + "\\n")
code, out, err = say["enter" if last else name]
time.sleep(say.get("sleep", 0))
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(code)
"""

ITERM_ANSWERS = [(0, "1\n", ""), (0, "1\n", ""), (0, "0\n", ""), (0, "2\n", ""), (0, "-2\n", ""), (0, "-1\n", ""), (0, "what\n", ""), (0, "", ""), (1, "1\n", "no"), (0, " 1 ", "")]
TMUX_ANSWERS = [(0, "", ""), (0, "", ""), (1, "", "can't find pane: %9\n"), (1, "", "error connecting to /s (No such file)\n"), (1, "", "no server running on /s\n"), (1, "", "other\n")]
ENTER_ANSWERS = [(0, "", ""), (1, "", "can't find pane: %9\n")]
ROUTES = [
    ("iterm2", "w0t1p0:AAAA-1"), ("iterm2", "BBBB"), ("iterm2", 'x:q"uo\\te'), ("iterm2", "x:"),
    ("tmux", "/tmp/s,1\t%9"), ("tmux", "/tmp/s"), ("tmux", "\t%9"), ("tmux", "/s\t%9\t%8"),
    ("codex-queue", THREAD), ("codex-queue", "no thread"), ("beep", "x"),
]
NAMES = ["a", "b", 'qu"o\\te', "tab\there", "한글 🐳", "line\nend", "del\x7fc1\x9bend"]


def is_control(character):
    return unicodedata.category(character) == "Cc"


def without_control(text):
    return "".join(c for c in text if not is_control(c))


class PythonFailed(Exception):
    """A round of the Python doorbell failed for a reason that is not in the story."""


class World:
    """A state directory with a ledger of letters, and the terminals of its nodes."""

    def __init__(self, work, name):
        self.dir = os.path.join(work, name)
        self.home, self.tools = os.path.join(self.dir, "home"), os.path.join(self.dir, "tools")
        for path in (self.home, self.tools):
            os.makedirs(path, mode=0o700)
        for tool in ("osascript", "tmux"):
            path = os.path.join(self.tools, tool)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(TOOL)
            os.chmod(path, 0o755)
        self.db = os.path.join(self.home, "tabus.db")
        self.rings = os.path.join(self.home, "data", "doorbell_ring.db")
        self.log = os.path.join(self.dir, "log")
        self.letters = 0
        self.say()
        with open(SHAPE, encoding="utf-8") as fh:
            shape = fh.read()
        # Stays open as a server would keep it, so that the files beside the ledger stay.
        self.con = sqlite3.connect(self.db, isolation_level=None, check_same_thread=False)
        self.con.execute("PRAGMA journal_mode = WAL")
        self.con.executescript(shape)
        for node in [*NODES, *NAMES[2:]]:
            self.con.execute("INSERT INTO nodes(node_id, last_heartbeat_at, registered_at) VALUES (?, ?, ?)", (node, OLD, OLD))
        self.con.execute("INSERT INTO tacs(tac_id, name, name_key, created_at) VALUES (?, 'topic', 'topic', ?)", (THREAD, OLD))

    def say(self, osascript=(0, "1\n", ""), tmux=(0, "", ""), enter=(0, "", ""), sleep=0):
        with open(os.path.join(self.dir, "say"), "w", encoding="utf-8") as fh:
            json.dump({"osascript": osascript, "tmux": tmux, "enter": enter, "sleep": sleep}, fh)

    def letter(self, node, sender="a", tac=None, broadcast=0, state="ACCEPTED"):
        self.letters += 1
        name = f"letter{self.letters}"
        self.con.execute(
            "INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, thread_id, tac_id, broadcast)"
            " VALUES (?, ?, ?, 's', 'b', 'h', 't', ?, ?)", (name, sender, OLD, tac, broadcast))
        self.con.execute(
            "INSERT INTO deliveries(message_id, recipient_id, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (name, node, state, OLD, OLD))

    def route(self, node, adapter, target, enter=0, revoked=None):
        self.con.execute("DELETE FROM tab_routes WHERE node_id = ? OR target = ?", (node, target))
        self.con.execute(
            "INSERT INTO tab_routes(node_id, adapter, target, registered_at, last_seen_at, revoked_at, auto_enter)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)", (node, adapter, target, OLD, OLD, revoked, enter))

    def env(self, **more):
        kept = {k: v for k, v in os.environ.items() if not k.startswith(("DOORBELL", "TABC", "CODEX"))}
        return {
            **kept, "HOME": self.dir, "TABC_HOME": self.home, "PYTHONPATH": ROOT, "FAKE_DIR": self.dir,
            "PATH": self.tools + os.pathsep + os.environ["PATH"], "DOORBELL_MODE": "LIVE", "DOORBELL_POLL_SEC": "0.5",
            "CODEX_APP_SERVER_SOCKET": os.path.join(self.dir, "none.sock"), "LOGNAME": "one", **more,
        }

    def start(self, command, **more):
        with open(self.log, "a", encoding="utf-8") as log:
            return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=self.env(**more), cwd=self.dir)

    def read(self, sql, *params):
        """Rows of the ledger of rings, or none when it is not made."""
        try:
            with contextlib.closing(sqlite3.connect(f"file:{self.rings}?mode=ro", uri=True, timeout=5)) as con:
                return con.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []

    def count(self, table):
        rows = self.read(f"SELECT count(*) FROM {table}")
        return rows[0][0] if rows else 0

    def one_round(self, command, **more):
        """Starts a doorbell, and ends it with a signal in or after its first round."""
        before = self.count("rounds")
        process = self.start(command, **more)
        try:
            wait(lambda: self.count("rounds") > before or process.poll() is not None, "a round")
            process.send_signal(signal.SIGTERM)
            code = process.wait(LIMIT_SEC)
        finally:
            process.kill()
            process.wait()
        if code != 0 or self.count("rounds") != before + 1:
            raise Unmeasured(f"exit {code}, {self.count('rounds') - before} rounds: {self.said()[-900:]}")

    def said(self):
        with open(self.log, encoding="utf-8") as fh:
            return fh.read()

    def python_worked(self):
        if failed := PYTHON_FAILED.search(self.said()):
            raise PythonFailed(failed.group())

    def asked(self):
        path = os.path.join(self.dir, "asked")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def typed(self):
        """What was asked of the terminals: for iTerm the session, the text and whether Enter
        follows, and for tmux the arguments, with no control characters."""
        found = []
        for name, *args in self.asked():
            if name == "tmux":
                found.append((name, *(without_control(one) if n == 6 else one for n, one in enumerate(args))))
                continue
            script = args[1]
            parts = re.search(r'\(id of s\) is ("(?:[^"\\]|\\.)*") .*write text ("(?:[^"\\]|\\.)*") newline NO', script, re.S)
            if parts is None or args[0] != "-e":
                raise Unmeasured(f"no such script is known: {script!r}")
            session, text = parts.groups()
            found.append((name, session, without_control(text), "(ASCII character 13) newline NO" in script and "return -2" in script))
        return found

    def seen(self):
        """What a doorbell did, with nothing of when it did it."""
        return {
            "asked": self.typed(),
            "letters": self.read("SELECT recipient, message_id FROM observations ORDER BY rowid"),
            "rings": self.read("SELECT recipient, high_id, unread, mode, outcome FROM rings ORDER BY id"),
            "rounds": self.read("SELECT mode, status, recipients, unread, would_ring, err FROM rounds ORDER BY id"),
            "starts": self.read("SELECT mode, os_user, by_who, why, pid > 1, ppid FROM starts ORDER BY id"),
            "said": [said_of_bell(m.groups()) for m in RING_WORD.finditer(self.said())],
            "times": sorted({bool(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+09:00", at)) for (at,) in self.read(
                "SELECT at FROM rings UNION SELECT at FROM rounds UNION SELECT at FROM starts UNION SELECT first_seen_at FROM observations")}),
            "shape": self.read("SELECT type, name, tbl_name FROM sqlite_schema ORDER BY name"),
            "columns": [self.read(f"PRAGMA table_info({t})") for t in ("observations", "rings", "rounds", "starts")],
        }

    def close(self):
        self.con.close()


def said_of_bell(found):
    """The words on one bell: those of a bell that was only noted have no outcome in Python, and
    a number that is not known is -1 or 0 there and "-" in Rust."""
    node, unread, outcome, adapter, fit = found
    if outcome in (None, "SHADOW_ONLY"):
        return node, unread, "SHADOW_ONLY", "-", None
    named = adapter not in ("-", "?", "metadata")
    return node, unread, outcome, adapter if named else "-", fit if named and fit not in ("-1", "-") else None


def wait(happened, what, limit=LIMIT_SEC):
    until = time.monotonic() + limit
    while not happened():
        if time.monotonic() > until:
            raise Unmeasured(f"no {what} within {limit}s")
        time.sleep(LOOK_SEC)


def step(world, dice):
    """One change of a story, drawn from `dice`; returns the mode of the round after it."""
    for _ in range(dice.randint(0, 4)):
        world.letter(dice.choice(NODES), dice.choice(NAMES), dice.choice([None, None, THREAD]), int(dice.random() < 0.2),
                     dice.choice(["ACCEPTED"] * 4 + ["CLAIMED", "INJECTED", "READ", "PROCESSED", "QUARANTINED", "DEAD"]))
    for _ in range(dice.randint(0, 3)):
        adapter, target = dice.choice(ROUTES)
        world.route(dice.choice(NODES), adapter, target, int(dice.random() < 0.5), dice.choice([None, None, None, OLD]))
    node, chance = dice.choice(NODES), dice.random()
    if chance < 0.2:
        world.con.execute("UPDATE deliveries SET state = 'READ' WHERE recipient_id = ?", (node,))
    elif chance < 0.45:
        until = dice.choice(["2999-01-01T00:00:00+00:00", "2999-01-01T00:00:00", OLD, "soon", "", None])
        world.con.execute("UPDATE nodes SET snooze_until = ? WHERE node_id = ?", (until, node))
    elif chance < 0.55:
        world.con.execute("INSERT OR IGNORE INTO removed_nodes VALUES (?, ?)", (node, OLD))
    elif chance < 0.65:
        world.con.execute("DELETE FROM removed_nodes")
    world.say(dice.choice(ITERM_ANSWERS), dice.choice(TMUX_ANSWERS), dice.choice(ENTER_ANSWERS))
    return dice.choice(["LIVE", "LIVE", "live ", "SHADOW"])


def story(work, number):
    """Problems of one story, the outcomes in it and how often it was told again. It is told again
    when a round of Python failed as PYTHON_FAILED has it."""
    for again in range(TOLD_AGAIN + 1):
        try:
            return *told(tempfile.mkdtemp(prefix=f"story {number} ", dir=work), number), again
        except PythonFailed as e:
            last = e
    raise Unmeasured(f"story {number}: Python failed {TOLD_AGAIN + 1} times: {last}")


def told(work, number):
    """Problems of one story told by Python, by Rust and by both in turns, and the outcomes in it."""
    tellers = {"python": (PYTHON,), "rust": (RUST,), "both": (PYTHON, RUST), "both, Rust first": (RUST, PYTHON)}
    found, raw = {}, {}
    for name, commands in tellers.items():
        world, dice = World(work, f"story {number} {name}"), random.Random(number)
        for n in range(STEPS):
            mode = step(world, dice)
            try:
                world.one_round(commands[n % len(commands)], DOORBELL_MODE=mode, DOORBELL_BY="me", DOORBELL_WHY=f"step {n}")
            except (Unmeasured, subprocess.TimeoutExpired) as e:
                world.python_worked()
                if name == "python":
                    raise
                world.close()
                return [f"story {number}, {name}, step {n}: {e}"], set()
        found[name], raw[name] = world.seen(), world.asked()
        world.python_worked()
        world.close()
    problems = []
    for name in list(tellers)[1:]:
        for part, want in found["python"].items():
            if found[name][part] != want:
                pairs = [(w, g) for w, g in zip(want, found[name][part]) if w != g][:2]
                problems.append(f"story {number}, {name}: {part} differ ({len(want)} and {len(found[name][part])}): {pairs}")
    if any(is_control(c) and (c != "\n" or one[0] == "tmux") for one in raw["rust"] for c in one[-1]):
        problems.append(f"story {number}: Rust typed a control character")
    told = found["python"]
    if told["times"] != [True]:
        problems.append(f"story {number}: a time is not written as expected")
    return problems, {word for *_, word in told["rings"]}


def without_end(part, *args):
    """What a part returns; that a Rust doorbell did not do what the part waited for is a problem."""
    try:
        return part(*args)
    except (Unmeasured, subprocess.TimeoutExpired, OSError) as e:
        return [f"{part.__name__}: {e}"], 0


def finished(world, command, **more):
    process = world.start(command, **more)
    try:
        return process.wait(LIMIT_SEC)
    finally:
        process.kill()
        process.wait()


def starting(work):
    """Problems of how the two start and end."""
    problems, codes = [], {}
    for name, command in (("python", PYTHON), ("rust", RUST)):
        world = World(work, f"start {name}")
        codes[name] = [
            finished(world, command, DOORBELL_MODE="LOUD"), finished(world, command, DOORBELL_MODE=""),
            finished(world, command, DOORBELL_POLL_SEC="0"), finished(world, command, DOORBELL_POLL_SEC="often"),
        ]
        codes[name].append(sorted(set(os.listdir(world.home)) - {"tabus.db", "tabus.db-wal", "tabus.db-shm"}))
        world.close()
    if codes["python"] != codes["rust"]:
        problems.append(f"refused starts differ: {codes}")
    for first, second in ((PYTHON, RUST), (RUST, PYTHON), (RUST, RUST)):
        world = World(work, f"lock {first[-1]} {second[-1]} {first == second}")
        holder = world.start(first)
        try:
            wait(lambda: world.count("rounds") > 0, "a round")
            code, starts = finished(world, second), world.count("starts")
            with open(os.path.join(world.home, "lock-doorbell"), encoding="utf-8") as fh:
                pid = fh.read().strip()
            if (code, starts, pid) != (75, 1, str(holder.pid)) or f"(pid {holder.pid})" not in world.said():
                problems.append(f"a second doorbell {second[-1]} beside {first[-1]}: exit {code}, {starts} starts, lock {pid}")
        finally:
            holder.kill()
            holder.wait()
        if first == RUST:
            code, state = shown(world)
            if code != 0 or state["pid"] != holder.pid or state["round_at"] is None or state["failing"]:
                problems.append(f"the state of a doorbell that rings: exit {code}, {state}")
        world.one_round(second)  # the lock of one that was killed is free
        world.close()
    world = World(work, "signal")
    process = world.start(RUST, DOORBELL_POLL_SEC="600")
    wait(lambda: world.count("rounds") > 0, "a round")
    time.sleep(0.3)
    started = time.monotonic()
    process.send_signal(signal.SIGINT)
    code, took = process.wait(LIMIT_SEC), time.monotonic() - started
    if code != 0 or took > 1:
        problems.append(f"a signal while it sleeps: exit {code} after {took:.1f}s")
    if shown(world)[0] != 1 or not shown(world)[1]["stopped_at"]:
        problems.append("a doorbell that was stopped is shown as one that works")
    state = state_of(world)
    for at, stopped, want in ((OLD, None, 1), (state["at"], None, 0), ("2999-01-01T00:00:00+00:00", None, 1)):
        with open(os.path.join(world.home, "doorbell.json"), "w", encoding="utf-8") as fh:
            json.dump({**state, "at": at, "stopped_at": stopped}, fh)
        if shown(world)[0] != want:
            problems.append(f"a state of {at} is shown with exit {shown(world)[0]}")
    os.remove(os.path.join(world.home, "doorbell.json"))
    if shown(world)[0] != 1:
        problems.append("without a state file there is no error")
    world.close()
    return problems, 16


def shown(world):
    r = subprocess.run([RUST[0], "admin", "doorbell"], capture_output=True, text=True, env=world.env(), timeout=LIMIT_SEC)
    return r.returncode, json.loads(r.stdout.split("\n", 1)[1]) if r.stdout else None


def state_of(world):
    with open(os.path.join(world.home, "doorbell.json"), encoding="utf-8") as fh:
        return json.load(fh)


def is_waited(took):
    """Whether a bell with an unknown outcome was left alone for its 30 seconds; a busy computer may take longer."""
    return 29 < took < 45


def running_on(work):
    """Problems of one Rust doorbell that runs through many rounds."""
    problems = []
    world = World(work, "long")
    world.route("a", "tmux", "/s\t%1")
    world.route("b", "tmux", "/s\t%2")
    world.letter("a", "b")
    world.say(tmux=(1, "", "other"))
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: world.asked(), "bell")
        rung = time.monotonic()
        time.sleep(3)
        if len(world.asked()) != 1:
            problems.append(f"a bell with an unknown outcome was rung {len(world.asked())} times in 3 seconds")
        if not state_of(world)["round_at"]:
            problems.append("after its first rounds the state has no round")
        world.letter("b", "a")
        wait(lambda: len(world.asked()) > 1, "bell of another node")
        world.say()
        wait(lambda: len(world.asked()) > 2, "second try", 50)
        took = time.monotonic() - rung
        if not is_waited(took):
            problems.append(f"tried again after {took:.1f}s")
        wait(lambda: ("a", "SUCCESS") in world.read("SELECT recipient, outcome FROM rings"), "outcome")
        time.sleep(1)
        rounds = world.read("SELECT recipients, unread, would_ring FROM rounds ORDER BY id")
        if len(rounds) > 10 or any(one == next_one for one, next_one in zip(rounds, rounds[1:])):
            problems.append(f"rounds noted within a minute: {rounds}")
        # The ledger of letters goes away and comes back.
        os.rename(world.db, world.db + ".away")
        # The round in which it goes away can fail with another code.
        wait(lambda: (state_of(world)["failing"] or {}).get("code") == 14, "failing round")
        if state_of(world)["failing"]["ledger"] != "letters":
            problems.append(f"a ledger that is not there is shown as {state_of(world)['failing']}")
        if shown(world)[0] != 1:
            problems.append("a doorbell whose rounds fail is shown as one that works")
        world.letter("a", "b")
        os.rename(world.db + ".away", world.db)
        wait(lambda: ("a", 3) in world.read("SELECT recipient, high_id FROM rings WHERE outcome = 'SUCCESS'"), "bell after it came back")
        wait(lambda: not state_of(world)["failing"], "state without a failure")
        # The files beside the ledger of rings are taken away: what comes then is there for others.
        for end in ("-wal", "-shm"):
            os.unlink(world.rings + end)
        world.letter("a", "b")
        wait(lambda: ("a", 4) in world.read("SELECT recipient, high_id FROM rings WHERE outcome = 'SUCCESS'"), "ring that others see")
        rung = len(world.asked())
        time.sleep(1)
        if len(world.asked()) != rung:
            problems.append("bells are rung again after the files beside the ledger went away")
        # The ledger of rings is taken away: the next round makes another with its tables.
        for end in ("", "-wal", "-shm"):
            os.rename(world.rings + end, world.rings + end + ".old")
        wait(lambda: world.count("rounds") > 0, "round in a new ledger")
        # The file stays, and a table in it goes away.
        for table in ("observations", "rounds", "rings"):
            with contextlib.closing(sqlite3.connect(world.rings, isolation_level=None, timeout=5)) as con:
                con.execute(f"DROP TABLE {table}")
            before = len(world.asked())
            world.letter("a", "b")
            wait(lambda: len(world.asked()) > before, f"bell after {table} went away")
            wait(lambda: not state_of(world)["failing"], f"round that is made after {table} went away")
        if process.poll() is not None:
            problems.append(f"it ended with {process.returncode}")
    finally:
        process.kill()
        process.wait()
    world.close()
    return problems, 15


def cannot_open(work):
    """Problems when a ledger cannot be opened: too few descriptors, no file beside it."""
    problems = []
    world = World(work, "few files")
    world.route("a", "tmux", "/s\t%1")
    world.letter("a", "b")
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: world.asked(), "bell")
        opened = len(subprocess.run(["lsof", "-a", "-p", str(process.pid), "-d", "0-999"], capture_output=True, text=True, timeout=LIMIT_SEC).stdout.splitlines()) - 1
    finally:
        process.kill()
        process.wait()
    world.letter("a", "b")
    before = len(world.asked())
    process = world.start(("sh", "-c", f'ulimit -n {opened} && exec "$@"', "sh", *RUST), DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: process.poll() is not None or "round failed" in world.said() or len(world.asked()) > before, "answer to few descriptors")
        if len(world.asked()) == before and not re.search(r"ledger of (letters|rings): .*\(code \d+\)", world.said()):
            problems.append(f"few descriptors are told without a ledger or a code: {world.said()[-400:]}")
    finally:
        process.kill()
        process.wait()
    world.one_round(RUST)
    if len(world.asked()) == before:
        problems.append("after too few descriptors the letter is not rung for")
    world.close()

    # Every Rust program closed the ledgers; Python opens them read-only.
    for path in (world.db, world.rings):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
                con.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        except sqlite3.Error as e:
            problems.append(f"{os.path.basename(path)} cannot be opened read-only afterwards: {e}")

    world = World(work, "no wal")
    world.route("a", "tmux", "/s\t%1")
    world.letter("a", "b")
    world.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    world.con.close()
    for end in ("-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(world.db + end)
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: "round failed" in world.said() or world.asked(), "answer to a ledger without its other files")
        world.con = sqlite3.connect(world.db, isolation_level=None)
        world.con.execute("UPDATE nodes SET kind = 'x'")
        wait(lambda: world.asked(), "bell when the files are there again")
    finally:
        process.kill()
        process.wait()
    world.close()
    return problems, 5


def not_whole(work):
    """Problems with a ledger of letters that lacks something, and with a route of no text."""
    problems = []
    cases = [
        ("broadcast", "ALTER TABLE messages RENAME COLUMN broadcast TO old", "ALTER TABLE messages RENAME COLUMN old TO broadcast"),
        ("auto_enter", "ALTER TABLE tab_routes RENAME COLUMN auto_enter TO old", "ALTER TABLE tab_routes RENAME COLUMN old TO auto_enter"),
        ("removed_nodes", "ALTER TABLE removed_nodes RENAME TO old", "ALTER TABLE old RENAME TO removed_nodes"),
        ("bell of a", "UPDATE tab_routes SET target = x'00ff' WHERE node_id = 'a'", "UPDATE tab_routes SET target = '/s\t%1' WHERE node_id = 'a'"),
    ]
    for lacks, spoil, mend in cases:
        for mode, outcome in (("LIVE", "SUCCESS"), ("SHADOW", "SHADOW_ONLY")):
            world, case = World(work, f"{lacks} {mode}"), f"{mode}, {lacks}"
            for number, node in enumerate("ab", 1):
                world.route(node, "tmux", f"/s\t%{number}")
                world.letter(node, "c")
            world.con.execute(spoil)
            process = world.start(RUST, DOORBELL_MODE=mode, DOORBELL_POLL_SEC="0.1")
            try:
                wait(lambda: world.count("rounds") > 2, "rounds")
                failing, code = state_of(world)["failing"], shown(world)[0]
                if code != 1 or not failing or failing["ledger"] != "letters" or lacks not in failing["why"]:
                    problems.append(f"{case}: shown with exit {code}, {failing}")
                if not re.search(f"round failed.*ledger of letters: .*{lacks}", world.said()):
                    problems.append(f"{case}: not told: {world.said()[-400:]}")
                if {status for (status,) in world.read("SELECT status FROM rounds")} != {"ERROR"}:
                    problems.append(f"{case}: a round that failed is noted as made")
                rings = world.read("SELECT recipient, outcome FROM rings")
                if rings != ([("b", outcome)] if lacks == "bell of a" else []):
                    problems.append(f"{case}: rings {rings}")
                world.con.execute(mend)
                wait(lambda: not state_of(world)["failing"], "state without a failure")
                rings = sorted(world.read("SELECT recipient, outcome FROM rings"))
                if rings != [("a", outcome), ("b", outcome)] or len(world.asked()) != (2 if mode == "LIVE" else 0):
                    problems.append(f"{case}: when it is whole again {rings}, asked {len(world.asked())} times")
            finally:
                process.kill()
                process.wait()
            world.close()
    return problems, 5 * 2 * len(cases)


def resting(work):
    """Problems of a Rust doorbell that waits long for its next round."""
    world = World(work, "resting")
    process = world.start(RUST, DOORBELL_POLL_SEC="600")
    try:
        wait(lambda: world.count("rounds") > 0, "a round")
        time.sleep(1)
        first = state_of(world)
        wait(lambda: state_of(world)["at"] != first["at"], "newer state while it rests", 90)
        last, rounds = state_of(world), world.count("rounds")
    finally:
        process.kill()
        process.wait()
    world.close()
    alike = {**last, "at": first["at"]} == first and rounds == 1
    return [] if alike else [f"a doorbell at rest: {first}, then {last}, {rounds} rounds"], 1


def not_noted(work):
    """Problems with a ledger of rings that takes no new bell, or not what came of one."""
    problems = []
    for refused, typed, outcomes in (("INSERT", 0, []), ("UPDATE", 1, ["UNKNOWN"])):
        world = World(work, f"no {refused}")
        world.route("a", "tmux", "/s\t%1")
        world.one_round(RUST)
        with contextlib.closing(sqlite3.connect(world.rings, isolation_level=None)) as con:
            con.execute(f"CREATE TRIGGER refuse BEFORE {refused} ON rings BEGIN SELECT RAISE(ABORT, 'refused here'); END")
        world.letter("a", "b")
        process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
        try:
            wait(lambda: state_of(world)["failing"] or state_of(world)["pid"] == process.pid and world.asked(), "failing round")
            time.sleep(3)
            if len(world.asked()) != typed:
                problems.append(f"{refused} refused: typed {len(world.asked())} times in 3 seconds")
            if "ledger of rings: refused here" not in world.said():
                problems.append(f"{refused} refused: not told")
            rings = [outcome for (outcome,) in world.read("SELECT outcome FROM rings")]
            if rings != outcomes:
                problems.append(f"{refused} refused: rings {rings}")
        finally:
            process.kill()
            process.wait()
        with contextlib.closing(sqlite3.connect(world.rings, isolation_level=None)) as con:
            con.execute("DROP TRIGGER refuse")
        world.one_round(RUST)
        if len(world.asked()) != typed + 1 or ("SUCCESS",) not in world.read("SELECT outcome FROM rings"):
            problems.append(f"{refused} refused: afterwards typed {len(world.asked())} times")
        world.close()
    world = World(work, "gone while typing")
    world.route("a", "tmux", "/s\t%1")
    world.letter("a", "b")
    world.say(sleep=1)
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: world.asked(), "bell")
        with contextlib.closing(sqlite3.connect(world.rings, isolation_level=None, timeout=5)) as con:
            con.execute("DELETE FROM rings")
        time.sleep(3)
        rings = world.read("SELECT outcome FROM rings")
        if len(world.asked()) != 1 or rings != [("SUCCESS",)]:
            problems.append(f"its row is gone while it types: typed {len(world.asked())} times, rings {rings}")
    finally:
        process.kill()
        process.wait()
    world.close()
    return problems, 9


def slow_and_not_noted(work):
    """Problems with a slow terminal when what came of its bell cannot be noted: it is asked again
    30 seconds after that failed."""
    world = World(work, "slow")
    world.route("a", "tmux", "/s\t%1")
    world.one_round(RUST)
    with contextlib.closing(sqlite3.connect(world.rings, isolation_level=None)) as con:
        con.execute("CREATE TRIGGER refuse BEFORE UPDATE ON rings BEGIN SELECT RAISE(ABORT, 'refused here'); END")
    world.letter("a", "b")
    world.say(sleep=5)
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: "refused here" in world.said(), "failing round")
        failed = time.monotonic()
        wait(lambda: len(world.asked()) > 1, "second try", 50)
        took = time.monotonic() - failed
    finally:
        process.kill()
        process.wait()
    world.close()
    return [] if is_waited(took) else [f"a slow bell that was not noted is rung again after {took:.1f}s"], 1


def long_round(work):
    """Problems of the state while a round still goes on: it is written after the first bell."""
    world = World(work, "long round")
    for number, node in enumerate("ab"):
        world.route(node, "tmux", f"/s\t%{number}")
        world.letter(node, "c")
    world.say(sleep=3)
    process = world.start(RUST)
    try:
        wait(lambda: len(world.asked()) == 2, "second bell")
        is_written = os.path.exists(os.path.join(world.home, "doorbell.json"))
        problems = [] if is_written and state_of(world)["round_at"] is None else ["in a long round the state is not written"]
    finally:
        process.kill()
        process.wait()
    world.close()
    return problems, 1


def missed(work):
    """Problems with a bell for which no terminal is found, or several: it is left alone for 30
    seconds, and one that is registered anew rings at once."""
    problems = []
    world = World(work, "missed")
    world.route("a", "tmux", "/s\t%1")
    world.route("b", "iterm2", "BBBB")
    world.letter("a", "c")
    world.letter("b", "c")
    world.say(tmux=(1, "", "can't find pane"), osascript=(0, "2\n", ""))
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        wait(lambda: len(world.asked()) == 2, "bells")
        missed_at = time.monotonic()
        time.sleep(2)
        world.letter("a", "c")
        time.sleep(2)
        if len(world.asked()) != 2:
            problems.append(f"bells that did not ring were rung {len(world.asked())} times in 4 seconds")
        world.route("a", "tmux", "/s\t%2")
        wait(lambda: len(world.asked()) == 3, "bell that is registered anew", 5)
        if world.asked()[2][5] != "%2":
            problems.append(f"after a new registration this was asked: {world.asked()[2]}")
        world.con.execute("UPDATE tab_routes SET last_seen_at = 'later' WHERE node_id = 'a'")
        wait(lambda: len(world.asked()) == 4, "bell that is registered anew at its old address", 5)
        world.say()
        wait(lambda: ("b", "SUCCESS") in world.read("SELECT recipient, outcome FROM rings"), "bell that is there again", 50)
        if not is_waited(time.monotonic() - missed_at):
            problems.append(f"a bell that did not ring was rung again after {time.monotonic() - missed_at:.1f}s")
    finally:
        process.kill()
        process.wait()
    world.close()
    return problems, 4


def beside_a_writer(work):
    """Problems when another program writes to the ledger of rings all the time."""
    world = World(work, "writer")
    for number, node in enumerate(NODES):
        world.route(node, "tmux", f"/s\t%{number}")
        world.letter(node, "b")
    world.one_round(RUST)
    before, until, more_at = len(world.asked()), time.monotonic() + 8, 0
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    try:
        with contextlib.closing(sqlite3.connect(world.rings, isolation_level=None, timeout=5)) as con:
            while time.monotonic() < until:
                con.execute("INSERT OR REPLACE INTO starts (id, at, mode) VALUES (99, 'x', 'x')")
                time.sleep(0.001)  # so that another program gets its turn
                if time.monotonic() > more_at:
                    more_at = time.monotonic() + 0.1
                    for node in NODES:
                        world.letter(node, "b")
        rung = len(world.asked()) - before
    finally:
        process.kill()
        process.wait()
    world.close()
    if rung < 50:
        return [f"beside a writer only {rung} bells were rung"], 1
    return [f"beside a writer: {world.said()[-300:]}"] if "round failed" in world.said() else [], 1


def killed(work, number, took):
    """Problems of a doorbell that was killed at a moment of its rounds, and then of the next."""
    world = World(work, f"killed {number}")
    nodes = {"a": "/s\t%1", "b": "/s\t%2", "c": "/s\t%3"}
    for node, target in nodes.items():
        world.route(node, "tmux", target, enter=1)
        world.letter(node, "d")
    world.say(sleep=0.02)
    process = world.start(RUST, DOORBELL_POLL_SEC="0.1")
    time.sleep(took * 1.3 * number / KILLS)
    process.kill()
    process.wait()
    time.sleep(0.1)  # a terminal program it had started ends by itself
    rung_before = {row[0] for row in world.read("SELECT recipient FROM rings WHERE outcome = 'SUCCESS'")}
    lines_before = len(world.asked())
    world.one_round(RUST)
    problems = []
    lines = [one[5] for one in world.asked() if one[-1] != "Enter"]
    again = [one[5] for one in world.asked()[lines_before:] if one[-1] != "Enter"]
    for node, target in nodes.items():
        pane = target.split("\t")[1]
        done = world.read("SELECT count(*) FROM rings WHERE recipient = ? AND outcome = 'SUCCESS'", node)[0][0]
        if done != 1 or pane not in lines:
            problems.append(f"kill {number}: {node} has {done} rings, typed {lines.count(pane)} times")
        if node in rung_before and pane in again:
            problems.append(f"kill {number}: {node} was rung again after it was noted")
        if lines.count(pane) > 2:
            problems.append(f"kill {number}: {node} was typed {lines.count(pane)} times")
    world.close()
    return problems, len(rung_before)


def main():
    if not os.path.exists(RUST[0]):
        print(f"no program at {RUST[0]}: build it first")
        return EXIT_UNMEASURED
    work = tempfile.mkdtemp(prefix="tabc-compare-doorbell-")
    try:
        with ThreadPoolExecutor(AT_ONCE) as pool:
            alone = [pool.submit(without_end, part, work) for part in (running_on, cannot_open, starting, not_whole, resting, not_noted, slow_and_not_noted, long_round, missed, beside_a_writer)]
            stories = list(pool.map(lambda n: story(work, n), range(STORIES)))
            alone = [one.result() for one in alone]
        world = World(work, "a whole round")
        for n, node in enumerate("abc"):
            world.route(node, "tmux", f"/s\t%{n}", enter=1)
            world.letter(node, "d")
        world.say(sleep=0.02)
        started = time.monotonic()
        process = world.start(RUST)
        try:
            wait(lambda: len(world.read("SELECT 1 FROM rings WHERE outcome = 'SUCCESS'")) == 3, "three rings")
            took = time.monotonic() - started
        finally:
            process.kill()
            process.wait()
        world.close()
        kills = []
        while len(kills) < KILLS and sum(bool(found) for found, _ in kills) < KILLS_WRONG:
            kills.append(without_end(killed, work, len(kills), took))
    except Unmeasured as e:
        print(f"not measured: {e}")
        return EXIT_UNMEASURED
    except Exception:
        traceback.print_exc()
        return EXIT_UNMEASURED
    finally:
        shutil.rmtree(work, ignore_errors=True)
    problems = [p for part in (stories, alone, kills) for found, *_ in part for p in found]
    outcomes = set().union(*(words for _, words, _ in stories))
    missing = {"SUCCESS", "TEXT_ONLY", "SHADOW_ONLY", "FAILED", "UNKNOWN", "NOT_MINE", "GONE", "UNSUPPORTED"} - outcomes
    if not problems and (missing or len({rung for _, rung in kills}) < 3):
        print(f"not measured: outcomes that no story had {sorted(missing)}, rings before a kill {sorted({r for _, r in kills})}")
        return EXIT_UNMEASURED
    print("\n".join(problems[:40]))
    print(f"RESULT: {STORIES} stories of {STEPS} rounds told in 4 ways, {sum(n for _, n in alone)} checks of one doorbell, {len(kills)} kills, {len(problems)} wrong, {sum(again for *_, again in stories)} stories told again")
    return EXIT_WRONG if problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
