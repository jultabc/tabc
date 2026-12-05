#!/usr/bin/env python3
"""Verify the once-per-item thread/resume for a HELD item against the fake Codex queue of test_codex_coalesce.

Contract: one call path (HELD, item still listed, RESUME_HELD_S or more since held_added_at, owner, switch on,
no RESUME_TRY for that item), every no-call path, the try committed before the call, and the try kept across
rounds, restarts, timeouts and a failed result write. Run directly and check the exit code."""

import os
import shutil
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_codex_coalesce as base  # noqa: E402
from tabus import codex_coalesce as cc  # noqa: E402
from tabus.codex_appserver import AppServerClient, AppServerError, AppServerUnavailable  # noqa: E402

T, T2 = base.T, base.T2
fails = []
WRITER_REFUSAL = f"thread {T} already has an active writer"


def check(name, condition):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}")
    if not condition:
        fails.append(name)


class ResumeClient(base.FakeClient):
    """The coalesce fake plus thread_resume; the server's resume_fault (None, an exception or a callable) decides
    the reply, and every resume call is logged in server.resumed."""

    def queue_list(self, thread):
        items = super().queue_list(thread)
        if self.s.after_list:
            hook, self.s.after_list = self.s.after_list, None
            hook()
        return items

    def thread_resume(self, thread):
        self.s.resumed.append(thread)
        self.s.order.append(("resume", thread, committed(self.world, cc.RESUME_TRY, thread)))
        fault = self.s.resume_fault
        if callable(fault):
            fault(thread)
        elif fault is not None:
            raise fault


class World(base.World):
    """A coalesce world whose rounds use ResumeClient and whose receipt DB can be reopened (a daemon restart)."""

    def __init__(self, tmp, **kw):
        super().__init__(tmp, **kw)
        self.server.resumed = []
        self.server.order = []
        self.server.resume_fault = None
        self.server.after_list = None
        self.db_path = os.path.join(tmp, f"receipts-{os.path.basename(self.home)}.db")

    def round(self):
        def client():
            c = ResumeClient(self.server)
            c.world = self
            return c
        rec = cc.Reconciler(self.db, self.snap(), client, self.home, self.owner_dir,
                            lambda t: self.receipts.get(t, set()))
        return rec.run()

    def restart(self):
        self.db.close()
        self.db = cc.connect(self.db_path)

    def age(self, seconds, thread=T):
        """Sets held_added_at to now minus seconds."""
        self.db.execute("UPDATE codex_threads SET held_added_at=? WHERE thread_id=?", (time.time() - seconds, thread))


def events(w, kind, thread=T):
    return w.db.execute("SELECT COUNT(*) FROM codex_thread_events WHERE thread_id=? AND kind=?",
                        (thread, kind)).fetchone()[0]


def committed(w, kind, thread=T):
    """Counts events of a kind through a second connection, so only committed rows are seen."""
    other = sqlite3.connect(w.db_path)
    try:
        return other.execute("SELECT COUNT(*) FROM codex_thread_events WHERE thread_id=? AND kind=?",
                             (thread, kind)).fetchone()[0]
    finally:
        other.close()


def fresh(name, **kw):
    tmp = tempfile.mkdtemp(prefix="coalesce-resume-")
    w = World(tmp, **kw)
    w.routes["ada"] = (T, True)
    print(f"\n{name}")
    return w


def frozen_round(w, held_for):
    """Runs one round with time.time() frozen so the item has been held exactly held_for seconds."""
    now = time.time()
    w.db.execute("UPDATE codex_threads SET held_added_at=? WHERE thread_id=?", (now - held_for, T))
    real = cc.time.time
    cc.time.time = lambda: now
    try:
        return w.round()
    finally:
        cc.time.time = real


def held(w):
    """Queues one letter for ada and runs rounds until the item is HELD."""
    w.mail("ada", 1, 10)
    w.round()
    w.round()
    return w.phase() == "HELD"


def tidy(*worlds):
    for w in worlds:
        w.db.close()
        shutil.rmtree(w.tmp, ignore_errors=True)


def test_call_path_and_boundary():
    w = fresh("HELD item: no call before RESUME_HELD_S, one call at it, try committed before the call")
    check("item is HELD", held(w))
    check("no call while young", w.server.resumed == [])
    frozen_round(w, cc.RESUME_HELD_S - 1)
    check("no call one second before the limit", w.server.resumed == [])
    out = frozen_round(w, cc.RESUME_HELD_S)
    check("one call exactly at the limit", w.server.resumed == [T] and out[T] == "held")
    check("RESUME_TRY was committed before the call", w.server.order == [("resume", T, 1)])
    check("RESUME_OK logged once", events(w, cc.RESUME_OK) == 1)
    check("the item stays queued", len(w.ours()) == 1 and w.phase() == "HELD")
    w.round()
    check("second round: no call for the same item", w.server.resumed == [T])
    tidy(w)


def test_restarts():
    w = fresh("two restarts on the same receipt DB: still one call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.round()
    for n in (1, 2):
        w.restart()
        w.age(cc.RESUME_HELD_S)
        w.round()
        check(f"restart {n}: no new call", w.server.resumed == [T])
    check("one RESUME_TRY row", events(w, cc.RESUME_TRY) == 1)
    tidy(w)


def test_refusal_and_errors():
    for label, fault, kind in (
            ("active writer refusal", AppServerError(cc.ACTIVE_WRITER_CODE, WRITER_REFUSAL), cc.RESUME_REFUSED),
            ("other server error", AppServerError(-32601, "method not found"), cc.RESUME_ERROR),
            ("same code, other text", AppServerError(cc.ACTIVE_WRITER_CODE, "invalid params"), cc.RESUME_ERROR),
            ("timeout", AppServerUnavailable("no reply in time"), cc.RESUME_ERROR)):
        w = fresh(f"{label}: logged, never called again, queue unchanged")
        held(w)
        w.server.resume_fault = fault
        w.age(cc.RESUME_HELD_S)
        out = w.round()
        check(f"{label}: round still held", out[T] == "held")
        check(f"{label}: logged as {kind}", events(w, kind) == 1)
        detail = w.db.execute("SELECT detail FROM codex_thread_events WHERE kind=?", (kind,)).fetchone()[0]
        check(f"{label}: no server message text in the log", "writer" not in detail and "found" not in detail)
        calls_before = list(w.server.calls)
        w.server.resume_fault = None
        w.round()
        w.restart()
        w.round()
        check(f"{label}: no call after the next round and a restart", w.server.resumed == [T])
        check(f"{label}: later rounds only list", w.server.calls[len(calls_before):] == ["list", "list"])
        check(f"{label}: item still queued", len(w.ours()) == 1 and w.phase() == "HELD")
        tidy(w)


def test_two_threads_same_item_seq():
    w = fresh("two threads, both item 1: one call each")
    w.routes["bob"] = (T2, True)
    w.mail("bob", 1, 20)
    held(w)
    seqs = [r[0] for r in w.db.execute("SELECT held_item_seq FROM codex_threads ORDER BY thread_id")]
    check("both threads hold item 1", seqs == [1, 1])
    w.age(cc.RESUME_HELD_S, T)
    w.age(cc.RESUME_HELD_S, T2)
    w.round()
    w.round()
    check("each thread resumed once", sorted(w.server.resumed) == sorted([T, T2]))
    tidy(w)


def test_no_call_paths():
    w = fresh("switch off: no call and no try row")
    held(w)
    w.age(cc.RESUME_HELD_S)
    os.environ[cc.RESUME_SWITCH] = cc.RESUME_SWITCH_OFF
    try:
        w.round()
    finally:
        del os.environ[cc.RESUME_SWITCH]
    check("switch off: no call", w.server.resumed == [] and events(w, cc.RESUME_TRY) == 0)
    tidy(w)

    w = fresh("held_added_at missing: no call")
    held(w)
    w.db.execute("UPDATE codex_threads SET held_added_at=NULL WHERE thread_id=?", (T,))
    w.round()
    check("no held_added_at: no call", w.server.resumed == [])
    tidy(w)

    w = fresh("new letter updates the item: update path, then the same item is not called again")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.round()
    w.mail("ada", 2, 11)
    out = w.round()
    check("new letter takes the update path", out[T] == "updated")
    w.age(cc.RESUME_HELD_S)
    w.round()
    check("same item after update: no second call", w.server.resumed == [T])
    tidy(w)

    w = fresh("letter read: delete path, no call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.read_all("ada")
    w.round()
    check("read letter: no call", w.server.resumed == [])
    tidy(w)

    w = fresh("item consumed before the list: gone path, no call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.server.consume(T)
    w.round()
    check("consumed item: no call", w.server.resumed == [])
    tidy(w)

    w = fresh("list fails: no call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.server.refuse.add("list")
    w.round()
    check("list refused: no call", w.server.resumed == [])
    tidy(w)


def test_not_owner():
    tmp = tempfile.mkdtemp(prefix="coalesce-resume-owner-")
    home_a, home_b = os.path.join(tmp, "home-a"), os.path.join(tmp, "home-b")
    os.makedirs(home_a)
    os.makedirs(home_b)
    a, b = World(tmp, home=home_a), World(tmp, home=home_b)
    b.server = a.server
    print("\nanother home owns the thread: no call")
    for w in (a, b):
        w.routes["ada"] = (T, True)
        w.mail("ada", 1, 10)
    a.round()
    a.round()
    b.db.execute("INSERT INTO codex_threads (thread_id, phase, held_item_seq, held_added_at, submission_id,"
                 " updated_at) VALUES (?, 'HELD', 1, ?, ?, ?)",
                 (T, time.time() - cc.RESUME_HELD_S, a.ours()[0]["id"], time.time()))
    out = b.round()
    check("other home: not-owner and no call", out[T] == "not-owner" and a.server.resumed == [])
    a.db.close()
    b.db.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_owner_moves_during_round():
    w = fresh("owner record moves to another home after the list: no call, no try row")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.server.after_list = lambda: cc._write_owner(cc.owner_path(T, w.owner_dir), "HOME-OTHER", replace=True)
    out = w.round()
    check("owner moved: not-owner, no call, no try row",
          out[T] == "not-owner" and w.server.resumed == [] and events(w, cc.RESUME_TRY) == 0)
    tidy(w)


def test_adopt_and_recover_rounds():
    saved = cc.RESUME_HELD_S
    cc.RESUME_HELD_S = 0
    try:
        w = fresh("adopting an item already in the queue: no call in the adopt round, one call after")
        w.mail("ada", 1, 10)
        w.server.queues[T] = [{"id": "sid-1", "cid": cc.CLIENT_ID_PREFIX + "x",
                               "text": cc.full_text("[dm] 1 unread · from: ben", 1, 1)}]
        w.round()
        check("adopt round: no call", w.server.resumed == [])
        w.round()
        check("next HELD round: one call", w.server.resumed == [T])
        tidy(w)

        w = fresh("recovering a lost add: no call in the recovery round, one call after")
        w.mail("ada", 1, 10)
        w.server.lost.add("add")
        w.round()
        check("lost add leaves ADD_INTENT", w.phase() == "ADD_INTENT")
        w.round()
        check("recovery round: no call", w.server.resumed == [] and w.phase() == "HELD")
        w.round()
        check("next HELD round: one call", w.server.resumed == [T])
        tidy(w)
    finally:
        cc.RESUME_HELD_S = saved


def test_consumed_after_list():
    w = fresh("item consumed between the list and the call: one call, then the gone path, no second call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    w.server.resume_fault = lambda thread: w.server.consume(thread)
    w.round()
    check("resumed once", w.server.resumed == [T] and events(w, cc.RESUME_OK) == 1)
    w.server.resume_fault = None
    w.round()
    check("next round leaves HELD", w.phase() != "HELD")
    w.round()
    check("no second call", w.server.resumed == [T])
    tidy(w)


def failing_event(kind):
    """Returns a Thread.event replacement that raises sqlite3.OperationalError for one kind."""
    real = cc.Thread.event

    def event(self, k, detail=""):
        if k == kind:
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, k, detail)
    return real, event


def test_write_failures():
    w = fresh("RESUME_TRY write fails: no call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    real, cc.Thread.event = failing_event(cc.RESUME_TRY)
    try:
        try:
            w.round()
            raised = False
        except sqlite3.OperationalError:
            raised = True
    finally:
        cc.Thread.event = real
    check("try write failure is raised, not swallowed", raised)
    check("try write failure: no call and no try row", w.server.resumed == [] and events(w, cc.RESUME_TRY) == 0)
    tidy(w)

    w = fresh("result write fails after the call: try kept, no second call")
    held(w)
    w.age(cc.RESUME_HELD_S)
    real, cc.Thread.event = failing_event(cc.RESUME_OK)
    try:
        out = w.round()
    finally:
        cc.Thread.event = real
    check("round still held", out[T] == "held")
    check("one call, try kept, no result row", w.server.resumed == [T] and events(w, cc.RESUME_TRY) == 1
          and events(w, cc.RESUME_OK) == 0)
    w.round()
    w.restart()
    w.round()
    check("no second call after a round and a restart", w.server.resumed == [T])
    tidy(w)


def test_request_params():
    print("\nthread_resume request")
    sent = []
    c = AppServerClient.__new__(AppServerClient)
    c.call = lambda method, params: sent.append((method, params)) or {"thread": {}}
    c.thread_resume(T)
    check("method and params", sent == [("thread/resume", {"threadId": T, "excludeTurns": True})])


def test_guide_states_the_limit():
    print("\ndocs/reference.md states RESUME_HELD_S, the switch and the event names")
    with open(os.path.join(ROOT, "docs", "reference.md"), encoding="utf-8") as f:
        guide = f.read()
    check("guide names the hold limit", f"queued for {cc.RESUME_HELD_S} seconds or more" in guide)
    check("guide names the switch", f"`{cc.RESUME_SWITCH}={cc.RESUME_SWITCH_OFF}`" in guide)
    for kind in (cc.RESUME_TRY, cc.RESUME_OK, cc.RESUME_REFUSED, cc.RESUME_ERROR):
        check(f"guide names the event {kind}", f"`{kind}`" in guide)
    with open(os.path.join(ROOT, "docs", "faq.md"), encoding="utf-8") as f:
        readme = " ".join(f.read().split())
    check("readme names the hold limit", f"queued for {cc.RESUME_HELD_S} seconds or more" in readme)
    check("readme names the switch", f"`{cc.RESUME_SWITCH}={cc.RESUME_SWITCH_OFF}`" in readme)


def main():
    os.environ.pop(cc.RESUME_SWITCH, None)
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\n{'FAIL ' + str(len(fails)) if fails else 'PASS'} codex resume")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
