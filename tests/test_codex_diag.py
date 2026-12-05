#!/usr/bin/env python3
"""Verify the codex-queue diagnostic log: records, redaction, turn and read boundaries, rotation and write failure."""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from tabus import codex_coalesce as cc, codex_diag, codex_round  # noqa: E402
from tabus.codex_appserver import AppServerConnectFailed, AppServerError  # noqa: E402
from test_codex_coalesce import FakeClient, World, T, T2  # noqa: E402

fails = []
SECRET = "sk-live-SECRET123"


def check(name, condition):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}")
    if not condition:
        fails.append(name)


class SecretClient(FakeClient):
    """Refuses add with a server message that carries a token-like string."""

    def queue_add(self, thread, cid, text):
        if "add" in self.s.refuse:
            self.s.refuse.discard("add")
            self.s.calls.append("add")
            raise AppServerError(-32602, f"bad input near {SECRET} in {text}")
        return super().queue_add(thread, cid, text)


def world(name):
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    w = World(tmp)
    w.routes["ada"] = (T, True)
    w.diag_lines = []
    w.diag = codex_diag.DiagLog(os.path.join(tmp, "logs", "codex-diag.jsonl"), w.diag_lines.append)
    print(f"\n{name}")
    return w


def run(w, client=FakeClient, diag=None):
    rec = cc.Reconciler(w.db, w.snap(), lambda: client(w.server), w.home, w.owner_dir,
                        lambda t: w.receipts.get(t, set()), diag=diag or w.diag, round_id=1)
    return rec.run()


def records(w):
    try:
        with open(w.diag.path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


def raw(w):
    with open(w.diag.path, encoding="utf-8") as f:
        return f.read()


def done(w):
    w.db.close()
    shutil.rmtree(w.tmp, ignore_errors=True)


def test_normal_records():
    w = world("one add: call, phase and round records, no letter text")
    w.mail("ada", 1, 10, sender="zed")
    run(w)
    rs = records(w)
    calls = [r for r in rs if r["event"] == "call"]
    add = [r for r in calls if r["call"] == "add"]
    check("add call recorded ok with our client id",
          len(add) == 1 and add[0]["result"] == "ok" and add[0]["client_msg_id"].startswith(cc.CLIENT_ID_PREFIX))
    check("add record carries the submission id and duration", add[0].get("submission_id") and "ms" in add[0])
    phases = [(r.get("phase_before"), r["phase_after"]) for r in rs if r["event"] == "phase"]
    check("phase records ADD_INTENT then HELD", (cc.IDLE, cc.ADD_INTENT) in phases
          and (cc.ADD_INTENT, cc.HELD) in phases)
    rnd = [r for r in rs if r["event"] == "round"]
    check("round record queued, IDLE side to HELD", rnd and rnd[-1]["outcome"] == "queued"
          and rnd[-1]["phase_after"] == cc.HELD)
    text = raw(w)
    check("no sender name, letter line or tag in the file", "zed" not in text and "unread" not in text
          and cc.TAG_PREFIX not in text)
    done(w)


def test_refusal_text_dropped():
    w = world("refused add with a token in the server message: code and class only")
    w.mail("ada", 1, 10)
    w.server.refuse.add("add")
    run(w, SecretClient)
    rs = records(w)
    refusal = [r for r in rs if r["event"] == "refusal"]
    check("refusal record has the numeric code and class", refusal and refusal[0]["error_code"] == -32602
          and refusal[0]["reason_class"] == codex_diag.REASON_REFUSED and "retry_at" in refusal[0])
    check("server message text is not in the file", SECRET not in raw(w) and "bad input" not in raw(w))
    done(w)


def test_turn_links_by_client_id():
    w = world("a turn with the same text but another client id is not linked")
    w.mail("ada", 1, 10)
    run(w)
    item = w.server.queues[T].pop(0)
    w.server.clock += 10
    w.server.turns[T] = [{"started_at": w.server.clock, "user_messages": [
        {"client_id": "user-typed", "text": item["text"]}]}]
    run(w)
    check("no turn_started for a text match alone", not [r for r in records(w) if r["event"] == "turn_started"])
    done(w)

    w = world("our item consumed: turn_started with server and first-seen times")
    w.mail("ada", 1, 10)
    run(w)
    cid = w.server.queues[T][0]["cid"]
    w.server.consume(T)
    run(w)
    started = [r for r in records(w) if r["event"] == "turn_started"]
    check("one turn_started linked by client id", len(started) == 1 and started[0]["client_msg_id"] == cid)
    check("server start and first-seen kept apart", started[0]["server_started_at"] == w.server.clock
          and started[0]["first_seen_at"].endswith("Z"))
    done(w)


def bus_with(rows):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE deliveries (id INTEGER PRIMARY KEY, recipient_id TEXT, state TEXT)")
    con.executemany("INSERT INTO deliveries VALUES (?, ?, ?)", rows)
    return con


def test_read_boundary():
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    diag = codex_diag.DiagLog(os.path.join(tmp, "d.jsonl"))
    routes = {"ada": (T, True)}
    print("\nunread falls without a read state: snapshot change only; a READ state: read record")
    last = {}
    con = bus_with([(1, "ada", "ACCEPTED"), (2, "ada", "ACCEPTED")])
    codex_round.observe_unread(con, routes, diag, 1, last)
    con.execute("UPDATE deliveries SET state='EXPIRED' WHERE id=1")
    codex_round.observe_unread(con, routes, diag, 2, last)
    rs = codex_diag.read_records(diag.path)
    check("first round writes nothing (no earlier snapshot)", all(r["round"] == 2 for r in rs))
    check("unread fall recorded as unread_snapshot_changed",
          [r["event"] for r in rs] == ["unread_snapshot_changed"] and rs[0]["unread_after"] == 1)
    con.execute("UPDATE deliveries SET state='READ' WHERE id=2")
    codex_round.observe_unread(con, routes, diag, 3, last)
    reads = [r for r in codex_diag.read_records(diag.path) if r["event"] == "read"]
    check("READ state seen: read record with delivery id and observed_at",
          len(reads) == 1 and reads[0]["delivery_id"] == 2 and reads[0]["state"] == "READ"
          and "observed_at" in reads[0])
    shutil.rmtree(tmp, ignore_errors=True)


def test_read_not_moved_to_new_thread():
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    diag = codex_diag.DiagLog(os.path.join(tmp, "d.jsonl"))
    print("\nroute moves to another thread while a letter is read: no record names the new thread")
    last = {}
    con = bus_with([(1, "ada", "ACCEPTED")])
    codex_round.observe_unread(con, {"ada": (T, True)}, diag, 1, last)
    con.execute("UPDATE deliveries SET state='READ' WHERE id=1")
    codex_round.observe_unread(con, {"ada": (T2, True)}, diag, 2, last)
    check("no read or snapshot record after the thread changed", codex_diag.read_records(diag.path) == [])
    con.execute("INSERT INTO deliveries VALUES (2, 'ada', 'ACCEPTED')")
    codex_round.observe_unread(con, {"ada": (T2, True)}, diag, 3, last)
    con.execute("UPDATE deliveries SET state='READ' WHERE id=2")
    codex_round.observe_unread(con, {"ada": (T2, True)}, diag, 4, last)
    reads = [r for r in codex_diag.read_records(diag.path) if r["event"] == "read"]
    check("later reads on the new thread are recorded there", len(reads) == 1 and reads[0]["delivery_id"] == 2
          and reads[0]["thread"] == T2)
    shutil.rmtree(tmp, ignore_errors=True)


def test_since_forms():
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    path = os.path.join(tmp, "d.jsonl")
    print("\n--since: same-second records kept for every precision; malformed text refused")
    diag = codex_diag.DiagLog(path)
    diag.write("call", at=1.25, thread=T, call="list", result="ok")
    diag.write("call", at=0.5, thread=T, call="list", result="ok")
    kept = {form: len(codex_diag.read_records(path, since=form)) for form in (
        "1970-01-01T00:00:01Z", "1970-01-01T00:00:01", "1970-01-01T00:00", "1970-01-01",
        "1970-01-01T00:00:01.250Z", "1970-01-01T00:00:01.251Z", "1970-01-01T00:00:01.25Z",
        "1970-01-01T00:00:01.26")}
    check("same second kept, earlier dropped, millisecond bound exact", kept == {
        "1970-01-01T00:00:01Z": 1, "1970-01-01T00:00:01": 1, "1970-01-01T00:00": 2, "1970-01-01": 2,
        "1970-01-01T00:00:01.250Z": 1, "1970-01-01T00:00:01.251Z": 0, "1970-01-01T00:00:01.25Z": 1,
        "1970-01-01T00:00:01.26": 0})
    bad = []
    for form in ("yesterday", "1970-13-01", "1970-01-01 00:00", "1970-01-01T25:00", ""):
        try:
            codex_diag.read_records(path, since=form)
        except ValueError:
            bad.append(form)
    check("malformed --since refused", len(bad) == 5)
    shutil.rmtree(tmp, ignore_errors=True)


def test_rolled_back_not_written():
    w = world("a transaction that rolls back after a phase change: its records are not written")
    w.mail("ada", 1, 10)
    run(w)
    rec = cc.Reconciler(w.db, w.snap(), lambda: FakeClient(w.server), w.home, w.owner_dir,
                        lambda t: set(), diag=w.diag, round_id=2)
    th = cc.Thread(w.db, T)
    th.on_phase = rec._phase_changed(th)
    try:
        with rec._tx():
            th.set(phase=cc.GONE)
            raise cc.NotOwner(T)
    except cc.NotOwner:
        pass
    with rec._tx():
        th.set(phase=cc.HELD, noted=None)
    rec._end_step(T, cc.HELD, "not-owner", None)
    gone = [r for r in records(w) if r["event"] == "phase" and r["phase_after"] == cc.GONE]
    check("no record for the rolled-back change; thread still HELD", not gone and w.phase() == cc.HELD)
    done(w)


def test_rotation():
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    path = os.path.join(tmp, "logs", "codex-diag.jsonl")
    print("\nrotation: current file plus .1 to .3, nothing older")
    old = codex_diag.DIAG_MAX_BYTES
    codex_diag.DIAG_MAX_BYTES = 400
    try:
        diag = codex_diag.DiagLog(path)
        for n in range(200):
            diag.write("call", thread=T, call="list", result="ok", n=n)
    finally:
        codex_diag.DIAG_MAX_BYTES = old
    names = sorted(os.listdir(os.path.dirname(path)))
    check("files are the current one and .1 .2 .3", names == ["codex-diag.jsonl"] + [
        f"codex-diag.jsonl.{n}" for n in (1, 2, 3)])
    check("each file within the limit", all(os.path.getsize(os.path.join(tmp, "logs", f)) <= 400 for f in names))
    rs = codex_diag.read_records(path)
    check("read_records returns oldest first ending with the last write", rs and rs[-1]["n"] == 199
          and [r["n"] for r in rs] == sorted(r["n"] for r in rs))
    shutil.rmtree(tmp, ignore_errors=True)


class RaisingDiag(codex_diag.DiagLog):
    """A DiagLog whose every write and suppression step raises."""

    def write(self, event, at=None, **fields):
        raise OSError("disk full")

    def suppress(self, thread, reason, round_id=None):
        raise OSError("disk full")


def test_write_failure_isolated():
    for label, make in (("unwritable path", lambda tmp, lines: codex_diag.DiagLog(
            os.path.join(tmp, "blocker", "d.jsonl"), lines.append)),
                        ("write raises", lambda tmp, lines: RaisingDiag(os.path.join(tmp, "x"), lines.append))):
        w = world(f"diag write fails ({label}): notifications unchanged")
        open(os.path.join(w.tmp, "blocker"), "w").close()
        lines = []
        diag = make(w.tmp, lines)
        w.mail("ada", 1, 10)
        out1 = run(w, diag=diag)
        out2 = run(w, diag=diag)
        check("one add, item held, second round quiet", out1 == {T: "queued"} and out2 == {T: "held"}
              and w.server.calls.count("add") == 1 and w.phase() == cc.HELD and len(w.ours()) == 1)
        if label == "unwritable path":
            check("failures counted, first failure logged once", diag.failures > 1 and len(lines) == 1)
        done(w)


class BrokenRecords(cc.Reconciler):
    """A Reconciler whose record building raises in the steps named in broken."""

    broken = ()

    def _rec(self, event, thread, **fields):
        if event in self.broken:
            raise ValueError("record build failed")
        return super()._rec(event, thread, **fields)


def test_record_build_failure_isolated():
    for broken in (("phase",), ("call",), ("phase", "call", "refusal", "turn_started")):
        w = world(f"record building raises for {'/'.join(broken)}: both threads notified once")
        w.routes["ben"] = (T2, True)
        w.mail("ada", 1, 10)
        w.mail("ben", 1, 11)
        BrokenRecords.broken = broken
        outs = []
        for n in (1, 2):
            rec = BrokenRecords(w.db, w.snap(), lambda: FakeClient(w.server), w.home, w.owner_dir,
                                lambda t: w.receipts.get(t, set()), diag=w.diag, round_id=n)
            outs.append(rec.run())
        check("one add per thread, both handled in the same round, both held",
              outs[0] == {T: "queued", T2: "queued"} and outs[1] == {T: "held", T2: "held"}
              and w.server.calls.count("add") == 2 and w.phase(T) == cc.HELD and w.phase(T2) == cc.HELD
              and len(w.ours(T)) == 1 and len(w.ours(T2)) == 1)
        check("failures counted, log lines carry the exception type only", w.diag.failures > 1
              and any("ValueError" in x for x in w.diag_lines)
              and not any("record build failed" in x for x in w.diag_lines))
        done(w)
    BrokenRecords.broken = ()


def test_item_read_failure_isolated():
    w = world("reading item fields for a record raises: notification unchanged")
    w.mail("ada", 1, 10)
    real = cc._item_fields

    def broken(row):
        raise KeyError("item fields")
    cc._item_fields = broken
    try:
        out1, out2 = run(w), run(w)
    finally:
        cc._item_fields = real
    check("one add, held, second round quiet, failures counted", out1 == {T: "queued"} and out2 == {T: "held"}
          and w.server.calls.count("add") == 1 and w.phase() == cc.HELD and w.diag.failures > 1)
    done(w)


def test_phase_before_failure_skips_phase_record():
    w = world("phase before-read fails: no phase record with an empty before, notification unchanged")
    w.mail("ada", 1, 10)
    real = cc._PhaseWatch.before
    cc._PhaseWatch.before = lambda self: self._rec._guard(lambda: 1 / 0)
    try:
        out = run(w)
    finally:
        cc._PhaseWatch.before = real
    phases = [r for r in records(w) if r["event"] == "phase" and r.get("phase_before") is None
              and r["phase_after"] != cc.NEW]
    check("queued, held, no phase line without a before, failures counted", out == {T: "queued"}
          and w.phase() == cc.HELD and not phases and w.diag.failures > 0)
    done(w)


def test_refusal_event_detail_has_no_server_text():
    w = world("refusal event detail: class and code only")
    w.mail("ada", 1, 10)
    w.server.refuse.add("add")
    run(w, SecretClient)
    details = [r[0] for r in w.db.execute("SELECT detail FROM codex_thread_events")]
    check("event detail holds refused -32602 and no server text",
          any("refused -32602" in d for d in details) and not any(SECRET in d or "bad input" in d for d in details))
    done(w)


def test_suppression_run():
    w = world("held back by a refusal for several rounds: one line, then an end line with the count")
    w.mail("ada", 1, 10)
    w.server.refuse.add("add")
    run(w)
    for _ in range(4):
        run(w)
    sup = [r for r in records(w) if r["event"] == "suppressed"]
    check("one suppressed line, reason refusal_hold", len(sup) == 1 and sup[0]["reason"] == "refusal_hold")
    w.mail("ada", 2, 11)
    run(w)
    end = [r for r in records(w) if r["event"] == "suppressed_end"]
    check("end line counts the held rounds", len(end) == 1 and end[0]["count"] == 4)
    done(w)


def rounds(w, event="round"):
    return [r for r in records(w) if r["event"] == event]


def test_idle_rounds_suppressed():
    w = world("idle rounds after the item is gone: no round line each round, one suppressed line")
    w.mail("ada", 1, 10)
    run(w)
    w.server.consume(T)
    w.read_all("ada")
    for _ in range(12):
        run(w)
    written = len(rounds(w))
    for _ in range(10):
        run(w)
    check("ten more idle rounds add no round line", len(rounds(w)) == written)
    sup = [r for r in rounds(w, "suppressed") if r["reason"] == "no_mail"]
    check("one no_mail suppressed line for the idle run", len(sup) == 1)
    w.mail("ada", 2, 11)
    run(w)
    end = rounds(w, "suppressed_end")
    check("new mail ends the run with its count", end and end[-1]["count"] >= 10)
    done(w)


def test_unknown_and_unreachable_suppressed():
    w = world("UNKNOWN waiting for resolve: one suppressed line, not a round line each round")
    w.mail("ada", 1, 10)
    run(w)
    w.db.execute("UPDATE codex_threads SET phase=? WHERE thread_id=?", (cc.UNKNOWN, T))
    w.db.commit()
    for _ in range(5):
        run(w)
    check("one round line at most, one unknown_wait line", len([r for r in rounds(w) if r["outcome"] == "unknown"]) <= 1
          and len([r for r in rounds(w, "suppressed") if r["reason"] == "unknown_wait"]) == 1)
    done(w)

    w = world("sender lookup fails every round: one paused line, no round line each round")
    w.mail("ada", 1, 10)
    w.sender_fail.add("ada")
    outs = [run(w) for _ in range(5)]
    check("outcome paused; one paused line; no round line", all(o[T].startswith("paused") for o in outs)
          and len([r for r in rounds(w, "suppressed") if r["reason"] == "paused"]) == 1 and not rounds(w))
    done(w)

    w = world("app-server unreachable every round: one suppressed line with the reason class")

    class Down(FakeClient):
        def __enter__(self):
            raise AppServerConnectFailed("no socket")
    w.mail("ada", 1, 10)
    outs = [run(w, Down) for _ in range(5)]
    sup = [r for r in rounds(w, "suppressed") if r["reason"] == "unavailable_connect_failed"]
    check("outcome stays unavailable; one suppressed line; no round line",
          all(o[T].startswith("unavailable") for o in outs) and len(sup) == 1 and not rounds(w))
    done(w)


def test_lost_reply_rounds_kept():
    for method in ("add", "update", "delete"):
        w = world(f"{method} reply lost after the server took it: call error and round kept, no diag failure")
        w.mail("ada", 1, 10)
        if method != "add":
            run(w)
            if method == "update":
                w.mail("ada", 2, 11)
            else:
                w.read_all("ada")
        w.server.lost.add(method)
        before = len(records(w))
        out = run(w)
        new = records(w)[before:]
        err = [r for r in new if r["event"] == "call" and r.get("call") == method and r["result"] == "error"]
        rnd = [r for r in new if r["event"] == "round" and r["outcome"] == "unavailable"]
        check(f"{method}: unavailable, one error call and one round line, failures 0",
              out[T].startswith("unavailable") and len(err) == 1 and len(rnd) == 1 and w.diag.failures == 0)
        run(w)
        check(f"{method}: next round settles with one item at most", len(w.ours()) <= 1
              and w.server.calls.count("add") == 1)
        done(w)


def test_health_errors_visible():
    from argparse import ArgumentTypeError

    from tabus import admin
    print("\nhealth store and read failures are visible; negative counts refused")
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    diag = codex_diag.DiagLog(os.path.join(tmp, "d.jsonl"))
    diag.failures = 1
    db = sqlite3.connect(os.path.join(tmp, "r.db"))
    db.close()
    codex_diag.save_health(db, diag)
    check("failed health store is counted", diag.failures == 2)
    db = sqlite3.connect(os.path.join(tmp, "r2.db"))
    check("no health table yet reads as zero", codex_diag.load_health(db) == (0, None))
    db.execute("CREATE TABLE codex_diag_health (id INTEGER)")
    check("unreadable health reads as unknown", codex_diag.load_health(db) == (None, None))
    db.close()
    refused = []
    for text in ("-1", "x", "0", "7"):
        try:
            admin._count(text)
        except ArgumentTypeError:
            refused.append(text)
    check("--limit and --events refuse negative and non-numbers", refused == ["-1", "x"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_outcome_text_has_no_server_text():
    """Server messages carry a token-like string; the outcome text and the doorbell log line hold neither."""
    from tabus import doorbell

    class ListRefused(FakeClient):
        def queue_list(self, thread):
            raise AppServerError(-32602, f"bad thread near {SECRET}")

    class Down(FakeClient):
        def __enter__(self):
            raise AppServerConnectFailed(f"no socket near {SECRET}")

    for client, want in ((ListRefused, "refused: refused -32602"), (Down, "unavailable: connect_failed")):
        w = world(f"{client.__name__}: outcome is the word, the reason class and the code only")
        w.mail("ada", 1, 10)
        out = run(w, client)
        check(f"{client.__name__}: outcome {want!r}", out.get(T) == want)
        buf = io.StringIO()
        real, doorbell.codex_round.run_round = doorbell.codex_round.run_round, lambda *a, **k: ({"ada"}, out)
        try:
            with redirect_stdout(buf):
                doorbell._codex_round("LIVE", {})
        finally:
            doorbell.codex_round.run_round = real
        lines = buf.getvalue().splitlines()
        check(f"{client.__name__}: doorbell line printed without server text",
              any(want in line for line in lines) and not any(SECRET in line or "near" in line for line in lines))
        done(w)


def test_status_and_show():
    from argparse import Namespace
    import io
    from contextlib import redirect_stdout

    from tabus import admin
    tmp = tempfile.mkdtemp(prefix="codex-diag-")
    os.environ["TABC_HOME"] = tmp
    print("\ntabm codex-diag prints records; a bad thread id is refused")
    try:
        diag = codex_diag.DiagLog(codex_round.diag_path())
        diag.write("call", thread=T, call="list", result="ok")
        diag.write("call", thread="01a23873-b3c9-7532-8e63-000000000000", call="list", result="ok")
        buf = io.StringIO()
        with redirect_stdout(buf):
            admin.codex_diag_show(Namespace(thread=T, since=None, limit=0))
        out = buf.getvalue().splitlines()
        check("one line for the thread", len(out) == 1 and T in out[0] and "call=list" in out[0])
        try:
            admin.codex_diag_show(Namespace(thread="../x", since=None, limit=0))
            refused = False
        except SystemExit:
            refused = True
        check("malformed thread id refused", refused)
        try:
            admin.codex_diag_show(Namespace(thread=None, since="yesterday", limit=0))
            refused = False
        except SystemExit:
            refused = True
        check("malformed --since refused by the command", refused)
    finally:
        os.environ.pop("TABC_HOME", None)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\n{'FAIL ' + str(len(fails)) if fails else 'PASS'} codex diag")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
