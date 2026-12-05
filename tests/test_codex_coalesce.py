#!/usr/bin/env python3
"""Verify one-notice-per-thread reconciliation against a fake Codex queue and turn log."""

import os
import shutil
import sys
import tempfile
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tabus import codex_coalesce as cc  # noqa: E402
from tabus.codex_appserver import AppServerError, AppServerUnavailable  # noqa: E402

fails = []
T = "01a23873-b3c9-7532-8e63-d1db7bbaf892"
T2 = "01a23873-b3c9-7532-8e63-d1db7bbaf893"


def check(name, condition):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}")
    if not condition:
        fails.append(name)


class FakeServer:
    """A queue per thread plus a turn log; faults are armed per method."""

    def __init__(self):
        self.queues = {}
        self.turns = {}
        self.clock = time.time()
        self.lost = set()
        self.refuse = set()
        self.refuse_always = set()
        self.keep_on_delete = False
        self.down = False
        self.after_update = None
        self.before_update = None
        self.calls = []

    def consume(self, thread, index=0, text=None):
        item = self.queues[thread].pop(index)
        body = text if text is not None else item["text"]
        self.clock = max(self.clock, time.time()) + 10
        self.turns.setdefault(thread, []).insert(0, {"started_at": self.clock, "user_messages": [
            {"client_id": item["cid"], "text": body}]})

    def user_delete(self, thread, index=0):
        self.queues[thread].pop(index)

    def ours(self, thread):
        return [i for i in self.queues.get(thread, []) if i["cid"].startswith(cc.CLIENT_ID_PREFIX)]


class FakeClient:
    def __init__(self, server):
        self.s = server

    def __enter__(self):
        if self.s.down:
            raise AppServerUnavailable("down")
        return self

    def __exit__(self, *exc):
        pass

    def _fault(self, method):
        self.s.calls.append(method)
        if method in self.s.refuse_always:
            raise AppServerError(-32600, "refused")
        if method in self.s.refuse:
            self.s.refuse.discard(method)
            raise AppServerError(-32600, "refused")

    def _lost(self, method):
        if method in self.s.lost:
            self.s.lost.discard(method)
            raise AppServerUnavailable("reply lost")

    def queue_list(self, thread):
        self._fault("list")
        self._lost("list")
        return [{"id": i["id"], "client_id": i["cid"], "text": i["text"]} for i in self.s.queues.get(thread, [])]

    def queue_add(self, thread, cid, text):
        self._fault("add")
        sid = str(uuid.uuid4())
        self.s.clock += 1
        self.s.queues.setdefault(thread, []).append({"id": sid, "cid": cid, "text": text})
        self._lost("add")
        return sid

    def queue_update(self, thread, sid, text):
        if self.s.before_update:
            self.s.before_update()
        self._fault("update")
        for i in self.s.queues.get(thread, []):
            if i["id"] == sid:
                if self.s.after_update:
                    hook, self.s.after_update = self.s.after_update, None
                    hook()
                    if not any(x["id"] == sid for x in self.s.queues.get(thread, [])):
                        self._lost("update")
                        return
                i["text"] = text
                self._lost("update")
                return
        raise AppServerError(-32600, f"queued submission not found: {sid}")

    def queue_delete(self, thread, sid):
        self._fault("delete")
        if self.s.keep_on_delete:
            return False
        q = self.s.queues.get(thread, [])
        for n, i in enumerate(q):
            if i["id"] == sid:
                q.pop(n)
                self._lost("delete")
                return True
        self._lost("delete")
        return False

    def turns_newest_first(self, thread):
        self._fault("turns")
        self._lost("turns")
        yield from self.s.turns.get(thread, [])


class World:
    """Bus state the snapshot is built from, plus the receipt DB and owner directory."""

    def __init__(self, tmp, home="HOME-A", mode="LIVE"):
        self.tmp = tmp
        self.home = home
        self.mode = mode
        self.routes = {}
        self.snoozed = set()
        self.removed = set()
        self.unread = {}
        self.sender = {}
        self.sender_fail = set()
        self.rung = {}
        self.receipts = {}
        self.db = cc.connect(os.path.join(tmp, f"receipts-{os.path.basename(home)}.db"))
        self.owner_dir = os.path.join(tmp, "owners")
        self.server = FakeServer()

    def mail(self, node, count, high, sender="ben", bc=False):
        self.unread[node] = (count, high, bc)
        self.sender[node] = sender

    def read_all(self, node):
        self.unread.pop(node, None)

    def snap(self):
        def senders(node):
            if node in self.sender_fail:
                return None
            count = self.unread.get(node, (0,))[0]
            return [{"sender": self.sender.get(node, "ben"), "count": count}] if count else []
        return cc.Snapshot(self.mode, dict(self.routes), set(self.snoozed), set(self.removed),
                           dict(self.unread), senders,
                           lambda s: f"[dm] {s[0]['count']} unread · from: {s[0]['sender']}",
                           lambda node: self.rung.get(node, 0))

    def round(self):
        rec = cc.Reconciler(self.db, self.snap(), lambda: FakeClient(self.server), self.home,
                            self.owner_dir, lambda t: self.receipts.get(t, set()))
        return rec.run()

    def phase(self, thread=T):
        row = self.db.execute("SELECT phase FROM codex_threads WHERE thread_id=?", (thread,)).fetchone()
        return row[0] if row else None

    def node(self, node, thread=T):
        return self.db.execute("SELECT * FROM codex_thread_nodes WHERE thread_id=? AND node_id=?",
                               (thread, node)).fetchone()

    def ours(self, thread=T):
        return self.server.ours(thread)

    def text(self, thread=T):
        ours = self.ours(thread)
        return ours[0]["text"] if ours else None


def fresh(name, **kw):
    tmp = tempfile.mkdtemp(prefix="coalesce-")
    w = World(tmp, **kw)
    w.routes["ada"] = (T, True)
    print(f"\n{name}")
    return w


def tidy(*worlds):
    for w in worlds:
        w.db.close()
        shutil.rmtree(w.tmp, ignore_errors=True)


def test_basic_paths():
    w = fresh("new mail adds one item; more mail updates it; reading all deletes it")
    w.round()
    check("first contact with no mail stays IDLE and adds nothing", w.phase() == "IDLE" and not w.ours())
    w.mail("ada", 1, 10)
    w.round()
    check("one item after first mail", len(w.ours()) == 1 and w.phase() == "HELD")
    check("item ends with a version tag", cc.parse_tag(w.text()) == (1, 1))
    w.mail("ada", 2, 11)
    w.round()
    check("second mail updates the same item", len(w.ours()) == 1 and "2 unread" in w.text())
    w.mail("ada", 3, 12, sender="ben")
    w.round()
    check("same sender one more letter still one item", len(w.ours()) == 1 and cc.parse_tag(w.text()) == (1, 3))
    w.round()
    check("no change, no new version", cc.parse_tag(w.text()) == (1, 3))
    w.mail("ada", 1, 12)
    w.round()
    check("reading down updates the count (no new wake)", len(w.ours()) == 1 and "1 unread" in w.text())
    w.read_all("ada")
    w.round()
    check("unread zero deletes the item", not w.ours() and w.phase() == "IDLE")
    tidy(w)


def test_consumed_then_new():
    w = fresh("a consumed notice is not re-added for the same mail; new mail adds")
    w.mail("ada", 1, 10)
    w.round()
    w.server.consume(T)
    w.round()
    check("consumed with the same unread adds nothing", not w.ours() and w.phase() == "IDLE")
    check("notified equals the consumed version high", w.node("ada")["notified"] == 10)
    w.mail("ada", 2, 11)
    w.round()
    check("new letter after consumption adds one", len(w.ours()) == 1)
    tidy(w)


def test_reading_while_consumed():
    w = fresh("recipient reading after consumption: no wake")
    w.mail("ada", 3, 12)
    w.round()
    w.server.consume(T)
    w.mail("ada", 1, 12)
    w.round()
    check("reading down after consumption adds nothing", not w.ours())
    tidy(w)


def test_delete_lost_and_race():
    w = fresh("delete reply lost, then retried")
    w.mail("ada", 1, 10)
    w.round()
    w.read_all("ada")
    w.server.lost.add("delete")
    w.round()
    check("lost delete leaves DELETE_INTENT", w.phase() == "DELETE_INTENT" and not w.ours())
    w.round()
    check("recovery finds no item and no turn: GONE", w.phase() == "GONE" and not w.ours())
    w.round()
    check("GONE with no unread retires to IDLE", w.phase() == "IDLE" and not w.ours())
    w.mail("ada", 1, 11)
    w.round()
    check("letter after delete adds one", len(w.ours()) == 1)
    tidy(w)


def test_update_seen_older_version():
    w = fresh("update overlaps consumption: earlier version entered")
    w.routes["ben"] = (T, True)
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ben", 1, 20)
    w.server.after_update = lambda: w.server.consume(T)
    w.round()
    check("after overlap there is no item yet or one new item", len(w.ours()) <= 1)
    w.round()
    check("ben, only in the later version, is notified again", len(w.ours()) == 1 and "ben" in w.text())
    check("ada keeps the consumed version high", w.node("ada")["notified"] == 10)
    tidy(w)


def test_aba_versions():
    w = fresh("A then B then A: the tag picks the first version")
    w.mail("ada", 1, 10, sender="ben")
    w.round()
    first = w.text()
    w.mail("ada", 1, 11, sender="cid")
    w.round()
    w.mail("ada", 1, 12, sender="ben")
    w.round()
    w.server.consume(T, text=first)
    w.round()
    check("first version consumed sets notified to its high", w.node("ada")["notified"] in (10, 12))
    check("a later letter (high 12) is notified again", len(w.ours()) == 1 and cc.parse_tag(w.text())[1] == 1)
    tidy(w)


def test_gone():
    w = fresh("item vanishes without a turn: GONE")
    w.mail("ada", 1, 10)
    w.round()
    w.server.user_delete(T)
    w.round()
    check("vanished item without a turn goes GONE", w.phase() == "GONE" and not w.ours())
    for _ in range(12):
        w.round()
    check("same mail never re-added while GONE", not w.ours() and w.phase() == "GONE")
    w.mail("ada", 2, 11)
    w.round()
    check("new letter after GONE adds one", len(w.ours()) == 1 and w.phase() == "HELD")
    tidy(w)

    w = fresh("GONE then unread zero returns IDLE")
    w.mail("ada", 1, 10)
    w.round()
    w.server.user_delete(T)
    w.round()
    w.read_all("ada")
    w.round()
    check("GONE with no unread retires to IDLE", w.phase() == "IDLE" and w.node("ada")["notified"] == 10)
    tidy(w)

    w = fresh("update reply lost then item vanished: floor covers the intent")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.server.lost.add("update")
    w.round()
    w.server.user_delete(T)
    w.round()
    check("GONE floor includes the unconfirmed version", w.node("ada")["gone_floor"] == 11)
    w.round()
    check("no add for mail inside the floor", not w.ours())
    tidy(w)


def versions_of(w, thread=T):
    return w.db.execute("SELECT COUNT(*) FROM codex_item_versions WHERE thread_id=?", (thread,)).fetchone()[0]


def round_failing_in_retire(w):
    """Runs one round with retiring forced to fail; returns True when the failure reached the caller."""
    def fail(self, th, reason):
        raise RuntimeError("injected")
    original = cc.Reconciler._retire_rows
    cc.Reconciler._retire_rows = fail
    try:
        w.round()
        return False
    except RuntimeError:
        return True
    finally:
        cc.Reconciler._retire_rows = original


def test_retire_one_transaction():
    w = fresh("consumed item: the notified mark and the retire are saved together")
    w.mail("ada", 1, 10)
    w.round()
    first = w.text()
    w.mail("ada", 2, 11)
    w.round()
    w.server.consume(T, text=first)
    before = (w.phase(), w.node("ada")["notified"], versions_of(w))
    failed = round_failing_in_retire(w)
    after = (w.phase(), w.node("ada")["notified"], versions_of(w))
    check("setup holds two versions with the mark at the second", before == ("HELD", 11, 2))
    check("failure inside the retire rolls back the consumed mark", failed and after == before)
    w.round()
    check("next round consumes and retires", w.phase() in ("IDLE", "HELD") and versions_of(w) <= 1)
    tidy(w)

    w = fresh("GONE with nothing unread: the floor copy and the retire are saved together")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.server.lost.add("update")
    w.round()
    w.server.user_delete(T)
    w.round()
    w.read_all("ada")
    before = (w.phase(), w.node("ada")["notified"], w.node("ada")["gone_floor"], versions_of(w))
    failed = round_failing_in_retire(w)
    after = (w.phase(), w.node("ada")["notified"], w.node("ada")["gone_floor"], versions_of(w))
    check("setup reaches GONE with a floor above the mark", before[0] == "GONE" and before[2] == 11 and before[1] == 10)
    check("failure inside the retire rolls back the floor copy", failed and after == before)
    w.round()
    check("next round retires to IDLE at the floor", w.phase() == "IDLE" and w.node("ada")["notified"] == 11)
    tidy(w)


def test_late_turn():
    w = fresh("late turn after GONE: stays GONE until found, then by tag")
    w.mail("ada", 1, 10)
    w.round()
    item = w.server.queues[T].pop(0)
    for _ in range(11):
        w.round()
    check("ten rounds with no turn add nothing", not w.ours())
    events = w.db.execute("SELECT count(*) FROM codex_thread_events WHERE kind='GONE'").fetchone()[0]
    check("GONE noted once", events == 1)
    w.server.clock += 10
    w.server.turns[T] = [{"started_at": w.server.clock, "user_messages": [
        {"client_id": item["cid"], "text": item["text"]}]}]
    w.round()
    check("turn found later retires to IDLE", w.phase() == "IDLE")
    tidy(w)


def test_external_edit():
    w = fresh("edited outside: highest version high, noted")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.round()
    w.server.consume(T, text="something else\n[tabc 1.2]")
    w.round()
    check("edited text counts as notified up to the top version", w.node("ada")["notified"] == 11)
    check("edit noted", w.db.execute("SELECT count(*) FROM codex_thread_events WHERE kind='EDITED_OUTSIDE'").fetchone()[0] == 1)
    check("no re-add", not w.ours())
    tidy(w)


def test_tag_lookalike_body():
    w = fresh("a body line shaped like a tag still confirms")
    w.mail("ada", 1, 10, sender="[tabc 1.2]")
    w.round()
    w.server.consume(T)
    w.round()
    check("our own text consumed confirms normally", w.node("ada")["notified"] == 10 and not w.db.execute(
        "SELECT count(*) FROM codex_thread_events WHERE kind='EDITED_OUTSIDE'").fetchone()[0])
    tidy(w)


def test_off_and_on():
    w = fresh("off removes the node; on again re-notifies the same unread once")
    w.mail("ada", 1, 10)
    w.round()
    w.routes["ada"] = (T, False)
    w.round()
    check("auto_enter off deletes the only node's item", not w.ours())
    w.routes["ada"] = (T, True)
    w.round()
    check("on again with the same unread adds one", len(w.ours()) == 1)
    w.round()
    check("still one", len(w.ours()) == 1)
    tidy(w)

    w = fresh("snooze then wake")
    w.mail("ada", 1, 10)
    w.round()
    w.snoozed.add("ada")
    w.round()
    check("snoozed node leaves the item", not w.ours())
    w.snoozed.discard("ada")
    w.round()
    check("snooze end re-notifies once", len(w.ours()) == 1)
    tidy(w)


def test_off_then_user_delete():
    w = fresh("off, on, then user deletes: same unread not re-added")
    w.routes["ben"] = (T, True)
    w.mail("ada", 1, 10)
    w.mail("ben", 1, 20)
    w.round()
    w.routes["ada"] = (T, False)
    w.round()
    check("ada dropped from the item", "ada" not in w.text())
    w.routes["ada"] = (T, True)
    w.round()
    check("on again puts ada back", "ada" in w.text())
    w.server.user_delete(T)
    w.round()
    w.round()
    check("user delete is not undone", not w.ours())
    tidy(w)


def test_off_lost_reply_then_consumed():
    w = fresh("off update reply lost, earlier version consumed")
    w.routes["ben"] = (T, True)
    w.mail("ada", 1, 10)
    w.mail("ben", 1, 20)
    w.round()
    w.routes["ada"] = (T, False)
    w.server.lost.add("update")
    w.server.after_update = lambda: w.server.consume(T)
    w.round()
    w.round()
    check("ada keeps the consumed version high", w.node("ada")["notified"] == 10)
    w.routes["ada"] = (T, True)
    w.round()
    check("on again re-notifies ada once", len(w.ours()) == 1 and "ada" in w.text())
    tidy(w)


def test_two_nodes_one_new():
    w = fresh("two nodes, only one has new mail")
    w.routes["ben"] = (T, True)
    w.mail("ada", 1, 10)
    w.mail("ben", 1, 20)
    w.round()
    w.server.consume(T)
    w.round()
    w.mail("ben", 2, 21)
    w.round()
    check("only ben's new letter adds", len(w.ours()) == 1)
    check("ada has no new letter: notified unchanged", w.node("ada")["notified"] == 10)
    tidy(w)


def test_route_moves():
    w = fresh("route moves to another thread")
    w.mail("ada", 1, 10)
    w.round()
    w.routes["ada"] = (T2, True)
    w.round()
    check("old thread item deleted", not w.ours(T))
    check("new thread gets one", len(w.ours(T2)) == 1)
    tidy(w)

    w = fresh("last route revoked")
    w.mail("ada", 1, 10)
    w.round()
    del w.routes["ada"]
    w.round()
    check("old thread item deleted after revoke", not w.ours(T) and w.phase() == "IDLE")
    tidy(w)


def test_add_lost():
    w = fresh("add reply lost: recovered by client id; mail in between not counted")
    w.mail("ada", 1, 10)
    w.server.lost.add("add")
    w.round()
    check("lost add leaves ADD_INTENT", w.phase() == "ADD_INTENT")
    w.mail("ada", 2, 11)
    w.round()
    check("recovered to HELD", w.phase() == "HELD")
    check("notified is the intent high, not the newer one", w.node("ada")["notified"] == 10)
    w.round()
    check("the newer letter then updates the item", len(w.ours()) == 1 and "2 unread" in w.text())
    tidy(w)

    w = fresh("add intent with no queued item: UNKNOWN, operator resolve")
    w.mail("ada", 1, 10)
    w.server.lost.add("add")
    w.round()
    w.server.queues[T] = []
    w.round()
    check("missing add goes UNKNOWN", w.phase() == "UNKNOWN")
    w.round()
    check("UNKNOWN stays without adding", w.phase() == "UNKNOWN" and not w.ours())
    client = FakeClient(w.server)
    try:
        cc.resolve_unknown(w.db, T, client, "HOME-OTHER", w.owner_dir)
        check("resolve refused from another home", False)
    except ValueError:
        check("resolve refused from another home", True)
    check("resolve without confirm stays UNKNOWN",
          cc.resolve_unknown(w.db, T, client, w.home, w.owner_dir) == "UNKNOWN")
    check("resolve with confirm goes IDLE",
          cc.resolve_unknown(w.db, T, client, w.home, w.owner_dir, confirm_idle=True) == "IDLE")
    tidy(w)

    w = fresh("UNKNOWN, then the add shows up in the queue: resolve holds it")
    w.mail("ada", 1, 10)
    w.server.lost.add("add")
    w.round()
    item = w.server.queues[T].pop()
    w.round()
    w.server.queues[T].append(item)
    check("resolve finds the add and holds it",
          cc.resolve_unknown(w.db, T, FakeClient(w.server), w.home, w.owner_dir) == "HELD"
          and w.node("ada")["notified"] == 10)
    tidy(w)


def test_update_lost_then_read():
    w = fresh("update reply lost, then all read and off, restart: delete, no empty update")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.server.lost.add("update")
    w.round()
    check("UPDATE_INTENT held", w.phase() == "UPDATE_INTENT")
    w.read_all("ada")
    before = len(w.server.calls)
    w.round()
    check("recovery deletes instead of updating to empty", not w.ours() and w.phase() == "IDLE")
    check("no update sent in the recovery round", "update" not in w.server.calls[before:])
    tidy(w)


def test_failures_pause():
    w = fresh("lookup and server failures change nothing")
    w.mail("ada", 1, 10)
    w.sender_fail.add("ada")
    out = w.round()
    check("sender lookup failure pauses the thread", out[T].startswith("paused") and not w.ours())
    w.sender_fail.clear()
    w.server.down = True
    w.round()
    check("server down changes nothing", not w.ours())
    w.server.down = False
    w.round()
    w.server.lost.add("list")
    w.mail("ada", 2, 11)
    w.round()
    check("list failure keeps HELD", w.phase() == "HELD" and "1 unread" in w.text())
    tidy(w)


def test_shadow():
    w = fresh("SHADOW mode: only broadcasts", mode="SHADOW")
    w.mail("ada", 1, 10)
    w.round()
    check("plain mail adds nothing in SHADOW", not w.ours())
    w.mail("ada", 2, 11, bc=True)
    w.round()
    check("broadcast adds one in SHADOW", len(w.ours()) == 1)
    tidy(w)


def test_owner():
    tmp = tempfile.mkdtemp(prefix="coalesce-owner-")
    home_a, home_b = os.path.join(tmp, "home-a"), os.path.join(tmp, "home-b")
    os.makedirs(home_a)
    os.makedirs(home_b)
    a = World(tmp, home=home_a)
    b = World(tmp, home=home_b)
    b.server = a.server
    for w in (a, b):
        w.routes["ada"] = (T, True)
        w.mail("ada", 1, 10)
    print("\ntwo homes, one thread")
    a.round()
    out = b.round()
    check("second home skips the thread", out[T] == "not-owner" and len(a.ours()) == 1)
    for label, call in (("release refused while HELD", lambda: cc.release_owner(a.db, T, a.owner_dir, home_a)),
                        ("release refused from another home", lambda: cc.release_owner(b.db, T, a.owner_dir, home_b)),
                        ("take refused while the owner home exists",
                         lambda: cc.take_orphan(T, a.owner_dir, home_b, confirmed=True))):
        try:
            call()
            check(label, False)
        except ValueError:
            check(label, True)
    a.read_all("ada")
    a.round()
    cc.release_owner(a.db, T, a.owner_dir, home_a)
    check("release allowed when IDLE", cc.owner_of(T, a.owner_dir) is None)
    b.round()
    check("the other home claims it next round", cc.owner_of(T, a.owner_dir) == home_b)
    print("\nowner home gone")
    shutil.rmtree(home_b)
    try:
        cc.take_orphan(T, a.owner_dir, home_a)
        check("take without confirmation refused", False)
    except ValueError:
        check("take without confirmation refused", True)
    check("take with confirmation returns the old owner",
          cc.take_orphan(T, a.owner_dir, home_a, confirmed=True) == home_b
          and cc.owner_of(T, a.owner_dir) == home_a)
    a.db.close()
    b.db.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_owner_thread_id_checked():
    tmp = tempfile.mkdtemp(prefix="coalesce-owner-id-")
    owners = os.path.join(tmp, "owners")
    os.makedirs(owners)
    outside = os.path.join(tmp, "outside")
    with open(outside, "w", encoding="utf-8") as f:
        f.write("/not/an/owner\n")
    db = cc.connect(os.path.join(tmp, "r.db"))
    print("\nthread ids are checked before they name an owner file")
    for label, call in (("owner_of", lambda: cc.owner_of("../outside", owners)),
                        ("claim_owner", lambda: cc.claim_owner("../outside", tmp, owners)),
                        ("take_orphan", lambda: cc.take_orphan("../outside", owners, tmp, confirmed=True)),
                        ("release_owner", lambda: cc.release_owner(db, "../outside", owners, tmp)),
                        ("resolve_unknown", lambda: cc.resolve_unknown(db, "../outside", None, tmp, owners))):
        try:
            call()
            check(f"{label} refuses a path-like id", False)
        except ValueError as e:
            check(f"{label} refuses a path-like id", "/not/an/owner" not in str(e))
    with open(outside, encoding="utf-8") as f:
        check("file outside the owner folder is unchanged", f.read() == "/not/an/owner\n")
    db.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_owner_recheck_in_intent():
    w = fresh("owner record changes between claim and intent: no intent written")
    w.mail("ada", 1, 10)
    rec = cc.Reconciler(w.db, w.snap(), lambda: FakeClient(w.server), w.home, w.owner_dir, lambda t: set())
    cc.claim_owner(T, w.home, w.owner_dir)
    real = rec._owned

    def swap(th):
        with open(os.path.join(w.owner_dir, T), "w") as f:
            f.write("HOME-OTHER")
        real(th)
    rec._owned = swap
    out = rec.run()
    check("round reports not-owner", out[T] == "not-owner")
    check("no item and no intent written", not w.ours() and w.phase() in ("NEW", "IDLE"))
    tidy(w)


def test_legacy():
    w = fresh("0.2.10 items: one adopted, extras deleted, unmatched ignored")
    w.rung["ada"] = 9
    w.server.queues[T] = [
        {"id": "old-1", "cid": "cli-1", "text": "[dm] 1 unread"},
        {"id": "old-2", "cid": "cli-2", "text": "[dm] 2 unread"},
        {"id": "user-1", "cid": "user-x", "text": "user typed"},
    ]
    w.receipts[T] = {"old-1", "old-2"}
    w.mail("ada", 2, 9)
    w.round()
    check("two legacy items: LEGACY", w.phase() == "LEGACY")
    w.round()
    w.round()
    left = [i["id"] for i in w.server.queues[T]]
    check("latest legacy item kept, user input untouched", left == ["old-2", "user-1"] and w.phase() == "HELD")
    check("notified starts from the 0.2.10 ledger", w.node("ada")["notified"] == 9)
    tidy(w)


def events(w, kind, thread=T):
    return w.db.execute("SELECT COUNT(*) FROM codex_thread_events WHERE thread_id=? AND kind=?",
                        (thread, kind)).fetchone()[0]


def test_refused_add():
    w = fresh("server refuses add once: the same body waits; new mail or the retry time adds")
    w.mail("ada", 1, 10)
    w.server.refuse.add("add")
    out = w.round()
    check("refused add returns to IDLE", out[T] == "refused" and w.phase() == "IDLE" and not w.ours())
    calls = len(w.server.calls)
    for _ in range(5):
        w.round()
    check("same body is not sent again before the retry time", len(w.server.calls) == calls and not w.ours())
    w.mail("ada", 2, 11)
    w.round()
    check("new mail changes the body and adds", len(w.ours()) == 1 and w.phase() == "HELD")
    tidy(w)

    w = fresh("server refuses add every time: one event, one call per retry time")
    w.mail("ada", 1, 10)
    w.server.refuse_always.add("add")
    for _ in range(100):
        w.round()
    check("100 rounds: one add call and one event",
          w.server.calls.count("add") == 1 and events(w, "ADD_REFUSED") == 1 and w.phase() == "IDLE")
    old = cc.REFUSAL_RETRY_S
    cc.REFUSAL_RETRY_S = 0
    try:
        w.round()
    finally:
        cc.REFUSAL_RETRY_S = old
    check("after the retry time the same body is tried again", w.server.calls.count("add") == 2)
    w.server.refuse_always.clear()
    w.mail("ada", 2, 11)
    w.round()
    check("accepted add clears the refusal", len(w.ours()) == 1 and w.db.execute(
        "SELECT refused_hash FROM codex_threads WHERE thread_id=?", (T,)).fetchone()[0] is None)
    tidy(w)


def test_clear_refusal():
    w = fresh("operator clears a refusal: the next round sends the same body again")
    w.mail("ada", 1, 10)
    w.server.refuse_always.add("add")
    w.round()
    w.server.refuse_always.clear()
    w.round()
    check("before clearing the same body waits", w.server.calls.count("add") == 1 and not w.ours())
    for label, call in (("other home refused", lambda: cc.clear_refusal(w.db, T, w.owner_dir, "HOME-OTHER")),
                        ("malformed id refused", lambda: cc.clear_refusal(w.db, "../x", w.owner_dir, w.home))):
        try:
            call()
            ok = False
        except ValueError:
            ok = True
        check(label, ok)
    cc.clear_refusal(w.db, T, w.owner_dir, w.home)
    w.round()
    check("after clearing the add is sent and accepted", len(w.ours()) == 1 and w.phase() == "HELD"
          and events(w, "REFUSAL_CLEARED") == 1)
    try:
        cc.clear_refusal(w.db, T, w.owner_dir, w.home)
        ok = False
    except ValueError:
        ok = True
    check("clearing with no refusal recorded is refused", ok)
    tidy(w)


def test_refused_delete():
    w = fresh("server refuses delete every time: item kept, one call per retry time")
    w.mail("ada", 1, 10)
    w.round()
    w.read_all("ada")
    w.server.refuse_always.add("delete")
    for _ in range(100):
        out = w.round()
    check("100 rounds: one delete call and one event",
          w.server.calls.count("delete") == 1 and events(w, "DELETE_REFUSED") == 1)
    check("item kept and thread HELD", out[T] == "refused" and w.phase() == "HELD" and len(w.ours()) == 1)
    w.server.refuse_always.clear()
    w.mail("ada", 1, 12)
    w.round()
    check("new mail updates the kept item", len(w.ours()) == 1 and "[tabc 1.2]" in w.text())
    tidy(w)

    w = fresh("delete answers not deleted while the item is queued: item kept, not GONE")
    w.mail("ada", 1, 10)
    w.round()
    w.read_all("ada")
    w.server.keep_on_delete = True
    out = w.round()
    check("item still queued stays HELD", out[T] == "refused" and w.phase() == "HELD" and len(w.ours()) == 1)
    w.server.keep_on_delete = False
    old = cc.REFUSAL_RETRY_S
    cc.REFUSAL_RETRY_S = 0
    try:
        w.round()
    finally:
        cc.REFUSAL_RETRY_S = old
    check("after the retry time the delete goes through", not w.ours() and w.phase() == "IDLE")
    tidy(w)


def test_refusal_same_text_new_mail():
    w = fresh("refused add, all read, then new mail with the same text: added in that round")
    w.mail("ada", 1, 10)
    w.server.refuse.add("add")
    w.round()
    w.read_all("ada")
    w.round()
    w.mail("ada", 1, 11)
    out = w.round()
    check("IDLE: same text with a larger high is added at once",
          out[T] == "queued" and w.server.calls.count("add") == 2 and len(w.ours()) == 1)
    tidy(w)

    w = fresh("refused update, then new mail with the same text: updated in that round")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.server.refuse.add("update")
    w.round()
    w.mail("ada", 2, 12)
    w.round()
    check("HELD: same text with a larger high is updated at once",
          w.server.calls.count("update") == 2 and w.node("ada")["notified"] == 12)
    tidy(w)

    w = fresh("GONE: refused add, then new mail with the same text: added in that round")
    w.mail("ada", 1, 10)
    w.round()
    w.server.user_delete(T)
    w.round()
    w.mail("ada", 2, 11)
    w.server.refuse.add("add")
    w.round()
    adds = w.server.calls.count("add")
    w.round()
    check("GONE: same text and high waits", w.server.calls.count("add") == adds)
    w.mail("ada", 2, 12)
    w.round()
    check("GONE: same text with a larger high is added at once",
          w.server.calls.count("add") == adds + 1 and len(w.ours()) == 1)
    tidy(w)


def test_legacy_delete_refused():
    w = fresh("0.2.10 extra item whose delete is always refused: one call per retry time")
    w.rung["ada"] = 9
    w.server.queues[T] = [
        {"id": "old-1", "cid": "cli-1", "text": "[dm] 1 unread"},
        {"id": "old-2", "cid": "cli-2", "text": "[dm] 2 unread"},
    ]
    w.receipts[T] = {"old-1", "old-2"}
    w.mail("ada", 2, 9)
    w.server.refuse_always.add("delete")
    for _ in range(100):
        w.round()
    check("100 rounds: one delete call and one event",
          w.server.calls.count("delete") == 1 and events(w, "DELETE_REFUSED") == 1 and w.phase() == "LEGACY")
    w.server.refuse_always.clear()
    old = cc.REFUSAL_RETRY_S
    cc.REFUSAL_RETRY_S = 0
    try:
        w.round()
    finally:
        cc.REFUSAL_RETRY_S = old
    w.round()
    check("after the retry time the extra item is deleted and the latest kept",
          [i["id"] for i in w.server.queues[T]] == ["old-2"] and w.phase() == "HELD")
    check("leaving LEGACY clears the refusal", w.db.execute(
        "SELECT refused_hash FROM codex_threads WHERE thread_id=?", (T,)).fetchone()[0] is None)
    tidy(w)


def test_refused_update():
    w = fresh("server refuses update while our item is queued: item kept, delete still runs")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.server.refuse_always.add("update")
    out = w.round()
    check("refused update keeps the item HELD", out[T] == "refused" and w.phase() == "HELD" and len(w.ours()) == 1)
    check("unconfirmed version is dropped", versions_of(w) == 1 and w.node("ada")["notified"] == 10)
    updates = w.server.calls.count("update")
    for _ in range(5):
        w.round()
    check("same body is not sent again", w.server.calls.count("update") == updates and events(w, "UPDATE_REFUSED") == 1)
    w.read_all("ada")
    w.round()
    check("all read: the held item is deleted", not w.ours() and w.phase() == "IDLE")
    tidy(w)

    w = fresh("server refuses update because the item is gone: item-gone path")
    w.mail("ada", 1, 10)
    w.round()
    w.mail("ada", 2, 11)
    w.server.refuse.add("update")
    w.server.before_update = lambda: w.server.user_delete(T)
    lists = w.server.calls.count("list")
    out = w.round()
    check("refused update re-reads the queue", w.server.calls.count("list") == lists + 2)
    check("refused update with the item missing goes GONE", out[T] == "gone" and w.phase() == "GONE")
    tidy(w)


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\n{'FAIL ' + str(len(fails)) if fails else 'PASS'} codex coalesce")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
