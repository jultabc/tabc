#!/usr/bin/env python3
"""Compare what Python's sqlite3 and the tabc-probe binary (Rust) read from a ledger (G2, G6).

1. Every sending case leaves a ledger; both must read the same content from it, and the
   ledger file and its -wal must hold the same bytes afterwards. The one exception: a -wal that
   was not there may be there empty, as SQLite makes it when it opens a ledger read-only.
2. A ledger whose server is running, with rows that are only in the -wal.
3. Copies with other values, column order or shape: read the same, or refused by name.
4. Ledgers that cannot be read: each must give its own exit code.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/ledger_compare.py
"""

import concurrent.futures
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile

import harness
from cases_send import CASES, PREPARATION, TO_B, send
from rust_probe import PROBE, PROBE_REFUSED, PROBE_TRY_AGAIN, ROOT, run_probe

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
HIDDEN = 1  # in PRAGMA table_xinfo, a hidden column of a virtual table
SERVERS_AT_ONCE = 4
FIRST_BODY = "UPDATE messages SET body = ? WHERE rowid = (SELECT min(rowid) FROM messages)"

LINKS = (
    "DROP TABLE tac_links; CREATE TABLE tac_links (child_tac TEXT NOT NULL, parent_tac TEXT NOT NULL,"
    " linked_at TEXT NOT NULL, linked_by TEXT, PRIMARY KEY (child_tac, parent_tac), {});"
    "CREATE INDEX idx_tac_links_parent ON tac_links(parent_tac)"
)
TWO_KEYS = "FOREIGN KEY ({}) REFERENCES tacs(tac_id), FOREIGN KEY (child_tac) REFERENCES {}"
SAME_KEYS = LINKS.format(TWO_KEYS.format("parent_tac", "tacs(tac_id)"))
TAC_INDEX = "DROP INDEX idx_messages_tac; CREATE INDEX idx_messages_tac ON messages({})"

# (what is changed, SQL, words the refusal must hold)
OTHER_SHAPES = (
    ("a table more", "CREATE TABLE extra (a TEXT)", "table extra: not known"),
    ("a table less", "DROP TABLE key_rotations", "table key_rotations: missing"),
    (
        "a column more",
        "ALTER TABLE tacs ADD COLUMN prev_tac_id TEXT",
        "column tacs prev_tac_id: not known",
    ),
    ("a column less", "ALTER TABLE nodes DROP COLUMN dnd", "column nodes dnd: missing"),
    (
        "a column of another type",
        "ALTER TABLE nodes DROP COLUMN dnd; ALTER TABLE nodes ADD COLUMN dnd TEXT NOT NULL DEFAULT 0",
        "column nodes.dnd",
    ),
    (
        "a column with another default",
        "ALTER TABLE nodes DROP COLUMN dnd;"
        "ALTER TABLE nodes ADD COLUMN dnd INTEGER NOT NULL DEFAULT 1",
        "column nodes.dnd",
    ),
    (
        "a column that may be NULL",
        "ALTER TABLE nodes DROP COLUMN dnd; ALTER TABLE nodes ADD COLUMN dnd INTEGER DEFAULT 0",
        "column nodes.dnd",
    ),
    (
        "a column that is computed",
        "ALTER TABLE tacs DROP COLUMN closed_by;"
        "ALTER TABLE tacs ADD COLUMN closed_by TEXT GENERATED ALWAYS AS (label) VIRTUAL",
        "column tacs.closed_by",
    ),
    (
        "a column that is not the primary key",
        "DROP TABLE removals; CREATE TABLE removals (id INTEGER, node_id TEXT NOT NULL,"
        " removed_by TEXT, at TEXT NOT NULL, mode TEXT NOT NULL)",
        "column removals.id",
    ),
    ("an index less", "DROP INDEX idx_messages_tac", "index messages idx_messages_tac: missing"),
    (
        "an index over other columns",
        TAC_INDEX.format("tac_id"),
        "index messages.idx_messages_tac",
    ),
    (
        "an index in another column order",
        TAC_INDEX.format("accepted_at, tac_id"),
        "index messages.idx_messages_tac",
    ),
    (
        "an index in the other direction",
        TAC_INDEX.format("tac_id, accepted_at DESC"),
        "index messages.idx_messages_tac",
    ),
    (
        "an index with another collation",
        TAC_INDEX.format("tac_id COLLATE NOCASE, accepted_at"),
        "index messages.idx_messages_tac",
    ),
    (
        "an index over some rows",
        TAC_INDEX.format("tac_id, accepted_at") + " WHERE tac_id IS NOT NULL",
        "index messages.idx_messages_tac",
    ),
    (
        "an index that is not unique",
        "DROP INDEX ux_tacs_name_key; CREATE INDEX ux_tacs_name_key ON tacs(name_key)",
        "index tacs.ux_tacs_name_key",
    ),
    (
        "no foreign key",
        "DROP TABLE tac_legacy_ids; CREATE TABLE tac_legacy_ids ("
        "old_id TEXT PRIMARY KEY, tac_id TEXT NOT NULL UNIQUE, migrated_at TEXT NOT NULL)",
        "foreign keys of tac_legacy_ids",
    ),
    (
        "one foreign key over two columns",
        LINKS.format("FOREIGN KEY (child_tac, parent_tac) REFERENCES tacs(tac_id, tac_id)"),
        "foreign keys of tac_links",
    ),
    *(
        (f"a foreign key {what}", LINKS.format(TWO_KEYS.format(own, its)), "foreign keys of tac_links")
        for what, own, its in (
            ("of another column", "linked_by", "tacs(tac_id)"),
            ("to another table", "parent_tac", "tac_members(tac_id)"),
            ("to another column", "parent_tac", "tacs(name_key)"),
            ("that acts on update", "parent_tac", "tacs(tac_id) ON UPDATE CASCADE"),
            ("that acts on delete", "parent_tac", "tacs(tac_id) ON DELETE CASCADE"),
        )
    ),
    (
        "a table of another kind",
        "DROP TABLE messages_fts; CREATE TABLE messages_fts (subject, body)",
        "table messages_fts: Ordinary, known as Virtual",
    ),
    ("a view", "CREATE VIEW seen AS SELECT 1", "trigger or view seen: not known"),
    (
        "a trigger",
        "CREATE TRIGGER hears AFTER INSERT ON tacs BEGIN SELECT 1; END",
        "trigger or view hears: not known",
    ),
)


def probe(db):
    """(exit code, stdout, stderr) of a ledger-dump."""
    return run_probe(["ledger-dump", "--db", db])


def read_only(db):
    """A connection that cannot write the ledger; closed at the end of its `with` block."""
    return contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True))


def rust_dump(out):
    """The probe's JSON in the form of python_dump()."""
    dump = json.loads(out)
    del dump["sqlite"]
    for table in dump["tables"].values():
        if table["kind"] == "virtual":
            table["columns"] = own_columns(table["columns"])
        if "rows" in table:
            table["rows"] = in_order(table["rows"])
        table["foreign_keys"].sort(key=json.dumps)
    return dump


def same(one, two):
    """Equal as JSON text, where 1, 1.0 and true are three different values."""
    return json.dumps(one, sort_keys=True) == json.dumps(two, sort_keys=True)


def own_columns(columns):
    """Without the hidden columns SQLite gives a virtual table; they follow its version."""
    return {name: c for name, c in columns.items() if c[4] != HIDDEN}


def foreign_keys(con, table):
    """Each declared key as [table, [[own column, its column], ...], on update, on delete]."""
    keys = {}
    for number, _, other, own, its, update, delete, _ in sorted(
        con.execute(f'PRAGMA foreign_key_list("{table}")'), key=lambda r: r[:2]
    ):
        keys.setdefault(number, [other, [], update, delete])[1].append([own, its])
    return sorted(keys.values(), key=json.dumps)


def in_order(rows):
    """The rows sorted by their JSON text; a row that is there twice stays there twice."""
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))


def python_dump(db):
    """The ledger as sqlite3 reads it, in the form of the probe's JSON."""
    tables = {}
    with read_only(db) as con:
        for schema, name, kind, *_ in con.execute("PRAGMA table_list").fetchall():
            if schema != "main" or name == "sqlite_schema":
                continue
            indexes = {}
            for _, index, unique, origin, partial in con.execute(f'PRAGMA index_list("{name}")'):
                over = [
                    [column, bool(descending), collation]
                    for _, _, column, descending, collation, key in con.execute(
                        f'PRAGMA index_xinfo("{index}")'
                    )
                    if key
                ]
                indexes[index] = [bool(unique), origin, bool(partial), over]
            tables[name] = {
                "kind": kind,
                "columns": {
                    column: [declared, bool(required), default, pk, hidden]
                    for _, column, declared, required, default, pk, hidden in con.execute(
                        f'PRAGMA table_xinfo("{name}")'
                    )
                },
                "indexes": indexes,
                "foreign_keys": foreign_keys(con, name),
            }
            if kind == "virtual":
                tables[name]["columns"] = own_columns(tables[name]["columns"])
            if kind != "shadow":
                cursor = con.execute(f'SELECT * FROM "{name}"')
                heads = [d[0] for d in cursor.description]
                tables[name]["rows"] = in_order(
                    {h: {"blob": list(v)} if isinstance(v, bytes) else v for h, v in zip(heads, r)}
                    for r in cursor
                )
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    return {"journal_mode": mode, "tables": tables}


def file_hashes(db):
    """sha256 of the ledger and its -wal; None for a file that does not exist."""
    found = []
    for path in (db, db + "-wal"):
        if os.path.exists(path):
            with open(path, "rb") as fh:
                found.append(hashlib.sha256(fh.read()).hexdigest())
        else:
            found.append(None)
    return found


EMPTY = hashlib.sha256(b"").hexdigest()


def unchanged(before, after):
    """True when the ledger and its -wal hold the same bytes, or a -wal that was not there is empty."""
    (db_before, wal_before), (db_after, wal_after) = before, after
    return db_before == db_after and (wal_before == wal_after or (wal_before is None and wal_after == EMPTY))


def reading_problem(db):
    """Why the two readings of a ledger that nobody writes differ, or "" when they agree."""
    before = file_hashes(db)
    code, out, err = probe(db)
    if not unchanged(before, file_hashes(db)):
        return "the probe changed the ledger or its -wal"
    if code != 0:
        return f"probe exit {code}: {err.strip()}"
    rust, python = rust_dump(out), python_dump(db)
    if rust["journal_mode"] != python["journal_mode"]:
        return f"journal mode: python {python['journal_mode']}, rust {rust['journal_mode']}"
    names = sorted(set(rust["tables"]) | set(python["tables"]))
    other = [n for n in names if not same(rust["tables"].get(n), python["tables"].get(n))]
    return f"tables read differently: {other}" if other else ""


def case_ledgers(work, build):
    """(prepared world, [(case name, ledger file)]) after running every sending case on a server."""
    prepared = harness.prepare(os.path.join(work, "prepared"), build, PREPARATION)

    def run(numbered):
        number, case = numbered
        directory = os.path.join(work, f"case{number}")
        harness.observe(case, prepared, directory, build, build)
        return case.name, os.path.join(directory, "home", "tabus.db")

    with concurrent.futures.ThreadPoolExecutor(SERVERS_AT_ONCE) as pool:
        return prepared, list(pool.map(run, enumerate(CASES)))


def copy_ledger(db, directory, change=None):
    """A copy of a ledger nobody has open, changed by `change(connection)`."""
    os.makedirs(directory)
    target = os.path.join(directory, "tabus.db")
    with read_only(db) as source:
        with contextlib.closing(sqlite3.connect(target)) as con:
            source.backup(con)
            if change:
                change(con)
                con.commit()
    return target


def side_files(db, kept):
    """`db` with an empty -wal and -shm, as macOS leaves them when the last connection closes, or
    with none, as Linux leaves it."""
    wal = db + "-wal"
    if os.path.exists(wal) and os.path.getsize(wal):
        raise harness.Unmeasured(f"rows are waiting in {wal}")
    for side in (wal, db + "-shm"):
        if kept:
            open(side, "ab").close()
        elif os.path.exists(side):
            os.remove(side)
    return db


def running_server(prepared, work, build):
    """[(name, problem)]: both read a ledger while its server runs and rows are in the -wal."""
    directory = os.path.join(work, "running")
    shutil.copytree(prepared.dir, directory, symlinks=True)
    world = harness.World(directory, build, build)
    world.epoch = prepared.epoch
    reader = read_only(world.db)
    with world.serving(), reader as con:
        con.execute("SELECT count(*) FROM messages").fetchone()  # keeps the -wal from being emptied
        result = world.run(send("a", TO_B, "written while running"))
        if result["exit"] != 0:
            raise harness.Unmeasured(f"send failed: {result}")
        if not os.path.getsize(world.db + "-wal"):
            raise harness.Unmeasured("no rows are waiting in the -wal")
        code, out, err = probe(world.db)
        agree = code == 0 and same(rust_dump(out), python_dump(world.db))
        again = world.run(send("a", TO_B, "after the reading", "44444444-4444-4444-8444-444444444444"))
    return [
        ("read while the server runs", "" if agree else f"exit {code} {err.strip()} or other content"),
        ("the server writes after the reading", "" if again["exit"] == 0 else str(again)),
    ]


def copies(db, work):
    """[(name, problem)] for changed copies of one ledger."""
    found = []

    def changed(name, change):
        return copy_ledger(db, os.path.join(work, "copy " + name), change)

    def values(con):
        for body in ("a\0b", "🐳\r\n\t\"\\", b"\x00\xff", 1.5, -(2**63), 2**63 - 1):
            con.execute(
                "INSERT INTO messages (id, sender_id, accepted_at, subject, body, body_hash, thread_id)"
                " VALUES (?, 'a', '', '', ?, '', '')",
                (repr(body), body),
            )

    def order(con):
        con.executescript("ALTER TABLE nodes DROP COLUMN dnd;"
                          "ALTER TABLE nodes ADD COLUMN dnd INTEGER NOT NULL DEFAULT 0")

    def keys(con):
        con.executescript(SAME_KEYS)

    for name, change in (
        ("values of every kind", values),
        ("columns in another order", order),
        ("foreign keys in another order", keys),
    ):
        for shape, kept in (("empty side files", True), ("no side files", False)):
            copy = side_files(changed(f"{name}, {shape}", change), kept)
            found.append((f"{name}, {shape}", reading_problem(copy)))
    for name, sql, words in OTHER_SHAPES:
        code, _, err = probe(changed(name, lambda con, sql=sql: con.executescript(sql)))
        ok = code == PROBE_REFUSED and words in err
        found.append((f"refused: {name}", "" if ok else f"exit {code}: {err.strip()}"))
    bad = changed("text", lambda con: con.execute(FIRST_BODY.replace("?", "CAST(x'ff' AS TEXT)")))
    code, _, err = probe(bad)
    found.append(("refused: text that is not UTF-8", "" if code == PROBE_REFUSED else f"exit {code}"))
    other = changed("one letter", lambda con: con.execute(FIRST_BODY, ("another body",)))
    found.append(("the ledger the copies are made from", reading_problem(db)))
    twice = [{"a": 1}, {"a": 1}]
    found.append(("a row that is there twice stays twice", "" if in_order(twice) == twice else "lost"))
    found.append(("one other value is noticed where it is", unnoticed_change(other, db)))
    return found


def unnoticed_change(other, db):
    """"" when the probe's reading of `other` differs from Python's of `db` only in the messages."""
    code, out, err = probe(other)
    if code != 0:
        return f"probe exit {code}: {err.strip()}"
    seen, base = rust_dump(out)["tables"], python_dump(db)["tables"]
    differ = sorted(n for n in base if not same(seen[n], base[n]))
    # the search table shows the messages' text
    return "" if differ == ["messages", "messages_fts"] else f"seen in {differ}"


def unreadable(db, work):
    """[(name, problem)] for ledgers that cannot be read, by exit code."""
    found = []

    def expect(name, path, code):
        got, _, err = probe(path)
        found.append((name, "" if got == code else f"exit {got}: {err.strip()}"))

    missing = os.path.join(work, "no such ledger")
    expect("missing file", missing, PROBE_REFUSED)
    expect("missing file, name not UTF-8", missing.encode() + b"\xff", PROBE_REFUSED)
    if os.path.exists(missing):
        found.append(("missing file is not created", "it was created"))
    text = os.path.join(work, "text.db")
    with open(text, "w", encoding="ascii") as fh:
        fh.write("not a ledger")
    expect("not a database", text, PROBE_REFUSED)

    closed = copy_ledger(db, os.path.join(work, "closed"))
    left = [n for n in (closed + "-wal", closed + "-shm") if os.path.exists(n)]
    if left:
        raise harness.Unmeasured(f"side files are still there: {left}")
    os.chmod(os.path.dirname(closed), 0o500)
    try:
        if os.access(os.path.dirname(closed), os.W_OK):
            raise harness.Unmeasured("the directory stays writable (run by the superuser?)")
        expect("no side files in a directory without write permission", closed, PROBE_REFUSED)
    finally:
        os.chmod(os.path.dirname(closed), 0o700)

    held = copy_ledger(db, os.path.join(work, "held"))
    with contextlib.closing(sqlite3.connect(held, isolation_level=None)) as con:
        con.execute("PRAGMA locking_mode=EXCLUSIVE")
        con.execute("BEGIN EXCLUSIVE")
        expect("held by another process", held, PROBE_TRY_AGAIN)
    return found


def main():
    if not os.path.exists(PROBE):
        raise harness.Unmeasured("probe binary missing: " + PROBE)
    with tempfile.TemporaryDirectory(prefix="tabc-ledger-compare-") as work:
        build = harness.python_build("python", ROOT)
        prepared, ledgers = case_ledgers(work, build)
        results = [(name, reading_problem(db)) for name, db in ledgers]
        base = os.path.join(prepared.dir, "home", "tabus.db")
        results += running_server(prepared, work, build)
        results += copies(base, work)
        results += unreadable(base, work)
        code, out, _ = probe(base)
        rust_version = json.loads(out)["sqlite"] if code == 0 else "unknown"
    print(f"SQLite: python {sqlite3.sqlite_version}, rust {rust_version}")
    for name, problem in results:
        print(f"[{'FAIL' if problem else 'ok'}] {name}{': ' + problem if problem else ''}")
    wrong = sum(1 for _, problem in results if problem)
    print(f"RESULT: {len(ledgers)} case ledgers, {len(results)} checks, {wrong} wrong")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        code = main()
    except (harness.Unmeasured, sqlite3.Error) as e:
        print(f"NOT MEASURED: {e}")
        code = EXIT_UNMEASURED
    sys.exit(code)
