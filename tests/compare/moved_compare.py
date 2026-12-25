#!/usr/bin/env python3
"""What the Rust tabd does when its ledger or its lock file is moved while it runs.

The ledger is removed, or another file is put in its place: a copy, an empty one, one that is no
database, a directory, another database, or a new ledger. Then comes a write or a read by HTTP, a
write or a count of the server itself, or an action by the socket. It is answered 503, and the
server ends with 75. The file in its place is as it was, and the ledger, put back, has every letter
that was answered with 200. A lock file that was moved ends it at the next write. A ledger that
cannot be opened but is the same was not moved.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/moved_compare.py
"""

import contextlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import harness
import server_harness
from admin_compare import SHORT, talk
from cases_send import OLD_TO_B, PREPARATION
from rust_probe import ROOT, program
from serve_compare import NO_ANSWER, exchange, signed, started
from tac_write_compare import EXIT_OK, EXIT_UNMEASURED, EXIT_WRONG

TRY_AGAIN = 75
END_SEC, STAYS_SEC = 10, 3
LOCK = "tabus.db.tabd-lock"
MOVED = {"error": "the ledger was moved; nothing was stored", "code": "LEDGER_MOVED", "message": "the ledger was moved; nothing was stored", "details": {}, "retry": "as_is"}
LETTER = {"from": "a", "to": ["b"], "subject": "s", "body": "b", "message_id": "dddddddd-2222-4000-8000-000000000000"}
WRITES = {
    "a letter": ("a", "POST", "/send", LETTER), "a registration": ("d", "POST", "/register", {"node": "d", "kind": "claude"}), "a new tac": ("a", "POST", "/tac_create", {"tac": "new"}),
    "a state": ("b", "POST", "/ack", {"node": "b", "message_id": OLD_TO_B, "state": "READ"}), "a beat": ("a", "POST", "/beat", {"node": "a"}),
    "a quiet time": ("a", "POST", "/snooze", {"node": "a", "minutes": 5}), "an opened letter": ("b", "POST", "/reopen", {"node": "b", "message_id": OLD_TO_B}),
    "a mailbox": ("b", "GET", "/mailbox?node=b", None), "lent letters": ("b", "GET", "/pull?node=b", None), "the letters of a tac": ("b", "GET", None, None),
    "what nodes do": ("a", "GET", "/who?node=a", None),
}
READS = {"unread mail": ("a", "GET", "/sent?node=a", None), "health": (None, "GET", "/health", None), "a check of a letter": ("a", "POST", "/send_check", LETTER)}
ACTIONS = {"disable": {"node": "a"}, "enable": {"node": "x"}, "purge": {"node": "d"}, "rotate-key": {"node": "a", "pubkey": "8" * 43}, "add-member": {"tac": "t", "node": "a"}}


def removed(path):
    os.rename(path, path + ".moved")


def replaced(path):
    """Puts a copy in the place of a file."""
    shutil.copy(path, path + ".copy")
    os.rename(path, path + ".moved")
    os.rename(path + ".copy", path)


def emptied(path):
    os.rename(path, path + ".moved")
    open(path, "w", encoding="ascii").close()


def garbage(path):
    os.rename(path, path + ".moved")
    with open(path, "wb") as fh:
        fh.write(b"not a database at all " * 400)


def directory(path):
    os.rename(path, path + ".moved")
    os.mkdir(path)


def another_database(path):
    with contextlib.closing(sqlite3.connect(path + ".another")) as con:
        con.execute("CREATE TABLE another (a TEXT)")
        con.commit()
    os.rename(path, path + ".moved")
    os.rename(path + ".another", path)


def whole(path):
    """The bytes of a file, or None when there is none."""
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as fh:
        return fh.read()


def content(path):
    """Every row and table of a ledger with its -wal, or None when it is not there."""
    if not os.path.exists(path):
        return None
    with contextlib.closing(sqlite3.connect(path)) as con:
        return list(con.iterdump())


class Server:
    """A server of its own over a copy of the prepared state."""

    def __init__(self, prepared, directory, tabd):
        shutil.copytree(prepared.dir, directory, symlinks=True)
        self.world = harness.World(directory, None, None)
        self.db, self.lock = self.world.db, os.path.join(self.world.home, LOCK)
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode = WAL")
            self.tac = con.execute("SELECT tac_id FROM tacs").fetchone()[0]
        self.tabd = tabd

    @contextlib.contextmanager
    def serving(self):
        port = server_harness.free_port()
        with started(self.tabd, self.world.home, self.db, port) as (code, log, self.process):
            if code is not None:
                raise harness.Unmeasured(f"it did not start: {log}")
            self.port = port
            yield self

    def http(self, node, method, target, fields):
        """(status, JSON) of a request."""
        self.world.epoch = int(time.time())
        target = target or f"/tac_messages?tac={self.tac}&node=b"
        body = "" if fields is None else json.dumps(fields)
        raw = signed(self.world, node or "a", method, target, body)
        return exchange(self.port, [raw])

    def ended(self, limit=END_SEC):
        """The exit code of the server, or None when it still runs after `limit` seconds."""
        try:
            return self.process.wait(limit)
        except subprocess.TimeoutExpired:
            return None


def after_a_move(server, what, move, ask, wanted):
    """Why a server whose file was moved does not answer `ask` as wanted, change nothing and end with
    75, or ""."""
    path = server.db if what == "ledger" else server.lock
    with server.serving():
        if server.http("a", "POST", "/send", {**LETTER, "message_id": "eeeeeeee-2222-4000-8000-000000000000"})[0] != 200:
            raise harness.Unmeasured("no letter was sent before the move")
        before = content(server.db)
        if not whole(server.db + "-wal"):
            return "nothing is in the -wal"
        move(path)
        put = whole(path)
        got = ask(server)
        code = server.ended()
        if got != wanted or code != TRY_AGAIN:
            return f"answered {got}, exit {code}"
    if move is removed and os.path.exists(path):
        return "it made the file again"
    if whole(path) != put:
        return "the file in its place was changed"
    if what == "ledger":
        if os.path.exists(path):
            os.rename(path, path + ".put")
        os.rename(path + ".moved", path)
    return "" if content(server.db) == before else "a row was changed"


def told(name):
    """What the request of this name is answered when the ledger was moved."""
    return 503, {"ok": False, "db": "error"} if name == "health" else MOVED


def others(new, blank):
    """[(name, problem)] of ledgers with another file in their place; `blank` is a new ledger."""

    def new_ledger(path):
        os.rename(path, path + ".moved")
        shutil.copy(blank, path)

    found, asked = [], {**WRITES, "unread mail": READS["unread mail"], "health": READS["health"]}
    enable = json.dumps({"action": "enable", "node": "x"}).encode() + b"\n"
    for move in (emptied, garbage, directory, another_database, new_ledger):
        for name, request in asked.items():
            found.append((f"{name}, {move.__name__}", after_a_move(new(), "ledger", move, lambda s, r=request: s.http(*r), told(name))))
        found.append((f"an action, {move.__name__}", after_a_move(new(), "ledger", move, lambda s: talk(s.world.home, enable), MOVED)))
        server = new()
        with server.serving():
            if server.http("a", "GET", "/status?node=a&lean=1", None)[0] != 200:
                raise harness.Unmeasured("no node waits")
            move(server.db)
            code = server.ended()
        found.append((f"a count of the server itself, {move.__name__}", "" if code == TRY_AGAIN else f"exit {code}"))
    server = new()
    with server.serving():
        os.chmod(server.db, 0)
        got = [server.http(*asked[name])[0] for name in ("a letter", "health")]
        stays = server.ended(0.5) is None
        os.chmod(server.db, 0o600)
        after = server.http(*asked["a letter"])[0]
    found.append(("a ledger that cannot be opened", "" if (got, stays, after) == ([500, 503], True, 200) else f"{got} {stays} {after}"))
    return found


def moves(new):
    """[(name, problem)] of part 1; `new` makes a server."""
    found, sent = [], (503, MOVED)
    for what in ("ledger", "lock file"):
        for move in (removed, replaced):
            for name, request in WRITES.items():
                found.append((f"{name}, the {what} was {move.__name__}", after_a_move(new(), what, move, lambda s, r=request: s.http(*r), sent)))
    for action, fields in ACTIONS.items():
        line = json.dumps({"action": action, "by": "me", **fields}).encode() + b"\n"
        for what in ("ledger", "lock file"):
            found.append((f"{action}, the {what} was replaced", after_a_move(new(), what, replaced, lambda s, line=line: talk(s.world.home, line), MOVED)))
    for name, request in READS.items():
        found.append((f"{name}, the ledger was removed", after_a_move(new(), "ledger", removed, lambda s, r=request: s.http(*r), told(name))))
    server = new()
    with server.serving():
        replaced(server.lock)
        got = [server.http(*request)[0] for request in READS.values()]
        found.append(("a read alone goes on", "" if got == [200] * len(READS) and server.ended(0.5) is None else f"{got}"))
    server = new()
    with server.serving():
        written = server.http(*WRITES["a beat"])[0]
        try:
            with contextlib.closing(sqlite3.connect(f"file:{server.db}?mode=ro", uri=True)) as con:
                read = con.execute("SELECT count(*) FROM nodes").fetchone()[0] > 0
        except sqlite3.OperationalError as e:
            read = f"{e}"
        found.append(("a served ledger can be opened read-only", "" if (written, read) == (200, True) else f"{written} {read}"))
    server = new()
    with server.serving():
        if server.http("a", "GET", "/status?node=a&lean=1", None)[0] != 200:
            raise harness.Unmeasured("no node waits")
        removed(server.db)
        code = server.ended()
        found.append(("a count of the server itself, the ledger was removed", "" if code == TRY_AGAIN and not os.path.exists(server.db) else f"exit {code}"))
    server = new()
    with server.serving():
        with contextlib.closing(sqlite3.connect(server.db)) as con:
            con.execute("UPDATE deliveries SET state = 'PROCESSED'")
            con.commit()
        with socket.create_connection(("127.0.0.1", server.port)) as waits:
            server.world.epoch = int(time.time())
            waits.sendall(signed(server.world, "b", "GET", "/pull?node=b"))
            time.sleep(0.7)
            replaced(server.lock)
            code, got = server.ended(STAYS_SEC), NO_ANSWER
        found.append(("one that waits for mail does not end the server while there is none", "" if code is None else f"exit {code} {got}"))
    return found


def compared(cases):
    """Takes a function of a maker of servers and a directory that returns [(name, problem)];
    prints what is wrong and returns the exit code."""
    python_build, tabd = harness.python_build("python", ROOT), program("tabd")
    with tempfile.TemporaryDirectory(prefix="tabc-m-", dir=SHORT) as work:
        work = os.path.realpath(work)
        _, home = harness.use_fake_tools(work, "#!/bin/sh\nprintf 'a\\ttrue\\n'\n")
        os.makedirs(os.path.join(home, ".claude", "sessions"))
        prepared, count = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION), iter(range(1000))
        found = cases(lambda: Server(prepared, os.path.join(work, str(next(count))), tabd), work)
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong")
    return EXIT_WRONG if wrong else EXIT_OK


def cases(new, work):
    blank = os.path.join(work, "blank", "tabus.db")
    os.makedirs(os.path.dirname(blank), mode=0o700)
    with started(program("tabd"), os.path.dirname(blank), blank, server_harness.free_port()) as (code, log, _):
        if code is not None:
            raise harness.Unmeasured(f"no new ledger was made: {log}")
    with contextlib.closing(sqlite3.connect(blank)) as con:
        con.execute("PRAGMA journal_mode = DELETE")
    return moves(new) + others(new, blank)


if __name__ == "__main__":
    try:
        sys.exit(compared(cases))
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
