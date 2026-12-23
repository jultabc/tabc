#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd start, hold a ledger, and treat a request before its
path is looked at: its length, its slowness, its signature.

1. The same bytes are sent to both servers, each with its own copy of one prepared ledger. The
   status and the JSON of the answers must be the same, but for the places named in INTENDED.
   No refused request may change a row.
2. Starting: a second server on the same ledger by every path to it, a ledger that is missing,
   of another shape, with the parts of older versions, or a wrong setting.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/serve_compare.py
"""

import contextlib
import json
import os
import re
import resource
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import harness
import server_harness
from cases_send import PREPARATION
from ledger_compare import OTHER_SHAPES, copy_ledger, file_hashes, in_order, python_dump, read_only
from ledger_states import (
    cut_short,
    cut_short_problem,
    tables_in,
    with_waiting_rows,
    without_its_ledger,
)
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
FAILED, REFUSED, TRY_AGAIN = 1, 2, 75
ANSWER_LIMIT_SEC = 45
KILLS, KILL_STEP_SEC = 60, 0.0002
SINGLE_BYTES, PROCESSOR_SEC = 2000, 2
END_LIMIT_SEC = 15
MOST_BODY, MOST_LINE, MOST_HEADERS = 524_288, 65_536, 99
WINDOW_SEC, BODY_READ_SEC = 300, 30
DROPPED = "a body the server reads and drops"
DROPPED_BODY = 8 * 1024 * 1024  # too large, and more than the connection holds unread
NO_ANSWER = (None, None)

# Python answers these with a page of HTML; only the status is compared.
STATUS_ONLY = {"HEAD", "PUT", "a long request line", "a long header", "too many headers"}
# Where the Rust server differs on purpose: (what Python gives, the status Rust gives).
INTENDED = {
    "a line that is not HTTP": (NO_ANSWER, 400),  # Python: HTML without a status line
    "HTTP/3.0": (NO_ANSWER, 400),
    "HTTP/0.9": (NO_ANSWER, 400),  # Python: an answer without a status line
    "a header that is not one": ((404, None), 400),
    "a header over two lines": ((404, None), 400),
    "a time written with _": ((404, None), 401),
    "a target that is not ASCII": ((404, None), 400),
    "a target in UTF-8": ((404, None), 400),
}

# (what is changed, table, its text, the text in its place, words the refusal must hold)
OTHER_CLAUSES = (
    ("no AUTOINCREMENT", "deliveries", "AUTOINCREMENT", "", "AUTOINCREMENT 0 times"),
    ("an ON CONFLICT", "mailbox_opens", "NOT NULL", "NOT NULL ON CONFLICT REPLACE", "ON CONFLICT 1 times"),
    ("a state less", "deliveries", "'QUARANTINED',", "", "its CHECK has no 'QUARANTINED'"),
    ("other search options", "messages_fts", "subject, body,", "subject, body, tokenize='ascii',", "made with other options"),
)

OLD_CLAUSES = (
    ("AUTOINCREMENT", "PRIMARY KEY", "PRIMARY KEY AUTOINCREMENT"),
    ("STRICT", "subject TEXT)", "subject TEXT) STRICT"),
    ("CHECK", "DEFAULT 0;", "DEFAULT 0 CHECK (sender_verified < 1);"),
)

OLD_TRACES = """
ALTER TABLE messages DROP COLUMN schema_version;
ALTER TABLE messages ADD COLUMN schema_version TEXT NOT NULL DEFAULT 'other';
ALTER TABLE nodes DROP COLUMN protocol_version;
ALTER TABLE nodes ADD COLUMN protocol_version TEXT NOT NULL DEFAULT 'other';
ALTER TABLE messages ADD COLUMN sender_verified INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN verify_reason TEXT NOT NULL DEFAULT 'legacy';
CREATE TABLE sig_rejects (id INTEGER PRIMARY KEY, at TEXT NOT NULL, mid TEXT,
    sender_id TEXT NOT NULL, recipients TEXT, verify_reason TEXT NOT NULL, subject TEXT);
DROP INDEX ux_tab_routes_target_active;
CREATE UNIQUE INDEX ux_tab_routes_target_active ON tab_routes(target) WHERE revoked_at IS NULL;
"""


def exchange(port, chunks, end=False, all_sent=False):
    """Sends the chunks (bytes, or seconds to wait); returns (status, JSON or None) of the
    answer, or NO_ANSWER when none came or its status has no words after it. `end`: nothing more
    will be sent after them. `all_sent`: an answer counts only when every chunk could be sent, as
    for a client that sends first."""
    got = b""
    with contextlib.suppress(OSError):
        with socket.create_connection(("127.0.0.1", port), ANSWER_LIMIT_SEC) as s:
            with contextlib.suppress(*(() if all_sent else (BrokenPipeError, ConnectionResetError))):
                for chunk in chunks:
                    if isinstance(chunk, bytes):
                        s.sendall(chunk)
                    elif select.select([s], [], [], chunk)[0]:
                        break  # an answer, or the end of the connection
                if end:
                    s.shutdown(socket.SHUT_WR)
            while more := s.recv(65536):
                got += more
    head, _, body = got.partition(b"\r\n\r\n")
    status = re.match(rb"HTTP/1\.0 (\d{3}) [A-Z]", head)
    if not status:
        return NO_ANSWER
    try:
        return int(status[1]), json.loads(body)
    except ValueError:
        return int(status[1]), None


def request(method, target, headers=(), body=b""):
    lines = [f"{method} {target} HTTP/1.1", *(f"{k}: {v}" for k, v in headers)]
    return "\r\n".join([*lines, "", ""]).encode("latin-1") + body


def signed(world, node, method, target, body="", skew=0, written=None, by=None):
    """A request signed with the key of `by` (default: the node itself)."""
    stamp = written or str(world.epoch + skew)
    sig = harness.sign(world.home, by or node, method, target, body, stamp)
    raw = body.encode("utf-8")
    headers = [("X-Node", node), ("X-Node-Ts", stamp), ("X-Node-Sig", sig)]
    return request(method, target, [*headers, ("Content-Length", len(raw))], raw)


def cases(world):
    """[(name, chunks, whether sending ends after them)]. POST /nowhere is 404 behind the
    signature and 401 before it, so it shows what the signature check decided."""
    long = "a" * MOST_LINE
    many = [(f"X-{i}", i) for i in range(MOST_HEADERS)]
    chunked = [("Transfer-Encoding", "chunked")]

    def sized(*values, body=b""):
        return request("POST", "/nowhere", [("Content-Length", v) for v in values], body)

    good = signed(world, "a", "POST", "/nowhere", "{}")
    late = BODY_READ_SEC // 2 + 2  # one byte every 2 s: whole only after the time for it
    slow = signed(world, "a", "POST", "/nowhere", "x" * late)
    whole = signed(world, "a", "POST", "/nowhere", "x" * MOST_BODY)
    other = signed(world, "a", "POST", "/nowhere", "{}")[:-2] + b"[]"
    # Signed over the text a server reads from the two bytes that are sent.
    not_utf8 = signed(world, "a", "POST", "/nowhere", "\ufffd\ufffd")
    not_utf8 = not_utf8.replace(b"Content-Length: 6", b"Content-Length: 2").replace("\ufffd\ufffd".encode(), b"\xff\xfe")
    key = harness.sign(world.home, "a", "POST", "/nowhere", "", str(world.epoch))
    found = {
        "HEAD": [b"HEAD /who HTTP/1.1\r\n\r\n"],
        "PUT": [b"PUT /who HTTP/1.1\r\n\r\n"],
        "a long request line": [f"GET /{long} HTTP/1.1\r\n\r\n".encode()],
        "a long header": [request("GET", "/nowhere", [("X-Long", long)])],
        "too many headers": [request("GET", "/nowhere", many + [("X-More", 1)])],
        "most headers": [request("GET", "/nowhere", many)],
        "a line that is not HTTP": [b"nonsense\r\n\r\n"],
        "HTTP/3.0": [b"GET /who HTTP/3.0\r\n\r\n"],
        "a blank line first": [b"\r\n" + request("GET", "/nowhere")],
        "a header over two lines": [b"GET /nowhere HTTP/1.1\r\nA: b\r\n c\r\n\r\n"],
        "HTTP/0.9": [b"GET /nowhere\r\n\r\n"],
        "a header that is not one": [b"GET /nowhere HTTP/1.1\r\nnot a header\r\n\r\n"],
        "a body that trickles past the time for it": [slow[:-late], *([2, b"x"] * late)],
        "health": [request("GET", "/health")],
        "health with a query": [request("GET", "/health?a=b")],
        "health with two slashes": [request("GET", "//health")],
        "an unknown GET": [request("GET", "/nowhere")],
        "an unknown POST, not signed": [request("POST", "/nowhere")],
        "an unknown POST, signed": [good],
        "in single bytes": [bytes([b]) for b in good],
        "a pause in the head": [good[:20], 1, good[20:]],
        "silence in the head": [good[:20], 4, good[20:]],
        "a pause in the body": [good[:-1], 1, good[-1:]],
        "silence in the body": [good[:-1], 4, good[-1:]],
        "chunked, no length": [request("POST", "/nowhere", chunked, b"2\r\n{}\r\n0\r\n\r\n")],
        "the largest body": [whole],
        "a body past the limit": [sized(MOST_BODY + 1, body=b"x" * (MOST_BODY + 1))],
        DROPPED: [sized(DROPPED_BODY, body=b"x" * DROPPED_BODY)],
        "a body far past the limit": [sized(2**40)],
        "a length past any number": [sized("9" * 30)],
        "a length of zeros": [sized("0" * 5000)],
        "a negative length": [sized("-1")],
        "a length with a sign": [sized("+2", body=b"{}")],
        "a length that is no number": [sized("two")],
        "two equal lengths": [sized("2", "02", body=b"{}")],
        "two lengths": [sized("2", "3", body=b"{}")],
        "a target with a letter past ASCII": [signed(world, "a", "POST", "/nowhere?a=%C3%A9")],
        "a target that is not ASCII": [signed(world, "a", "POST", "/nowhere?a=\u00e9")],
        "a target in UTF-8": [signed(world, "a", "POST", "/nowhere?a=" + "\u00e9".encode().decode("latin-1"))],
        "signed for another body": [other],
        "signed for another path": [good.replace(b"/nowhere", b"/elsewhere")],
        "signed with another key": [signed(world, "a", "POST", "/nowhere", by="b")],
        "an unknown node": [signed(world, "nobody", "POST", "/nowhere", by="a")],
        "a removed node": [signed(world, "x", "POST", "/nowhere")],
        "a time that is no number": [signed(world, "a", "POST", "/nowhere", written="now")],
        "a time with a sign": [signed(world, "a", "POST", "/nowhere", written=f"+{world.epoch}")],
        "a time with a zero before it": [signed(world, "a", "POST", "/nowhere", written=f"0{world.epoch}")],
        "a time past any number": [signed(world, "a", "POST", "/nowhere", written="9" * 30)],
        "a time written with _": [signed(world, "a", "POST", "/nowhere", written=f"{world.epoch:_}")],
        "a body that is not UTF-8": [not_utf8],
        "a signature outside base58": [good.replace(key.encode(), b"0OIl")],
        **{
            f"signed {skew:+d} s from now": [signed(world, "a", "POST", "/nowhere", skew=skew)]
            for skew in (-WINDOW_SEC - 1, -WINDOW_SEC, WINDOW_SEC, WINDOW_SEC + 1)
        },
        **{
            f"without {missing}": [re.sub(rb"%s: [^\r]*\r\n" % missing.encode(), b"", good)]
            for missing in ("X-Node", "X-Node-Ts", "X-Node-Sig")
        },
    }
    ended = {"an empty connection": [b""], "a body that ends early": [good[:-1]], "a head that ends early": [good[:20]]}
    return [(n, c, False) for n, c in found.items()] + [(n, c, True) for n, c in ended.items()]


def rows(db):
    return {name: t.get("rows") for name, t in python_dump(db)["tables"].items()}


@contextlib.contextmanager
def served(prepared, directory, build, client):
    """A running server of `build` over its own copy of the prepared state, with a still clock:
    the servers' clocks are the machine's, so requests are signed for the present."""
    shutil.copytree(prepared.dir, directory, symlinks=True)
    world = harness.World(directory, build, client)
    world.epoch = prepared.epoch
    with world.serving():
        yield world


def answers(prepared, work, python, rust):
    """[(name, problem or "")] of part 1."""
    seen = {}
    for build in (python, rust):
        with served(prepared, os.path.join(work, build.name), build, python) as world:
            if build is rust:
                world.epoch = int(time.time())  # this server reads the machine's clock
            before = rows(world.db)
            for name, chunks, end in cases(world):
                if build is rust and name.startswith("signed ") and name.endswith("from now"):
                    chunks = fresh(world, name)
                seen.setdefault(name, []).append(exchange(world.port, chunks, end, name == DROPPED))
            seen.setdefault("no row changed", []).append((rows(world.db) == before, None))
    return [(name, answer_problem(name, *pair)) for name, pair in seen.items()]


def fresh(world, name):
    """The case of a signing time near the edge of the window, made just before it is sent."""
    skew = int(name.split()[1])
    time.sleep(1 - time.time() % 1)  # the start of a second, so that the server reads the same one
    world.epoch = int(time.time())
    return [signed(world, "a", "POST", "/nowhere", skew=skew)]


def answer_problem(name, python, rust):
    if name in INTENDED:
        given, status = INTENDED[name]
        python = (python[0], None) if given[1] is None else python
        return "" if (python, rust[0]) == (given, status) else f"python {python}, rust {rust}"
    if name in STATUS_ONLY:
        python, rust = python[:1], rust[:1]
    if name.startswith("health") and rust[1] and python[1]:
        for answer in (python[1], rust[1]):
            answer["version"] = bool(answer.get("version"))
    return "" if python == rust else f"python {python}, rust {rust}"


def environment(home, db):
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("TABC_", "TABUS_", "DOORBELL_"))}
    return {**kept, "TABC_HOME": home, "TABC_DB": db}


@contextlib.contextmanager
def started(tabd, home, db, port, *more, cwd=None):
    """(exit code or None when it serves, its log, the process) of one Rust tabd."""
    log = tempfile.NamedTemporaryFile("w+", suffix=".log", delete=False)
    process = subprocess.Popen(
        [tabd, "--port", str(port), *more], env=environment(home, db), stdout=log, stderr=log, cwd=cwd
    )
    try:
        until = time.monotonic() + END_LIMIT_SEC
        while process.poll() is None and time.monotonic() < until:
            with open(log.name, encoding="utf-8") as fh:
                if server_harness.READY.search(fh.read()):
                    break
            time.sleep(0.02)
        with open(log.name, encoding="utf-8") as fh:
            yield process.poll(), fh.read(), process
    finally:
        server_harness.stop(process)
        log.close()
        os.remove(log.name)


def starts(prepared, work, python, tabd):
    """[(name, problem or "")] of part 2."""
    found = []

    def expect(name, want, words, home, db, port=None, **how):
        with started(tabd, home, db, port or server_harness.free_port(), **how) as (code, log, _):
            good = code == want and words in log
            found.append((name, "" if good else f"exit {code}, wanted {want} with {words!r}: {log.strip()[-300:]}"))

    base = os.path.join(work, "start")
    home = os.path.join(base, "home")
    db = copy_ledger(prepared.db, home)
    link, folder = os.path.join(base, "link.db"), os.path.join(base, "folder")
    os.symlink(db, link)
    os.symlink(home, folder)
    paths = {
        "the same path": db,
        "a link to the file": link,
        "a link to its directory": os.path.join(folder, "tabus.db"),
        "a path with dots": os.path.join(home, "..", "home", "tabus.db"),
        "a relative path": "home/tabus.db",
    }
    first = server_harness.free_port()
    with started(tabd, home, db, first) as (code, log, process):
        found.append(("a server starts", "" if code is None else f"exit {code}: {log}"))
        for name, path in paths.items():
            expect(f"a second one by {name}", TRY_AGAIN, "another tabd serves", home, path, cwd=base)
        expect("a second one on the same port", REFUSED, "already in use", home, db, first)
        with socket.create_connection(("127.0.0.1", first)) as slow:
            slow.sendall(b"GET /who")
            began = time.monotonic()
            status, _ = exchange(first, [request("GET", "/health")])
            quick = status == 200 and time.monotonic() - began < 1
        found.append(("a slow request holds up no other", "" if quick else f"status {status}"))
        process.kill()
        process.wait()
    expect("one after the first was killed", None, "listening", home, db)
    # The Python server takes no lock: neither order is stopped on another port.
    with served(prepared, os.path.join(work, "python-first"), python, python) as world:
        expect("beside a Python server, another port", None, "listening", world.home, world.db)
        expect("beside a Python server, the same port", REFUSED, "already in use", world.home, world.db, world.port)

    os.link(db, os.path.join(base, "second-name.db"))
    expect("a ledger with two hard links", REFUSED, "more than one hard link", home, db)
    os.remove(os.path.join(base, "second-name.db"))
    os.symlink(os.path.join(base, "gone.db"), os.path.join(base, "nowhere.db"))
    expect("a link that leads nowhere", REFUSED, "No such file", home, os.path.join(base, "nowhere.db"))
    expect("a directory that is missing", REFUSED, "No such file", home, os.path.join(base, "no", "tabus.db"))

    for number, (name, change, words) in enumerate(OTHER_SHAPES):
        other = copy_ledger(prepared.db, os.path.join(base, f"shape{number}"), lambda c, s=change: c.executescript(s))
        before = python_dump(other)
        expect(f"a ledger with {name}", REFUSED, words, home, other)
        if python_dump(other) != before:
            found.append((f"a ledger with {name}, afterwards", "the refused ledger was changed"))
    for number, (name, table, text, other_text, words) in enumerate(OTHER_CLAUSES):
        def change(con, table=table, text=text, other_text=other_text):
            made = [r[0] for r in con.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL ORDER BY rowid", (table,)
            )]
            if text not in made[0]:
                raise harness.Unmeasured(f"{text!r} is not in the text of {table}")
            con.executescript(f"PRAGMA foreign_keys = OFF; DROP TABLE {table};")
            for sql in (made[0].replace(text, other_text, 1), *made[1:]):
                con.execute(sql)

        other = copy_ledger(prepared.db, os.path.join(base, f"clause{number}"), change)
        expect(f"a ledger with {name}", REFUSED, words, home, other)
    old = copy_ledger(prepared.db, os.path.join(base, "old"), lambda c: c.executescript(OLD_TRACES))
    expect("a ledger with the parts of older versions", None, "listening", home, old)

    for name, text, other_text in OLD_CLAUSES:
        changed = OLD_TRACES.replace(text, other_text, 1)
        other = copy_ledger(prepared.db, os.path.join(base, f"old-{name}"), lambda c, s=changed: c.executescript(s))
        expect(f"such a part with {name}", REFUSED, name, home, other)
    found.append(("a long head in small pieces costs little", slow_head_problem(tabd, home, db)))
    found.append(("a server killed while it makes a ledger", killed_early_problem(base, tabd)))

    for name, kept in (("the -wal", ()), ("the -wal and -shm", ("-shm",)), ("the -wal and an empty file", ("",))):
        gone_home = os.path.join(base, f"gone, {name}")
        gone = without_its_ledger(prepared, gone_home, kept)
        others = {n: file_hashes(os.path.join(gone_home, n))[0] for n in other_files(gone_home)}
        expect(f"a ledger is gone but for {name}", None, "new ledger", gone_home, gone)
        with read_only(gone) as con:
            seen = [con.execute(q).fetchone()[0] for q in ("SELECT count(*) FROM nodes", "PRAGMA integrity_check")]
        found.append((f"the new one beside {name} is whole and blank", "" if seen == [0, "ok"] else f"{seen}"))
        same = others == {n: file_hashes(os.path.join(gone_home, n))[0] for n in others}
        found.append((f"other files beside {name} are untouched", "" if same else "one was changed or removed"))
    for name, blank, words in (("a ledger", False, "listening"), ("a file without tables", True, "new ledger")):
        cut = cut_short(prepared, os.path.join(base, f"cut {name}"), blank)
        expect(f"{name} whose last write was cut short", None, words, os.path.dirname(cut), cut)
        found.append((f"{name}: that write is taken back", cut_short_problem(cut)))
    waiting = with_waiting_rows(prepared, os.path.join(base, "waiting"), "CREATE TABLE extra (a TEXT)")
    before = file_hashes(waiting)
    expect("a refused ledger with rows in its -wal", REFUSED, "table extra: not known", os.path.dirname(waiting), waiting)
    found.append(("it keeps every byte", "" if file_hashes(waiting) == before else "it was changed"))
    text = os.path.join(base, "text.db")
    with open(text, "w", encoding="ascii") as fh:
        fh.write("not a database, but long enough to be read as the head of one " * 20)
    expect("a file that is no database", REFUSED, "not a database", home, text)

    new_home = os.path.join(base, "new-home")
    expect("no ledger yet", None, "new ledger", new_home, os.path.join(new_home, "tabus.db"))
    found.append(("a new ledger is as Python makes it", new_ledger_problem(work, python, new_home)))

    os.chmod(new_home, 0o755)
    expect("a state directory open to others", None, "tightened", new_home, os.path.join(new_home, "tabus.db"))
    mode = os.stat(new_home).st_mode & 0o777
    found.append(("it is closed to them", "" if mode == 0o700 else oct(mode)))

    config = os.path.join(home, "config.json")
    with open(config, "w", encoding="ascii") as fh:
        fh.write('{"port": "x"}')
    without_port = subprocess.run(
        [tabd], env=environment(home, db), capture_output=True, text=True, timeout=END_LIMIT_SEC
    )
    good = without_port.returncode == FAILED and "port" in without_port.stdout
    found.append(("a wrong setting", "" if good else f"{without_port}"))
    return found


def other_files(home):
    """Puts files that are not this server's beside a ledger, with names like its own; returns the names."""
    names = ("tabus.db.new", "tabus.db.new-wal", "tabus.db.old", "tabus.db-journal.txt")
    for name in names:
        with open(os.path.join(home, name), "w", encoding="ascii") as fh:
            fh.write(name)
    return names


def slow_head_problem(tabd, home, db):
    """Why one connection with a long head, its end sent byte by byte, takes too much of the
    processor, or ""."""
    port = server_harness.free_port()
    with started(tabd, home, db, port) as (code, log, _):
        if code is not None:
            return f"exit {code}: {log}"
        with socket.create_connection(("127.0.0.1", port), ANSWER_LIMIT_SEC) as s:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.sendall(b"GET /nowhere HTTP/1.1\r\n" + (b"X: " + b"a" * 60_000 + b"\r\n") * (MOST_HEADERS - 1) + b"Y: ")
            for _ in range(SINGLE_BYTES):
                s.sendall(b"a")
                time.sleep(0.0005)
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    used = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    return "" if used < PROCESSOR_SEC else f"{used:.1f} s of the processor"


def killed_early_problem(base, tabd):
    """Kills servers at moments spread over their start in an empty directory; returns why one
    started again on what is left does not serve, or "". Raises Unmeasured when no kill left a file
    without tables, or when every kill came on the same side of the moment the tables were there."""
    cut = half = 0
    for number in range(KILLS):
        home = os.path.join(base, f"killed{number}")
        db = os.path.join(home, "tabus.db")
        first = subprocess.Popen(
            [tabd, "--port", str(server_harness.free_port())], env=environment(home, db), stdout=subprocess.DEVNULL
        )
        until = time.monotonic() + END_LIMIT_SEC
        while not os.path.isdir(home) and time.monotonic() < until:
            pass
        time.sleep(number * KILL_STEP_SEC)
        first.kill()
        first.wait()
        cut += tables_in(db) == 0
        half += os.path.exists(db) and tables_in(db) == 0
        with started(tabd, home, db, server_harness.free_port()) as (code, log, _):
            if code is not None:
                return f"killed {number * KILL_STEP_SEC * 1000:.1f} ms after its directory was there: exit {code}, {log}"
    if not 0 < half <= cut < KILLS:
        raise harness.Unmeasured(
            f"{cut} of {KILLS} killed before the tables were there, {half} with a file without tables"
        )
    return ""


def new_ledger_problem(work, python, new_home):
    """Why the ledger the Rust server made is not the one Python makes, or ""."""
    home = os.path.join(work, "python-new")
    world = harness.World(home, python, python)
    with world.serving():
        pass
    mine = os.path.join(new_home, "tabus.db")
    if python_dump(mine) != python_dump(world.db):
        return "another shape"
    if os.stat(new_home).st_mode & 0o777 != 0o700:
        return f"the state directory is open to others: {oct(os.stat(new_home).st_mode)}"
    checks = [words_of_checks(db) for db in (mine, world.db)]
    return "" if checks[0] == checks[1] else f"other CHECK clauses: {checks}"


def words_of_checks(db):
    """Every CHECK clause of a ledger, without blanks, sorted."""
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
        texts = [r[0] for r in con.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")]
    bare = [re.sub(r"\s", "", re.sub(r"--[^\n]*", "", t)) for t in texts]
    return in_order(c for t in bare for c in re.findall(r"CHECK\(\w+IN\([^)]*\)\)", t))


def main():
    python = harness.python_build("python", ROOT)
    tabd = program("tabd")
    rust = harness.Build("rust", (tabd,), python.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-serve-compare-") as work:
        work = os.path.realpath(work)
        prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
        found = answers(prepared, work, python, rust) + starts(prepared, work, python, tabd)
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong, {len(INTENDED)} intended differences")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
