#!/usr/bin/env python3
"""GET /health: loopback-only, unsigned, read-only ledger check.

Runs as a script (exit code) and under pytest. Every ledger lives in a temp directory
created by the test.
"""

import http.server
import json
import os
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server_harness  # noqa: E402
from tabus import bus, health  # noqa: E402

KEYS = ("db", "ok", "version")
DB_ERROR_BODY = {"ok": False, "db": "error"}
OK_BODY = {"ok": True, "db": "ok", "version": bus.__version__}
LOOPBACK_CASES = (
    ("127.0.0.1", True),
    ("127.5.5.5", True),
    ("::1", True),
    ("0.0.0.0", False),
    ("::", False),
    ("192.168.1.5", False),
    ("10.0.0.2", False),
    ("localhost", False),
    ("", False),
    ("not an address", False),
    (None, False),
)


def fetch(base, method, path, headers=None, data=None):
    """Takes a request spec; returns (status, parsed JSON body)."""
    req = urllib.request.Request(base + path, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def drop_ledger(dbpath):
    """Takes a ledger path; removes the file and its WAL side files."""
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(dbpath + suffix)
        except FileNotFoundError:
            pass


def run_with_daemon(body):
    """Takes a function of (base url, ledger path); runs it against a fresh temp tabd."""
    tmpdir = tempfile.mkdtemp(prefix="health_")
    dbpath = os.path.join(tmpdir, "t.db")
    proc, _port, base, _log = server_harness.start(ROOT, tmpdir, dbpath)
    try:
        body(base, dbpath)
    finally:
        server_harness.stop(proc)


def served_checks(base, dbpath):
    """Runs the checks that need a live tabd, in an order that ends with the ledger broken."""
    con = sqlite3.connect(dbpath)
    try:
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        con.close()
    code, body = fetch(base, "GET", "/health")
    assert code == 200 and tuple(sorted(body)) == KEYS and body == OK_BODY, (code, body)

    plain = fetch(base, "GET", "/health")
    assert fetch(base, "GET", "/health?x=1&node=a") == plain
    headers = {"X-Node": "nobody", "X-Node-Ts": "0", "X-Node-Sig": "bad"}
    assert fetch(base, "GET", "/health", headers) == plain

    assert fetch(base, "GET", "/status")[0] == 401
    assert fetch(base, "GET", "/no-such-path")[0] == 404
    health_post = fetch(base, "POST", "/health", data=b"{}")
    assert health_post == fetch(base, "POST", "/no-such-path", data=b"{}")
    assert health_post[0] == 401

    drop_ledger(dbpath)
    assert fetch(base, "GET", "/health") == (503, DB_ERROR_BODY)
    assert not os.path.exists(dbpath), "the check created the ledger file"

    sqlite3.connect(dbpath).close()
    assert fetch(base, "GET", "/health") == (503, DB_ERROR_BODY)

    drop_ledger(dbpath)
    with open(dbpath, "wb") as fh:
        fh.write(b"this is not a sqlite file" * 200)
    assert fetch(base, "GET", "/health") == (503, DB_ERROR_BODY)


def test_served_health():
    run_with_daemon(served_checks)


def test_write_lock_does_not_block_the_read():
    path = os.path.join(tempfile.mkdtemp(prefix="health_"), "wal.db")
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE messages (id INTEGER)")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO messages VALUES (1)")
        assert health.health_answer(path) == (200, OK_BODY)
        writer.execute("ROLLBACK")
    finally:
        writer.close()


SPECIAL_NAMES = ("x#y", "x?y", "led%3F", "a b", "plain")
READONLY_URI_OWNERS = ("bus.py", "tac_migration.py")


def test_special_characters_in_the_ledger_path():
    for name in SPECIAL_NAMES:
        folder = os.path.join(tempfile.mkdtemp(prefix="health_"), name)
        os.makedirs(folder)
        path = os.path.join(folder, "tabus.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE messages (id INTEGER)")
        con.commit()
        con.close()
        parent = os.path.dirname(folder)
        before = sorted(os.listdir(parent)), sorted(os.listdir(folder))
        assert health.health_answer(path) == (200, OK_BODY), name
        assert (sorted(os.listdir(parent)), sorted(os.listdir(folder))) == before, name


def test_special_characters_missing_ledger_creates_nothing():
    for name in SPECIAL_NAMES:
        parent = tempfile.mkdtemp(prefix="health_")
        folder = os.path.join(parent, name)
        os.makedirs(folder)
        path = os.path.join(folder, "tabus.db")
        assert health.health_answer(path) == (503, DB_ERROR_BODY), name
        assert os.listdir(folder) == [] and os.listdir(parent) == [name], name


def test_readonly_uri_is_built_in_one_place():
    package = os.path.join(ROOT, "tabus")
    found = []
    for fname in sorted(os.listdir(package)):
        if fname.endswith(".py") and fname not in READONLY_URI_OWNERS:
            with open(os.path.join(package, fname), encoding="utf-8") as f:
                if "mode=ro" in f.read():
                    found.append(fname)
    assert found == [], found


def test_unreadable_file_answers_503():
    path = os.path.join(tempfile.mkdtemp(prefix="health_"), "locked.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE messages (id INTEGER)")
    con.commit()
    con.close()
    os.chmod(path, 0)
    try:
        if os.access(path, os.R_OK):
            return
        assert health.health_answer(path) == (503, DB_ERROR_BODY)
    finally:
        os.chmod(path, 0o600)


def test_loopback_judgement():
    for address, expected in LOOPBACK_CASES:
        assert health.is_loopback_address(address) is expected, address


def test_wildcard_bind_is_judged_by_the_bound_address():
    server = http.server.HTTPServer(("0.0.0.0", 0), http.server.BaseHTTPRequestHandler)
    try:
        assert health.is_loopback_address(server.server_address[0]) is False
    finally:
        server.server_close()


if __name__ == "__main__":
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except BaseException as e:  # noqa: BLE001
                failed.append(name)
                print(f"FAIL {name} — {type(e).__name__}: {e}")
    print(f"=== Results: FAIL {len(failed)} ===")
    sys.exit(1 if failed else 0)
