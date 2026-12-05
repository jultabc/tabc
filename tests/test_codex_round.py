#!/usr/bin/env python3
"""Verify the reconcile round reads routes, unread and receipts from a temporary bus and acts through a fake queue."""

import io
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout

TMP = tempfile.mkdtemp(prefix="codex-round-")
os.environ["TABC_HOME"] = os.path.join(TMP, "home")
os.environ["TABC_DB"] = os.path.join(TMP, "bus.db")
os.environ["DOORBELL_LEDGER"] = os.path.join(TMP, "ring.db")
os.environ["TABC_CODEX_OWNER_DIR"] = os.path.join(TMP, "owners")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tabus import codex_appserver, codex_coalesce, codex_round, doorbell, doorbell_poll  # noqa: E402

fails = []
T = "01a23873-b3c9-7532-8e63-d1db7bbaf892"
T2 = "01a23873-b3c9-7532-8e63-d1db7bbaf893"
T3 = "01a23873-b3c9-7532-8e63-d1db7bbaf894"
RECEIPTS = os.path.join(TMP, "receipts.db")


def check(name, condition):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}")
    if not condition:
        fails.append(name)


class Client:
    """Fake app-server client: one queue, counts connections."""

    opened = 0
    queue = []
    malformed_add = set()

    def __enter__(self):
        Client.opened += 1
        return self

    def __exit__(self, *exc):
        pass

    def queue_list(self, thread):
        return [{"id": i["id"], "client_id": i["cid"], "text": i["text"]} for i in Client.queue]

    def queue_add(self, thread, cid, text):
        if thread in Client.malformed_add:
            return codex_appserver.queued_item({"unexpected": True})["id"]
        Client.queue.append({"id": f"s{len(Client.queue)}", "cid": cid, "text": text})
        return Client.queue[-1]["id"]

    def queue_update(self, thread, sid, text):
        for i in Client.queue:
            if i["id"] == sid:
                i["text"] = text

    def queue_delete(self, thread, sid):
        before = len(Client.queue)
        Client.queue[:] = [i for i in Client.queue if i["id"] != sid]
        return len(Client.queue) < before

    def turns_newest_first(self, thread):
        return iter(())


def bus(routes, deliveries, snoozed=()):
    if os.path.exists(os.environ["TABC_DB"]):
        os.unlink(os.environ["TABC_DB"])
    con = sqlite3.connect(os.environ["TABC_DB"])
    con.executescript("""
        CREATE TABLE messages (id TEXT PRIMARY KEY, tac_id TEXT, broadcast INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE deliveries (id INTEGER PRIMARY KEY, message_id TEXT, recipient_id TEXT, state TEXT);
        CREATE TABLE tab_routes (node_id TEXT, adapter TEXT, target TEXT, auto_enter INTEGER, revoked_at TEXT);
        CREATE TABLE nodes (node_id TEXT PRIMARY KEY, snooze_until TEXT);
        """)
    con.executemany("INSERT INTO tab_routes VALUES (?, ?, ?, ?, ?)", routes)
    for did, mid, rcpt in deliveries:
        con.execute("INSERT OR IGNORE INTO messages(id) VALUES (?)", (mid,))
        con.execute("INSERT INTO deliveries VALUES (?, ?, ?, 'ACCEPTED')", (did, mid, rcpt))
    for node in snoozed:
        con.execute("INSERT INTO nodes VALUES (?, '2999-01-01T00:00:00+00:00')", (node,))
    con.commit()
    con.close()


def senders(node):
    return [{"sender": "ben", "count": 1}]


def run(mode="LIVE"):
    return codex_round.run_round(mode, senders, log=lambda line: None, open_client=Client, receipt_db=RECEIPTS)


def test_routes_and_add():
    print("\ncodex-queue route with unread: one item; other adapters left to decide")
    bus([("ada", "codex-queue", T, 1, None), ("ivy", "iterm2", "w0t0p0", 1, None),
         ("old", "codex-queue", T, 1, "2026-01-01"), ("bad", "codex-queue", "not-a-uuid", 1, None)],
        [(1, "m1", "ada"), (2, "m1", "ivy")])
    logged = []
    nodes, out = codex_round.run_round("LIVE", senders, log=logged.append, open_client=Client, receipt_db=RECEIPTS)
    check("codex nodes are the live, well-formed codex-queue routes", nodes == {"ada"})
    check("one queued item for the thread", out == {T: "queued"} and len(Client.queue) == 1)
    check("item text names the node", Client.queue[0]["text"].startswith("ada: "))
    check("malformed target is logged", any("bad" in line for line in logged))


def test_idle_opens_nothing():
    print("\nidle thread without new letters: no app-server connection")
    Client.queue.clear()
    bus([("ada", "codex-queue", T, 1, None)], [])
    for _ in range(3):
        if run()[1] == {T: "idle"}:
            break
    with sqlite3.connect(RECEIPTS) as db:
        phase = db.execute("SELECT phase FROM codex_threads WHERE thread_id=?", (T,)).fetchone()[0]
    check("thread settled to IDLE", phase == "IDLE")
    before = Client.opened
    run()
    run()
    check("no connection on quiet rounds", Client.opened == before)


def test_snoozed_and_shadow():
    print("\nsnoozed node and SHADOW mode add nothing")
    Client.queue.clear()
    bus([("ada", "codex-queue", T, 1, None)], [(5, "m5", "ada")], snoozed=["ada"])
    run()
    check("snoozed node adds nothing", not Client.queue)
    bus([("ada", "codex-queue", T, 1, None)], [(6, "m6", "ada")])
    run("SHADOW")
    check("SHADOW without broadcast adds nothing", not Client.queue)


def test_routes_unreadable():
    print("\nroute table unreadable: the round raises and acts on nothing")
    con = sqlite3.connect(os.environ["TABC_DB"])
    con.execute("DROP TABLE tab_routes")
    con.commit()
    con.close()
    try:
        run()
        raised = False
    except sqlite3.Error:
        raised = True
    check("round raises", raised)
    buf = io.StringIO()
    with redirect_stdout(buf):
        first = doorbell._codex_round("LIVE", last := {})
        second = doorbell._codex_round("LIVE", last)
    check("daemon wrapper returns no codex nodes", first == set() and second == set())
    check("failure printed once", buf.getvalue().count("round failed") == 1)


def test_ring_records():
    print("\nreconcile outcomes are recorded in the ring ledger")
    with sqlite3.connect(os.environ["DOORBELL_LEDGER"]) as led:
        rows = led.execute("SELECT recipient, outcome FROM rings").fetchall()
    check("QUEUED recorded for ada", ("ada", "QUEUED") in rows)
    check("ledger lives in the temp folder", doorbell_poll.LEDGER_DB.startswith(TMP))


def test_updated_counts_as_rung():
    print("\nan UPDATED item raises the rung mark, so a later terminal route does not ring the same mail")
    Client.queue.clear()
    bus([("ada", "codex-queue", T, 1, None)], [(10, "m10", "ada")])
    run()
    bus([("ada", "codex-queue", T, 1, None)], [(10, "m10", "ada"), (11, "m11", "ada")])
    out = run()[1]
    with sqlite3.connect(os.environ["DOORBELL_LEDGER"]) as led:
        high = doorbell_poll.last_rung_high(led, "ada", "LIVE")
    check("second letter updates the item", out == {T: "updated"})
    check("rung mark is the updated high", high == 11)
    check("notified outcomes come from one place",
          set(codex_coalesce.NOTIFIED_OUTCOMES) <= set(doorbell_poll.SUPPRESSING)
          and "QUEUED" not in open(os.path.join(ROOT, "tabus", "doorbell_poll.py"), encoding="utf-8").read())


def test_malformed_reply_keeps_round():
    print("\na malformed add reply on one thread: the next thread is still handled in the same round")
    Client.queue.clear()
    Client.malformed_add = {T2}
    bus([("cid", "codex-queue", T2, 1, None), ("dee", "codex-queue", T3, 1, None)],
        [(20, "m20", "cid"), (21, "m21", "dee")])
    try:
        out = run()[1]
    finally:
        Client.malformed_add = set()
    check("first thread reports unavailable", out.get(T2, "").startswith("unavailable"))
    check("second thread queued in the same round", out.get(T3) == "queued")


def test_status_shows_events():
    print("\ntabm codex-status prints the latest events of each thread")
    from argparse import Namespace

    from tabus import admin, paths
    db = codex_coalesce.connect(paths.state(codex_round.RECEIPT_DB_NAME))
    with codex_coalesce.tx(db):
        db.execute("INSERT INTO codex_threads (thread_id, phase, updated_at) VALUES (?, 'IDLE', 0)", (T,))
        th = codex_coalesce.Thread(db, T)
        th.event("EDITED_OUTSIDE", "item 1")
        th.event("RETIRED", "consumed")
    db.close()
    for count, expect in ((admin.CODEX_STATUS_EVENTS, ["RETIRED", "EDITED_OUTSIDE"]), (1, ["RETIRED"])):
        buf = io.StringIO()
        with redirect_stdout(buf):
            admin.codex_status(Namespace(events=count))
        diag_line, *lines = buf.getvalue().splitlines()
        kinds = [line.split()[1] for line in lines[1:]]
        check(f"--events {count} shows {', '.join(expect)} newest first", lines[0].startswith(T) and kinds == expect)
        check("first line shows the diag log health", diag_line.startswith("diag=") and "failures=0" in diag_line)


def test_adapter_name_one_place():
    print("\nthe codex-queue adapter name is spelled in one module")
    pkg = os.path.join(ROOT, "tabus")
    spelled = [f for f in sorted(os.listdir(pkg)) if f.endswith(".py")
               and '"codex-queue"' in open(os.path.join(pkg, f), encoding="utf-8").read()]
    check("only codex_queue.py spells it", spelled == ["codex_queue.py"])


def main():
    try:
        for name in ("test_adapter_name_one_place", "test_routes_and_add", "test_idle_opens_nothing", "test_snoozed_and_shadow",
                     "test_ring_records", "test_updated_counts_as_rung", "test_malformed_reply_keeps_round",
                     "test_status_shows_events", "test_routes_unreadable"):
            globals()[name]()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{'FAIL ' + str(len(fails)) if fails else 'PASS'} codex round")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
