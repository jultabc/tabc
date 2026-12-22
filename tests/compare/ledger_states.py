"""Ledgers as a writer that ended early, or a person who removed a file, leaves them."""

import contextlib
import os
import shutil
import sqlite3
import struct
import tempfile

import harness
from ledger_compare import copy_ledger


def with_waiting_rows(prepared, home, change):
    """The path of a ledger after `change`, which is only in its -wal; nobody has it open."""
    db = copy_ledger(prepared.db, home)
    left = {}
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as con:
        con.execute("PRAGMA journal_mode = WAL")
        con.execute(change)
        for ending in ("", "-wal", "-shm"):
            with open(db + ending, "rb") as fh:
                left[ending] = fh.read()
    if not left["-wal"]:
        raise harness.Unmeasured("no rows are waiting in the -wal")
    for ending, data in left.items():
        with open(db + ending, "wb") as fh:
            fh.write(data)
    return db


def without_its_ledger(prepared, home, kept):
    """The path of a ledger that was removed while its -wal, which holds rows, is still there.
    `kept`: endings of files that are there too: "-shm" as it was, "" empty."""
    db = with_waiting_rows(prepared, home, "UPDATE nodes SET kind = 'in the -wal'")
    os.remove(db)
    if "-shm" not in kept:
        os.remove(db + "-shm")
    if "" in kept:
        open(db, "wb").close()
    return db


def cut_short(prepared, home, blank):
    """The path of a ledger, or of a file without tables, that a writer changed and did not
    finish: beside it is the -journal with every page as it was before."""
    if blank:
        os.makedirs(home)
        db = os.path.join(home, "tabus.db")
    else:
        db = copy_ledger(prepared.db, home)

    def write(*statements):
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as con:
            for statement in ("PRAGMA journal_mode = DELETE", *statements):
                con.execute(statement)
        with open(db, "rb") as fh:
            return fh.read()

    before = write("PRAGMA user_version = 1")
    write("CREATE TABLE cut_short (a)" if blank else "UPDATE nodes SET kind = 'cut short'")
    with open(db + "-journal", "wb") as fh:
        fh.write(journal_of(before))
    return db


def journal_of(before):
    """The rollback journal that turns a database file back into these bytes. The format is at
    https://www.sqlite.org/fileformat2.html#the_rollback_journal"""
    page_size, sector = int.from_bytes(before[16:18], "big"), 512
    pages = [before[i : i + page_size] for i in range(0, len(before), page_size)]
    head = bytes.fromhex("d9d505f920a163d7") + struct.pack(">5I", len(pages), 0, len(pages), sector, page_size)
    records = (
        struct.pack(">I", number) + page + struct.pack(">I", sum(page[page_size - 200 : 0 : -200]))
        for number, page in enumerate(pages, 1)
    )
    return head.ljust(sector, b"\0") + b"".join(records)


def cut_short_problem(db):
    """Why a ledger still has the change cut_short() made, or ""."""
    try:
        with contextlib.closing(sqlite3.connect(db)) as con:
            rows_of_it = con.execute(
                "SELECT (SELECT count(*) FROM nodes WHERE kind = 'cut short')"
                " + (SELECT count(*) FROM sqlite_master WHERE name = 'cut_short')"
            ).fetchone()[0]
    except sqlite3.Error as e:
        return str(e)
    return f"{rows_of_it} rows of it" if rows_of_it else ""


def tables_in(db):
    """How many tables a file holds; 0 when it is missing or empty. A copy of it is opened, so
    what a killed server left stays as it is."""
    if not os.path.exists(db) or not os.path.getsize(db):
        return 0
    with tempfile.TemporaryDirectory() as directory:
        copy = os.path.join(directory, "copy.db")
        for ending in ("", "-wal"):
            if os.path.exists(db + ending):
                shutil.copyfile(db + ending, copy + ending)
        with contextlib.closing(sqlite3.connect(copy)) as con:
            return con.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
