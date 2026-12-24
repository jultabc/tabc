#!/usr/bin/env python3
"""What the Rust tabd does when its ledger or its lock file is moved while it runs, and when it is
started again.

1. The lock file or the ledger is removed, or replaced by another file of the same content; then
   comes a write by HTTP, a read, a write or a count of the server itself, or an action by the
   socket. The first of them that writes, or that finds no ledger, is answered 503; nothing is
   stored in either file, and the server ends with 75.
2. A server started on what is left makes no new ledger where one was served, unless the lock file
   is gone too. One that was cut short before it served starts again.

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
from serve_compare import NO_ANSWER, environment, exchange, signed, started
from tac_write_compare import EXIT_OK, EXIT_UNMEASURED, EXIT_WRONG

REFUSED, TRY_AGAIN = 2, 75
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
            con.execute("PRAGMA journal_mode = DELETE")  # the file alone is the ledger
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
        before = content(server.db)
        move(path)
        got = ask(server)
        code = server.ended()
        if got != wanted or code != TRY_AGAIN:
            return f"answered {got}, exit {code}"
    if any(content(p) not in (None, before, []) for p in (server.db, server.db + ".moved")) or (what == "ledger" and content(path + ".moved") != before):
        return "a row was changed"
    if move is removed and os.path.exists(path):
        return "it made the file again"
    return ""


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
        wanted = (503, {"ok": False, "db": "error"}) if name == "health" else sent
        found.append((f"{name}, the ledger was removed", after_a_move(new(), "ledger", removed, lambda s, r=request: s.http(*r), wanted)))
    server = new()
    with server.serving():
        replaced(server.lock)
        got = [server.http(*request)[0] for request in READS.values()]
        found.append(("a read alone goes on", "" if got == [200] * len(READS) and server.ended(0.5) is None else f"{got}"))
    server = new()
    with contextlib.closing(sqlite3.connect(server.db)) as con:
        con.execute("PRAGMA journal_mode = WAL")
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


def starts(new, work, tabd):
    """[(name, problem)] of part 2."""
    found = []

    def start(server):
        port = str(server_harness.free_port())
        with started(tabd, server.world.home, server.db, port) as (code, log, _):
            return code, log

    def expect(name, good, seen):
        found.append((name, "" if good else f"{seen}"))

    def served():
        server = new()
        with server.serving():
            pass
        return server

    for how, move in {"removed": removed, "emptied": emptied, "one without tables": lambda path: (removed(path), sqlite3.connect(path).execute("PRAGMA user_version = 1").connection.close())}.items():
        server = served()
        move(server.db)
        before = open(server.db, "rb").read() if os.path.exists(server.db) else None
        files = sorted(os.listdir(server.world.home))
        code, log = start(server)
        after = open(server.db, "rb").read() if os.path.exists(server.db) else None
        expect(f"a ledger that was {how}", code == REFUSED and "a tabd served a ledger at" in log and f"or remove {server.lock} to start" in log and before == after, (code, log, sorted(os.listdir(server.world.home)), files))
        os.remove(server.lock)
        code, log = start(server)
        expect(f"a ledger that was {how}, and its lock file is gone", code is None and "new ledger" in log, (code, log))
    server = served()
    before = content(server.db)
    code, log = start(server)
    expect("the same ledger again", code is None and "new ledger" not in log and content(server.db) == before, (code, log))
    server = served()
    os.remove(server.lock)
    code, log = start(server)
    expect("a lock file that is gone beside its ledger", code is None and "new ledger" not in log and os.path.getsize(server.lock), (code, log))
    server = served()
    size, inode = os.path.getsize(server.lock), os.stat(server.lock).st_ino
    start(server)
    expect("the lock file stays the same", (size, inode) == (os.path.getsize(server.lock), os.stat(server.lock).st_ino), size)
    server = new()
    with contextlib.closing(sqlite3.connect(server.db)) as con:
        con.execute("CREATE TABLE extra (a TEXT)")
    code, log = start(server)
    expect("a refused ledger leaves no mark", code == REFUSED and os.path.getsize(server.lock) == 0, (code, log))
    home = os.path.join(work, "cut short")
    os.makedirs(home, mode=0o700)
    open(os.path.join(home, LOCK), "w", encoding="ascii").close()
    with started(tabd, home, os.path.join(home, "tabus.db"), server_harness.free_port()) as (code, log, _):
        expect("one that was cut short before it served", code is None and "new ledger" in log, (code, log))
    return found


def main():
    python_build, tabd = harness.python_build("python", ROOT), program("tabd")
    with tempfile.TemporaryDirectory(prefix="tabc-m-", dir=SHORT) as work:
        work = os.path.realpath(work)
        _, home = harness.use_fake_tools(work, "#!/bin/sh\nprintf 'a\\ttrue\\n'\n")
        os.makedirs(os.path.join(home, ".claude", "sessions"))
        prepared, count = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION), iter(range(1000))

        def new():
            return Server(prepared, os.path.join(work, str(next(count))), tabd)

        found = moves(new) + starts(new, work, tabd)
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
