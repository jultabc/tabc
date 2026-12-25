#!/usr/bin/env python3
"""What the Rust tabd does when it is started again on what is left of a ledger.

1. Each way the ledger, what SQLite keeps beside it and the lock file can be left comes to what
   STARTS says. What is refused is not changed.
2. Each way out that a refusal names is followed, and the letters are there.
3. What the mark in the lock file is, and that a mark that cannot be read is not the one of the
   ledger.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/restart_compare.py
"""

import contextlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys

import harness
from moved_compare import LOCK, MOVED, TRY_AGAIN, WRITES, compared, content, emptied, removed, replaced, whole
from server_harness import free_port
from serve_compare import started
from tac_write_compare import EXIT_UNMEASURED

REFUSED = 2
MIXED = "is not the file a tabd served before"
LEFT = "may be needed to recover the previous one"
GONE = "a tabd served a ledger at"
# What a start comes to, by what is at the path of the ledger. One letter for each of BESIDE: n makes
# a new ledger, s serves what is there, g, l and m refuse with GONE, LEFT and MIXED, - is not asked:
# it cannot be told from a first start that was cut short, or from a pair that was copied together.
BESIDE = ("nothing", "an empty -wal", "the -wal", "a -journal")
STARTS = {
    "no file": {"no mark": "nnln", "the mark": "ggll"},
    "an empty file": {"no mark": "nnln", "the mark": "ggll"},
    "a file without tables": {"no mark": "nn-n", "the mark": "ggmm"},
    "the ledger": {"no mark": "ssss", "the mark": "ssss"},
    "another ledger": {"no mark": "ss-s", "the mark": "ssmm"},
}
MARK = re.compile(r"served ([0-9]+) ([0-9]+|-)\n")


def start(server):
    """(exit code or None, log) of a server that is started and stopped."""
    with started(server.tabd, server.world.home, server.db, free_port()) as (code, log, _):
        return code, log


def written(server):
    """Stores a letter; returns the rows of the ledger, some of them only in its -wal."""
    if server.http(*WRITES["a letter"])[0] != 200 or not whole(server.db + "-wal"):
        raise harness.Unmeasured("no letter is in the -wal")
    return content(server.db)


def swap(server, put):
    os.rename(server.db, server.db + ".moved")
    os.rename(put, server.db)


def put_back(server):
    os.replace(server.db + ".moved", server.db)


def without_tables(path):
    """Puts a database with nothing in it in the place of a file. It is made elsewhere: SQLite would
    take what is beside the path for its own."""
    removed(path)
    with contextlib.closing(sqlite3.connect(path + ".blank")) as con:
        con.execute("PRAGMA user_version = 1")
    os.rename(path + ".blank", path)


class Starts:
    """The checks, with what each of them found."""

    def __init__(self, new, work):
        self.new, self.work, self.found = new, work, []

    def expect(self, name, good, seen):
        self.found.append((name, "" if good else f"{seen}"))

    def served(self):
        server = self.new()
        with server.serving():
            pass
        return server

    def cut_off(self):
        """A server that was killed with a letter in its -wal, its rows, and an older copy."""
        server = self.new()
        backup = server.db + ".backup"
        shutil.copy(server.db, backup)
        with server.serving():
            return server, written(server), backup

    def refused(self, name, server, *words):
        """Expects that it does not start, says these words and changes no file."""
        paths = [server.db + end for end in ("", "-wal", "-journal")]
        before = [whole(path) for path in paths]
        code, log = start(server)
        same = [whole(path) for path in paths] == before
        self.expect(name, code == REFUSED and all(word in log for word in words) and same, (code, log, same))

    def goes_on(self, name, server, rows):
        """Expects that it starts with a ledger of these rows."""
        code, log = start(server)
        self.expect(name, code is None and "new ledger" not in log and content(server.db) == rows and whole(server.lock), (code, log))

    def every(self):
        """Each row of STARTS with each of BESIDE, with the lock file of the server, an empty one and none."""
        for there, marks in STARTS.items():
            for mark, comes in marks.items():
                for beside, what in zip(BESIDE, comes):
                    for lock in ("as it was",) if mark == "the mark" else ("empty", "gone"):
                        if what != "-":
                            self.one(f"{there}, {beside}, the lock file {lock}", what, beside.split()[-1], *self.left_with(there, beside, lock))

    def left_with(self, there, beside, lock):
        """A server that is not running and what is left of its files, and the rows of the ledger there."""
        server, rows, backup = self.cut_off() if beside == "the -wal" else (self.served(), None, None)
        if there == "the ledger":
            rows = rows or content(server.db)
        elif there == "another ledger":
            replaced(server.db) if backup is None else swap(server, backup)
            rows = content(server.db + ".moved") if backup is None else None
        else:
            {"no file": removed, "an empty file": emptied, "a file without tables": without_tables}[there](server.db)
        if beside in ("an empty -wal", "a -journal"):
            with open(server.db + beside.split()[-1], "wb") as fh:
                fh.write(b"" if beside == "an empty -wal" else b"left")
        if lock == "gone":
            os.remove(server.lock)
        elif lock == "empty":
            os.truncate(server.lock, 0)
        return server, rows

    def one(self, name, what, end, server, rows):
        """Expects what a letter of STARTS says; end is that of the file beside the ledger."""
        if what == "s":
            self.goes_on(name, server, rows)
        elif what == "n":
            code, log = start(server)
            self.expect(name, code is None and "new ledger" in log and whole(server.lock), (code, log))
        else:
            named = () if what == "g" else (f"{server.db}{end} may", f"move {server.db}{end} ")
            self.refused(name, server, {"g": GONE, "l": LEFT, "m": MIXED}[what], f"remove {server.lock}", *named)

    def left(self):
        """No ledger, and the letters of the one that was there only in its -wal."""
        for how, move in {"removed": removed, "emptied": emptied}.items():
            server, rows, _ = self.cut_off()
            move(server.db)
            self.refused(f"a ledger that was {how}, its -wal left", server, LEFT, f"move {server.db}-wal to the old ledger", f"remove {server.lock}")
            put_back(server)
            self.goes_on(f"a ledger that was {how} and put back", server, rows)
            server, rows, _ = self.cut_off()
            move(server.db)
            os.rename(server.db + "-wal", server.db + ".moved-wal")
            os.remove(server.lock)
            code, log = start(server)
            self.expect(f"a ledger that was {how}, and all that was told is done", code is None and "new ledger" in log, (code, log))
            self.expect("then the old one has its letters", content(server.db + ".moved") == rows, "other rows")

    def the_same(self):
        server = self.served()
        before = whole(server.lock), os.stat(server.lock).st_ino
        start(server)
        self.expect("the lock file stays the same", before == (whole(server.lock), os.stat(server.lock).st_ino), before)

    def not_served(self):
        server = self.new()
        with contextlib.closing(sqlite3.connect(server.db)) as con:
            con.execute("CREATE TABLE extra (a TEXT)")
        code, log = start(server)
        self.expect("a refused ledger leaves no mark", code == REFUSED and whole(server.lock) == b"", (code, log))

    def another(self):
        server, rows, backup = self.cut_off()
        old = content(backup)
        swap(server, backup)
        self.refused("another ledger beside the -wal", server, MIXED, f"move {server.db}-wal away", f"remove {server.lock}")
        os.rename(server.db, backup)
        put_back(server)
        self.goes_on("the ledger that was put back", server, rows)
        swap(server, backup)
        self.goes_on("another ledger without a -wal", server, old)
        with server.serving():
            rows = written(server)
        self.goes_on("that ledger with a -wal of its own", server, rows)
        server, _, backup = self.cut_off()
        swap(server, backup)
        os.rename(server.db + "-wal", server.db + "-wal.away")
        self.goes_on("another ledger, the -wal moved away", server, old)

    def copied(self):
        server, rows, _ = self.cut_off()
        server.world.home = shutil.copytree(server.world.home, os.path.join(self.work, "copied"), ignore=shutil.ignore_patterns("*.sock"))
        server.db, server.lock = (os.path.join(server.world.home, name) for name in ("tabus.db", LOCK))
        self.refused("a ledger and its -wal copied together", server, f"remove {server.lock}")
        os.remove(server.lock)
        self.goes_on("that pair without the lock file", server, rows)

    def marks(self):
        server, _, _ = self.cut_off()
        mark, file = whole(server.lock).decode(), os.stat(server.db)
        known = MARK.fullmatch(mark)
        self.expect("the number in the mark", known and int(known[1]) == file.st_ino, mark)
        if hasattr(file, "st_birthtime"):
            self.expect("the time in the mark", known and known[2][:-9] == str(int(file.st_birthtime)), mark)
        for name, text in {"cannot be read": "served", "has another time": mark[:-1] + "1\n", "is longer": mark + "more"}.items():
            with open(server.lock, "w", encoding="ascii") as fh:
                fh.write(text)
            self.refused(f"a mark that {name}, beside a -wal", server, MIXED)
        os.rename(server.db + "-wal", server.db + "-wal.away")
        open(server.db + "-wal", "w", encoding="ascii").close()
        code, log = start(server)
        self.expect("another mark beside an empty -wal", code is None and whole(server.lock) == mark.encode(), (code, log, whole(server.lock)))

    def while_it_serves(self):
        server = self.new()
        backup = server.db + ".backup"
        shutil.copy(server.db, backup)
        with server.serving():
            rows = written(server)
            swap(server, backup)
            got = server.http(*WRITES["a beat"]), server.ended()
        self.expect("a swap while it serves", got == ((503, MOVED), TRY_AGAIN), got)
        self.refused("then started again", server, MIXED)
        put_back(server)
        self.goes_on("then put back", server, rows)


def cases(new, work):
    starts = Starts(new, work)
    for part in (starts.every, starts.left, starts.the_same, starts.not_served, starts.another, starts.copied, starts.marks, starts.while_it_serves):
        try:
            part()
        except harness.Unmeasured as e:
            if not any(problem for _, problem in starts.found):
                raise
            starts.expect(f"the rest of {part.__name__}", False, e)
    return starts.found


if __name__ == "__main__":
    try:
        sys.exit(compared(cases))
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
