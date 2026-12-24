#!/usr/bin/env python3
"""What the Rust tabd does when it is started again on what is left of a ledger.

1. It makes no new ledger where one was served, unless the lock file is gone too. One that was cut
   short before it served starts again.
2. It makes none beside a `-wal` that holds something, with or without the lock file.
3. It opens no other ledger beside a `-wal` or a `-journal` that may be of the one served before.
   Each way out that it names is followed, and the letters are there.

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
LEFT = "holds what was not yet written into the one that was there"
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
    removed(path)
    with contextlib.closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA user_version = 1")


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
        self.expect(name, code is None and "new ledger" not in log and content(server.db) == rows, (code, log))

    def gone(self):
        for how, move in {"removed": removed, "emptied": emptied, "one without tables": without_tables}.items():
            server = self.served()
            move(server.db)
            self.refused(f"a ledger that was {how}", server, "a tabd served a ledger at", f"or remove {server.lock} to start")
            os.remove(server.lock)
            code, log = start(server)
            self.expect(f"a ledger that was {how}, and its lock file is gone", code is None and "new ledger" in log, (code, log))

    def left(self):
        """No ledger, and the letters of the one that was there only in its -wal."""
        for how, move in {"removed": removed, "emptied": emptied}.items():
            server, rows, _ = self.cut_off()
            move(server.db)
            self.refused(f"a ledger that was {how}, its -wal left", server, LEFT, f"move {server.db}-wal to the old ledger", f"remove {server.lock}")
            mark = whole(server.lock)
            os.remove(server.lock)
            self.refused(f"a ledger that was {how}, its -wal left, and its lock file is gone", server, LEFT)
            with open(server.lock, "wb") as fh:
                fh.write(mark)
            put_back(server)
            self.goes_on(f"a ledger that was {how} and put back", server, rows)
            server, rows, _ = self.cut_off()
            move(server.db)
            os.rename(server.db + "-wal", server.db + ".moved-wal")
            os.remove(server.lock)
            code, log = start(server)
            self.expect(f"a ledger that was {how}, and all that was told is done", code is None and "new ledger" in log, (code, log))
            self.expect("then the old one has its letters", content(server.db + ".moved") == rows, "other rows")
        server = self.served()
        removed(server.db)
        with open(server.db + "-journal", "wb") as fh:
            fh.write(b"left")
        self.refused("a ledger that was removed, its -journal left", server, LEFT, "-journal to the old ledger")

    def the_same(self):
        server = self.served()
        self.goes_on("the same ledger again", server, content(server.db))
        server = self.served()
        os.remove(server.lock)
        self.goes_on("a lock file that is gone beside its ledger", server, content(server.db))
        self.expect("it is marked again", whole(server.lock), "no mark")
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
        server = self.new()
        os.remove(server.db)
        open(server.lock, "w", encoding="ascii").close()
        code, log = start(server)
        self.expect("one that was cut short before it served", code is None and "new ledger" in log, (code, log))
        server = self.new()
        emptied(server.db)
        open(server.lock, "w", encoding="ascii").close()
        with open(server.db + "-journal", "wb") as fh:
            fh.write(b"left")
        code, log = start(server)
        self.expect("one that was cut short at the start of its file", code is None and "new ledger" in log, (code, log))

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
        server = self.served()
        replaced(server.db)
        with open(server.db + "-journal", "wb") as fh:
            fh.write(b"left")
        self.refused("another ledger beside a -journal", server, "-journal may belong to that one")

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
    for part in (starts.gone, starts.left, starts.the_same, starts.not_served, starts.another, starts.copied, starts.marks, starts.while_it_serves):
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
