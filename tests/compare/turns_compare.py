#!/usr/bin/env python3
"""The Rust and the Python tabd take turns at one ledger, and each is killed while it stores.

Each of TURNS serves what the one before left, its -wal included. In a turn a node is registered, a
tac is made and gets members, a letter goes to the tac of every turn so far, and a reader opens one
of the turn before. Then several senders store letters until the server is killed.

1. Every letter that was answered with 200 is there after the kill and is shown by the next server;
   the ledger has its text. One that was not answered is there with its delivery or not at all.
2. SQLite finds the ledger whole after each kill. The Rust server always leaves something in the
   -wal; the Python server only when it is killed during a request.
3. What a turn registered and made is of use in all later ones.

Only a process is killed here; a machine that loses its power is not looked at.

The ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does not, 2
something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/turns_compare.py
"""

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import harness
from cases_send import PREPARATION
from moved_compare import whole
from reads_compare import summary
from rust_probe import ROOT, program
from serve_compare import exchange, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
TURNS = ("rust", "python") * 3
SENDERS = "abcd"  # each to the next one
FEWEST = 5  # letters to be stored by each sender before the kill
STORE_LIMIT_SEC = 30
READER = "c"


class Turns:
    """One ledger, and what each turn left in it."""

    def __init__(self, world, builds):
        self.world, self.builds, self.found = world, builds, []
        self.letters = {}  # {id: (who may read it, text)} of those answered with 200
        self.tacs, self.nodes, self.last, self.read, self.wals = [], [], [], None, 0

    def expect(self, name, good, seen=""):
        self.found.append((name, "" if good else f"{seen}" or "it does not hold"))

    def ask(self, node, method, target, /, **fields):
        self.world.epoch = int(time.time())
        body = json.dumps(fields) if method == "POST" else ""
        return exchange(self.world.port, [signed(self.world, node, method, target, body)])

    def send(self, sender, reader, text, **to):
        """The id of a letter, and the status it was answered with."""
        id = str(uuid.uuid4())
        status, _ = self.ask(sender, "POST", "/send", **{"from": sender}, subject=text, body=text, message_id=id, **to)
        if status == 200:
            self.letters[id] = (reader, text)
        return id, status

    def shown(self, id):
        """Whether the server shows this letter; a thread has the subject, not the body."""
        reader, text = self.letters[id]
        status, body = self.ask(reader, "GET", f"/thread?node={reader}&id={id}")
        return status == 200 and any(one["id"] == id and one["subject"] == text for one in body["messages"])

    def made(self, tag, number):
        """Registers a node and makes a tac, and uses those of every turn so far."""
        node = f"turn{number}"
        said = self.world.run(harness.Step(("register", "--node", node, "--kind", "script")))
        self.expect(f"{tag}: a node is registered", said["exit"] == 0, said)
        status, body = self.ask("a", "POST", "/tac_create", node="a", tac=f"tac of {node}", by="a")
        self.expect(f"{tag}: a tac is made", status == 200, body)
        self.tacs.append(re.search(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", json.dumps(body))[0])
        self.nodes.append(node)
        for member in ("a", READER, node):
            status, body = self.ask("a", "POST", "/tac_add", node=member, tac=self.tacs[-1], by="a")
            self.expect(f"{tag}: the tac gets {member}", status == 200, body)
        for tac, member in zip(self.tacs, self.nodes):
            _, status = self.send(member, member, f"{tag} to the tac of {member}", tac=tac)
            self.expect(f"{tag}: {member} sends to its tac", status == 200, status)

    def opened(self, tag):
        """The letter the turn before has read is settled, and one it has stored is opened and read."""
        if self.read:
            self.acked(f"{tag}: the letter the turn before has read is settled", self.read, "PROCESSED")
        for id in [id for id in self.last if self.letters[id][0] == READER][:1]:
            said = self.world.run(harness.Step(("open", "--node", READER, "--id", id)))
            self.expect(f"{tag}: a letter of the turn before is opened", said["exit"] == 0 and self.letters[id][1] in said["stdout"], said)
            self.acked(f"{tag}: that letter is read", id, "READ")
            self.read = id

    def acked(self, name, id, state):
        said = self.world.run(harness.Step(("ack", "--node", READER, "--id", id, "--state", state)))
        self.expect(name, said["exit"] == 0, said)

    def killed_while_storing(self, tag):
        """Kills the server while every sender stores letters. Returns the ids without an answer."""
        counts, lost, over = dict.fromkeys(SENDERS, 0), [], threading.Event()

        def store(sender, reader):
            while not over.is_set():
                id, status = self.send(sender, reader, f"{tag} {sender} {counts[sender]} 🐳", to=[reader])
                if status != 200:
                    lost.append((id, status))
                    return
                counts[sender] += 1

        threads = [threading.Thread(target=store, args=(one, SENDERS[(n + 1) % len(SENDERS)])) for n, one in enumerate(SENDERS)]
        for thread in threads:
            thread.start()
        until = time.monotonic() + STORE_LIMIT_SEC
        while min(counts.values()) < FEWEST and time.monotonic() < until and any(one.is_alive() for one in threads):
            time.sleep(0.001)
        self.world.proc.kill()
        self.world.proc.wait()
        over.set()
        for thread in threads:
            thread.join()
        if min(counts.values()) < FEWEST:
            raise harness.Unmeasured(f"{tag}: the senders stored {counts}")
        refused = [one for one in lost if isinstance(one[1], int)]
        self.expect(f"{tag}: no letter was refused before the kill", not refused, refused)
        return [id for id, _ in lost]

    def left(self, tag, unanswered):
        """What is in the ledger once its server is killed."""
        wal = whole(self.world.db + "-wal") or b""
        self.wals += bool(wal)
        if not wal and self.world.server.name == "rust":
            raise harness.Unmeasured(f"{tag}: nothing is left in the -wal")
        with contextlib.closing(sqlite3.connect(f"file:{self.world.db}?mode=ro", uri=True)) as con:
            said = con.execute("PRAGMA integrity_check").fetchall()
            stored = dict(con.execute("SELECT id, body FROM messages"))
            sent_on = {id for id, in con.execute("SELECT message_id FROM deliveries")}
        if (whole(self.world.db + "-wal") or b"") != wal:
            raise harness.Unmeasured(f"{tag}: looking at the ledger changed its -wal")
        self.expect(f"{tag}: the ledger is whole", said == [("ok",)], said)
        missing = [id for id, (_, text) in self.letters.items() if stored.get(id) != text]
        self.expect(f"{tag}: every answered letter is stored", not missing, f"{len(missing)} of {len(self.letters)} missing: {missing[:3]}")
        half = [id for id in unanswered if (id in stored) != (id in sent_on)]
        self.expect(f"{tag}: no letter is stored by half", not half, half)

    def turn(self, number, name):
        tag, before = f"turn {number} {name}", len(self.letters)
        self.world.server = self.builds[name]
        self.world.epoch = int(time.time())
        with self.world.serving():
            hidden = [id for id in self.last if not self.shown(id)]
            self.expect(f"{tag}: it shows the letters of the turn before", not hidden, f"{len(hidden)} of {len(self.last)}: {hidden[:3]}")
            self.opened(tag)
            self.made(tag, number)
            unanswered = self.killed_while_storing(tag)
        self.left(tag, unanswered)
        self.last = list(self.letters)[before:]


def main():
    with tempfile.TemporaryDirectory(prefix="tabc-turns-compare-") as work:
        work = os.path.realpath(work)
        harness.use_fake_tools(work, "#!/bin/sh\n")
        python = harness.python_build("python", ROOT)
        rust = harness.Build("rust", (program("tabd"),), python.tabc, ROOT)
        world = harness.prepare(os.path.join(work, "one"), python, PREPARATION)
        world.running = True
        turns = Turns(world, {"python": python, "rust": rust})
        for number, name in enumerate(TURNS, 1):
            turns.turn(number, name)
    wrong = [(name, problem) for name, problem in turns.found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {summary(problem)}")
    print(f"RESULT: {len(turns.found)} checks, {len(wrong)} wrong, {len(turns.letters)} letters, {len(TURNS)} kills, {turns.wals} left a -wal")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
