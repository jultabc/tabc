#!/usr/bin/env python3
"""tabc wait with the wake marker: the Python side in one process, then real tabd and wait processes.

Contract:
- tabd answers a signed GET /status?lean=1 from a loopback client with {boot, seq, unread}, freshly counted, and writes the marker file.
- Default `tabc wait` against such a tabd becomes the packaged shell wait (same PID); anything else keeps the Python wait unchanged.
- The Python wait takes its base from that one answer, hands it back and forth with wake.decide, and ends with exit 1 within
  LEAN_EXIT_DEADLINE_SEC of the marker stopping (no server call at all when the time is already used up or the clock moved back).
- Every home, ledger and key directory is a temp directory made by this run; only processes started here are signalled.
"""

import atexit
import contextlib
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server_harness  # noqa: E402

WORK = tempfile.mkdtemp(prefix="wait_lean_")
atexit.register(shutil.rmtree, WORK, True)
HOME = os.path.join(WORK, "home")
os.environ["TABC_HOME"] = HOME
os.environ["TABC_DB"] = os.path.join(WORK, "unused.db")
os.environ["TABC_BUS_URL"] = "http://127.0.0.1:9"
sys.path.insert(0, ROOT)
from tabus import cli, nodekey, wake, wake_marker  # noqa: E402

FAILS = []
CHILDREN = []


def check(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


def cleanup_children():
    for proc in CHILDREN:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


atexit.register(cleanup_children)


# ── the Python side, in this process ──────────────────────────────────────────


class Exec(Exception):
    """Raised by the replaced _exec_lean_wait in place of becoming the shell."""


def answer(unread, boot="b1", seq=7, lean=True):
    """A /status answer shaped like tabd's, with or without the lean field."""
    out = {"by_state": {"ACCEPTED": unread, "CLAIMED": 0, "INJECTED": 0}, "ring": f"[dm] {unread} unread · from: gus" if unread else None}
    if lean:
        out["lean"] = {"boot": boot, "seq": seq, "unread": unread}
    return out


def ok(unread, **kw):
    r = answer(unread, **kw)
    return ("ok", r, wake.unopened_count(r))


FAIL = ("failed", "no answer (URLError)", None)


def run_wait(results, **kw):
    """Query results in order -> (exit code or "exec", printed lines, queries [lean flag each], exec calls, sleeps)."""
    seq = list(results)
    queries, execs, sleeps = [], [], []

    def fake_query(node, lean=None):
        queries.append(lean)
        if not seq:
            raise KeyboardInterrupt
        return seq.pop(0)

    def fake_exec(node, boot, s, base):
        execs.append((boot, s, base))
        raise Exec

    args = SimpleNamespace(node="erin", every=wake.EVERY_DEFAULT, follow=False, wake_on_existing=False, max_failures=wake.FAILURES_DEFAULT)
    args.__dict__.update(kw)
    saved = cli._status_query, cli._exec_lean_wait, cli.time.sleep, cli._node_key_path
    cli._status_query, cli._exec_lean_wait = fake_query, fake_exec
    cli.time.sleep = lambda s: sleeps.append(s)
    cli._node_key_path = lambda nk, n: __file__
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            try:
                cli.fn_wait(args)
                code = 0
            except SystemExit as e:
                code = e.code
            except Exec:
                code = "exec"
    finally:
        cli._status_query, cli._exec_lean_wait, cli.time.sleep, cli._node_key_path = saved
    return code, out.getvalue().splitlines(), queries, execs, sleeps


check("constants: the plain wait keeps 40 s, 10 s and 5 failures", cli.HTTP_TIMEOUT_SEC == 40 and wake.EVERY_DEFAULT == 10.0 and wake.FAILURES_DEFAULT == 5)

# 9. the first signed /status carries lean=1; no earlier query; the base and seq0 come from that one answer
code, lines, queries, execs, _ = run_wait([ok(1, boot="bb", seq=12)])
check("9: one query before the shell, asked with lean; base 1, boot and seq from that answer", code == "exec" and queries == [True] and execs == [("bb", 12, 1)], f"{code} {queries} {execs}")
code, lines, queries, execs, _ = run_wait([ok(0, boot="bb", seq=3), ok(0)])
check("9: nothing waiting -> base 0 handed to the shell, no wake line", code == "exec" and execs == [("bb", 3, 0)] and lines == [], f"{code} {execs} {lines}")
code, lines, queries, execs, _ = run_wait([ok(2, seq=5)], wake_on_existing=True)
check("9: --wake-on-existing judges that same answer's lean.unread and wakes without the shell", code == 0 and lines == ["[dm] 2 unread · from: gus"] and execs == [] and queries == [True], f"{code} {lines}")
code, lines, queries, execs, _ = run_wait([ok(0)], wake_on_existing=True)
check("9: --wake-on-existing with nothing waiting goes on to the shell", code == "exec" and execs == [("b1", 7, 0)])
mixed = answer(0)
mixed["by_state"]["ACCEPTED"] = 5
code, lines, queries, execs, _ = run_wait([("ok", mixed, 5)])
check("first answer: when by_state and lean.unread differ, lean.unread is the base", code == "exec" and execs == [("b1", 7, 0)], f"{execs}")

# 5. old tabd, remote client: no lean field -> the plain Python wait, no more lean queries
code, lines, queries, execs, sleeps = run_wait([ok(0, lean=False), ok(0, lean=False), ok(1, lean=False)])
check("5: no lean field -> plain Python wait, the next queries are plain, wakes on a rise", code == 0 and queries == [True, None, None] and execs == [] and sleeps == [wake.EVERY_DEFAULT, wake.EVERY_DEFAULT] and lines == ["[dm] 1 unread · from: gus"], f"{code} {queries} {sleeps} {lines}")
code, lines, queries, execs, _ = run_wait([ok(0, lean=False)], wake_on_existing=True)
check("5: no lean field, nothing waiting -> keeps waiting like today", code == 130 and execs == [])
bad = answer(1)
bad["lean"]["seq"] = True
code, lines, queries, execs, _ = run_wait([("ok", bad, 1)])
check("5: a malformed lean field is the same as none", code == 130 and execs == [] and queries == [True, None])

# 17-ish. options that keep the Python wait
for label, kw in (("--every other than the default", {"every": 3.0}), ("--max-failures other than the default", {"max_failures": 2}), ("--follow", {"follow": True})):
    code, lines, queries, execs, _ = run_wait([ok(0)], **kw)
    check(f"options: {label} -> plain queries only, never the shell", queries and all(q is None for q in queries) and execs == [], f"{queries} {execs}")

# 22. the plain wait's failure rule is unchanged: 5 failures, 10 s apart, same stop line
code, lines, queries, execs, sleeps = run_wait([FAIL] * 5)
check("22: five failures in a row -> exit 1 with the existing line", code == 1 and len(queries) == 5 and "wait stopped: /status failed 5 times in a row (no answer (URLError)) — do not assume the inbox is clear" in lines[-1], f"{code} {len(queries)} {lines}")
check("22: the gap between failed queries is 10 s each (lean asked each time until one answer arrives)", sleeps == [10.0] * 4 and queries == [True] * 5, f"{sleeps} {queries}")
code, lines, queries, execs, sleeps = run_wait([FAIL, ok(0, lean=False), FAIL, ok(0, lean=False)])
check("22: a failed first query keeps asking for lean until an answer comes", queries == [True, True, None, None, None], f"{queries}")
seen = []
saved_urlopen = cli.urllib.request.urlopen


def fake_urlopen(req, data=None, timeout=None):
    seen.append(timeout)
    raise urllib.error.URLError("x")


cli.urllib.request.urlopen = fake_urlopen
try:
    nodekey.public_key_b58(nodekey.key_path("erin"))
    try:
        cli.call("GET", "/status?node=erin", node="erin")
    except urllib.error.URLError:
        pass
finally:
    cli.urllib.request.urlopen = saved_urlopen
check("22: one HTTP request waits 40 s", seen == [40], seen)

# 7 / 11. the hand-back: wake.decide on the carried base and the new answer
code, lines, queries, execs, _ = run_wait([ok(2, boot="nb", seq=40)], resume_base=2)
check("7: recheck, no mail in between -> base kept, new boot and seq go to the shell", code == "exec" and execs == [("nb", 40, 2)] and lines == [], f"{code} {execs}")
code, lines, queries, execs, _ = run_wait([ok(3, boot="nb", seq=40)], resume_base=2)
check("7: recheck, one mail in between -> wakes", code == 0 and lines == ["[dm] 3 unread · from: gus"] and execs == [], f"{code} {lines}")
code, lines, queries, execs, _ = run_wait([ok(1, boot="nb", seq=40)], resume_base=2)
check("11: base 2, recheck answer 1 -> the base follows down to 1 (not woken)", code == "exec" and execs == [("nb", 40, 1)] and lines == [], f"{code} {execs}")
check("11: then a sample of 2 above the base 1 wakes (the same rule in the shell is in the table test)", wake.decide(1, 2) == (True, 2))
code, lines, queries, execs, _ = run_wait([ok(3, seq=2)], resume_base=3, wake_on_existing=True)
check("7: --wake-on-existing is not applied on a recheck", code == "exec" and execs == [("b1", 2, 3)] and lines == [], f"{code} {execs}")
code, lines, queries, execs, _ = run_wait([FAIL, ok(0, boot="nb", seq=3)], resume_base=1)
check("7: a failed recheck query follows the plain failure rule and keeps the carried base", code == "exec" and queries == [True, True] and execs == [("nb", 3, 0)])

# 24 / 25 / 29. the hand-back from a stalled marker that is already past the deadline: no server call
D = wake_marker.LEAN_EXIT_DEADLINE_SEC
for label, kw in (("elapsed = deadline + 1", {"stale_wall": D + 1, "stale_checks": 5}), ("elapsed = deadline", {"stale_wall": D, "stale_checks": 5}),
                  ("a very large wall delta (clock moved forward)", {"stale_wall": 10**6, "stale_checks": 5}),
                  ("clock flag set, small delta", {"stale_wall": 3, "stale_checks": 5, "clock_unreliable": True}),
                  ("clock flag set, negative delta", {"stale_wall": -50, "stale_checks": 5, "clock_unreliable": True})):
    code, lines, queries, execs, _ = run_wait([ok(0)], resume_base=0, **kw)
    check(f"24/25/29: {label} -> exit 1, zero server calls, the existing stop line", code == 1 and queries == [] and lines and lines[-1].startswith("wait stopped: ") and lines[-1].endswith("do not assume the inbox is clear"), f"{code} {queries} {lines}")
code, lines, queries, execs, _ = run_wait([ok(0, boot="nb", seq=9)], resume_base=0, stale_wall=-40, stale_checks=5)
check("25: a negative wall delta without the flag uses the check floor and goes on", code == "exec" and queries == [True] and execs == [("nb", 9, 0)], f"{code} {queries}")

# the shell start: _exec_lean_wait builds the argv and checks the marker file first
saved_base, saved_execv = cli.BASE, os.execv
cli.BASE = "http://127.0.0.1:4555"
calls = []


def fake_execv(path, argv):
    calls.append((path, list(argv)))
    raise Exec


os.execv = fake_execv
marker = wake_marker.marker_path(HOME, 4555, "erin")
os.makedirs(os.path.dirname(marker), mode=0o700, exist_ok=True)


def put(boot, seq, unread=1, ring="[dm] 1 unread · from: gus"):
    with open(marker + ".t", "w") as fh:
        fh.write(wake_marker.marker_line(boot, seq, unread, ring))
    os.replace(marker + ".t", marker)


try:
    for label, setup in (("no file", lambda: None), ("other boot", lambda: put("zz", 9)), ("seq below seq0", lambda: put("bb", 3)),
                         ("garbled", lambda: open(marker, "w").write("junk\n"))):
        if os.path.lexists(marker):
            os.unlink(marker)
        setup()
        calls.clear()
        cli._exec_lean_wait("erin", "bb", 5, 1)
        check(f"start: marker {label} -> the shell is not started", calls == [])
    if os.path.lexists(marker):
        os.unlink(marker)
    os.mkdir(marker)
    cli._exec_lean_wait("erin", "bb", 5, 1)
    check("start: marker is a directory -> the shell is not started", calls == [])
    os.rmdir(marker)
    other = os.path.join(WORK, "elsewhere")
    with open(other, "w") as fh:
        fh.write(wake_marker.marker_line("bb", 9, 1, "r"))
    os.symlink(other, marker)
    cli._exec_lean_wait("erin", "bb", 5, 1)
    check("start: marker is a link -> the shell is not started", calls == [])
    os.unlink(marker)
    put("bb", 5)
    try:
        cli._exec_lean_wait("erin", "bb", 5, 1)
    except Exec:
        pass
    path, argv = calls[0]
    check("start: execv of /bin/sh with the packaged script, marker path, boot, seq, base and every constant as arguments",
          path == wake_marker.SHELL_PATH and argv[0] == wake_marker.SHELL_PATH and argv[1] == wake_marker.script_path() and argv[2:10] == [marker, "bb", "5", "1", str(wake_marker.LEAN_CHECK_SEC), str(wake_marker.STALE_CHECKS), "150", wake_marker.MARKER_VERSION], argv)
    check("start: the command to come back to is this interpreter running tabus.cli wait for the same node", argv[10:] == ["--", sys.executable, "-m", "tabus.cli", "wait", "--node", "erin"], argv[10:])
finally:
    os.execv, cli.BASE = saved_execv, saved_base


# 19 / 20 / 21 / 23 / 26. the stalled-marker path against sockets that this test owns
class Bus:
    """A loopback TCP server that answers badly on purpose: mode silent, late (full answer after `delay`) or trickle (a body one byte at a time)."""

    def __init__(self, mode, body=None, delay=1.0):
        self.mode, self.body, self.delay = mode, body, delay
        self.connections = 0
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        try:
            conn.settimeout(5)
            conn.recv(65536)
            if self.mode == "silent":
                time.sleep(120)
            elif self.mode == "late":
                time.sleep(self.delay)
                data = json.dumps(self.body).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(data) + data)
            elif self.mode == "trickle":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: 100000\r\n\r\n")
                for _ in range(600):
                    conn.sendall(b" ")
                    time.sleep(0.2)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


def run_real(bus, deadline, **kw):
    """fn_wait with the real _status_query against `bus`, a shortened deadline and check step -> (exit code, lines, seconds, exec calls)."""
    saved = cli.BASE, wake_marker.LEAN_EXIT_DEADLINE_SEC, wake_marker.LEAN_CHECK_SEC, cli._exec_lean_wait, cli._node_key_path
    cli.BASE, wake_marker.LEAN_EXIT_DEADLINE_SEC, wake_marker.LEAN_CHECK_SEC = bus.url, deadline, 0.1
    execs = []

    def fake_exec(node, boot, s, base):
        execs.append((boot, s, base))
        raise Exec

    cli._exec_lean_wait = fake_exec
    args = SimpleNamespace(node="erin", every=wake.EVERY_DEFAULT, follow=False, wake_on_existing=False, max_failures=wake.FAILURES_DEFAULT, resume_base=1, stale_wall=0, stale_checks=5, clock_unreliable=False)
    args.__dict__.update(kw)
    out = io.StringIO()
    t0 = time.monotonic()
    try:
        with contextlib.redirect_stdout(out):
            try:
                cli.fn_wait(args)
                code = 0
            except SystemExit as e:
                code = e.code
            except Exec:
                code = "exec"
    finally:
        cli.BASE, wake_marker.LEAN_EXIT_DEADLINE_SEC, wake_marker.LEAN_CHECK_SEC, cli._exec_lean_wait, cli._node_key_path = saved
    return code, out.getvalue().splitlines(), time.monotonic() - t0, execs


dead = socket.socket()
dead.bind(("127.0.0.1", 0))
dead_url = f"http://127.0.0.1:{dead.getsockname()[1]}"
dead.close()
code, lines, took, _ = run_real(SimpleNamespace(url=dead_url), 3.0)
check("19: connection refused -> exit 1 at the deadline (3 s, 0.5 s used by the stall), the gap cut to the time left", code == 1 and 2.0 <= took <= 3.3 and "wait stopped" in lines[-1], f"{code} {took:.2f} {lines}")

silent = Bus("silent")
code, lines, took, _ = run_real(silent, 3.0)
check("20: connected, never answered -> exit 1 at the deadline, not after the 40 s request wait", code == 1 and took <= 3.3 and silent.connections >= 1, f"{code} {took:.2f} {silent.connections}")

trickle = Bus("trickle")
code, lines, took, _ = run_real(trickle, 3.0)
check("23: a body that arrives a byte at a time -> exit 1 at the deadline plus a small margin", code == 1 and took <= 3.3, f"{code} {took:.2f}")
for label, bus in (("never answered", silent), ("a byte at a time", trickle)):
    code, lines, took, _ = run_real(bus, 3.0, stale_wall=2, stale_checks=1)
    check(f"recheck hand-back (seq moved 2 s ago), tabd {label} -> exit 1 within the deadline counted from the last seq change", code == 1 and took <= 3.3, f"{code} {took:.2f}")

late = Bus("late", body=answer(1, boot="nb", seq=77), delay=1.0)
code, lines, took, execs = run_real(late, 6.0, resume_base=1)
check("21/26: a full answer inside the time -> normal waiting, the base handed on (decide(1, 1) is no wake)", code == "exec" and execs == [("nb", 77, 1)] and took < 5.0, f"{code} {took:.2f} {execs}")
late2 = Bus("late", body=answer(2, boot="nb", seq=77), delay=1.0)
code, lines, took, execs = run_real(late2, 6.0, resume_base=1)
check("21/26: a full answer inside the time with a rise -> wakes with the doorbell line", code == 0 and lines == ["[dm] 2 unread · from: gus"], f"{code} {lines}")
for b in (silent, trickle, late, late2):
    b.close()

# 24 with a real socket: elapsed past the deadline makes no connection at all
counter = Bus("silent")
code, lines, took, _ = run_real(counter, 60.0, stale_wall=61)
check("24: elapsed 61 s -> exit 1 and the server saw zero connections", code == 1 and counter.connections == 0 and took < 1, f"{code} {counter.connections}")
counter.close()

# 27 / 29. the shell and the Python wait together, the wall clock replaced by a fake `date`
SCRIPT = wake_marker.script_path()
tools = os.path.join(WORK, "tools")
os.makedirs(tools)


def fake_date_env(dates):
    d = tempfile.mkdtemp(prefix="date_", dir=WORK)
    with open(os.path.join(d, "values"), "w") as fh:
        fh.write("\n".join(str(v) for v in dates) + "\n")
    with open(os.path.join(d, "count"), "w") as fh:
        fh.write("0")
    with open(os.path.join(d, "date"), "w") as fh:
        fh.write(f'#!/bin/sh\nn=$(cat "{d}/count")\nn=$((n + 1))\necho $n > "{d}/count"\ntotal=$(wc -l < "{d}/values")\n[ "$n" -gt "$total" ] && n=$total\nsed -n "${{n}}p" "{d}/values"\n')
    os.chmod(os.path.join(d, "date"), 0o755)
    return d


nodekey.public_key_b58(nodekey.key_path("erin"))
for label, dates, want in (
    ("27: the clock reads 55 s lower during the five checks", [1000, 1002, 1004, 949, 951, 953], "the clock moved backwards"),
    ("29: the clock jumps forward past the deadline", [1000, 1002, 1004, 1006, 1008, 1100], "within"),
):
    bus = Bus("silent")
    mk = os.path.join(WORK, "m.txt")
    with open(mk, "w") as fh:
        fh.write(wake_marker.marker_line("bb", 5, 0, "r"))
    env = dict(os.environ, TABC_BUS_URL=bus.url, PYTHONPATH=ROOT, PATH=fake_date_env(dates) + os.pathsep + os.environ["PATH"])
    r = subprocess.run([wake_marker.SHELL_PATH, SCRIPT, mk, "bb", "5", "0", "0.05", "5", "9999", wake_marker.MARKER_VERSION, "--", sys.executable, "-m", "tabus.cli", "wait", "--node", "erin"],
                       env=env, capture_output=True, text=True, timeout=30, cwd=ROOT)
    check(f"{label} -> exit 1 with the stop line, zero server calls", r.returncode == 1 and want in r.stdout and "do not assume the inbox is clear" in r.stdout and bus.connections == 0, f"{r.returncode} {r.stdout!r} {r.stderr[-200:]!r} {bus.connections}")
    bus.close()

# 28. the stated gap: a backward step hidden inside one slow check is not seen
bus = Bus("silent")
env = dict(os.environ, TABC_BUS_URL=bus.url, PYTHONPATH=ROOT, PATH=fake_date_env([1000, 1002, 1004, 1006, 1008, 1010]) + os.pathsep + os.environ["PATH"])
hand = subprocess.run([wake_marker.SHELL_PATH, SCRIPT, mk, "bb", "5", "0", "0.05", "5", "9999", wake_marker.MARKER_VERSION, "--", "/bin/echo", "HANDBACK"], env=env, capture_output=True, text=True, timeout=30)
check("28: a drop that never shows as a lower reading (one slow check that ends +2 s) is not flagged; elapsed is the larger of the wall delta and checks x LEAN_CHECK_SEC",
      "--clock-unreliable" not in hand.stdout and "--stale-wall 10 --stale-checks 5" in hand.stdout and wake_marker.stale_elapsed(10, 5) == 10, hand.stdout)
bus.close()


# ── real tabd and wait processes ─────────────────────────────────────────────

SHIMS = []


def make_shim(check_sec=0.2, stale=5, recheck=4.0, registration=8.0, deadline=6.0, every=2.0, failures=2, mode=None):
    """A sitecustomize directory that shortens the shared constants in every process that uses it (tabd, wait, the shell's Python)."""
    d = tempfile.mkdtemp(prefix="shim_", dir=WORK)
    lines = [
        "import tabus.wake as w, tabus.wake_marker as m",
        f"m.LEAN_CHECK_SEC = {check_sec}", f"m.STALE_CHECKS = {stale}", f"m.RECHECK_SEC = {recheck}", f"m.LEAN_REGISTRATION_SEC = {registration}",
        f"m.LEAN_EXIT_DEADLINE_SEC = {deadline}", f"w.EVERY_DEFAULT = {every}", f"w.FAILURES_DEFAULT = {failures}",
    ]
    if mode == "old":
        lines += ["def _no_lean(self, node):", "    raise LookupError(node)", "m.LeanMarkers.answer_status = _no_lean"]
    if mode == "remote":
        lines += ["import tabus.health as h", "h.is_loopback_address = lambda a: False"]
    with open(os.path.join(d, "sitecustomize.py"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return d


def start_tabd(name, shim, port=None, dbpath=None):
    dbpath = dbpath or os.path.join(WORK, f"{name}.db")
    proc, port, base, log = server_harness.start(ROOT, WORK, dbpath, env_extra={"PYTHONPATH": shim}, port=port)
    CHILDREN.append(proc)
    return proc, port, base, log, dbpath


def signed(base, method, path, payload, acting):
    body = json.dumps(payload, ensure_ascii=False) if payload is not None else ""
    req = urllib.request.Request(base + path, method=method)
    data = None
    if payload is not None:
        data = body.encode("utf-8")
        req.add_header("Content-Type", "application/json; charset=utf-8")
    ts = str(int(time.time()))
    sig = nodekey.b58encode(nodekey.sign(nodekey.canonical_request(acting, method, path, body, ts), nodekey.key_path(acting)))
    req.add_header("X-Node", acting)
    req.add_header("X-Node-Ts", ts)
    req.add_header("X-Node-Sig", sig)
    try:
        with urllib.request.urlopen(req, data=data, timeout=20) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}


def register(base, *nodes):
    for n in nodes:
        code, _ = signed(base, "POST", "/register", {"node": n, "kind": "test", "pubkey": nodekey.public_key_b58(nodekey.key_path(n))}, n)
        assert code == 200, (n, code)


def send(base, frm, to, subject="s"):
    code, _ = signed(base, "POST", "/send", {"from": frm, "to": [to], "subject": subject, "body": "b"}, frm)
    return code


def start_wait(shim, base, node, *args):
    env = dict(os.environ, TABC_BUS_URL=base, TABC_HOME=HOME, PYTHONPATH=shim + os.pathsep + ROOT)
    proc = subprocess.Popen([sys.executable, "-m", "tabus.cli", "wait", "--node", node, *args], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    CHILDREN.append(proc)
    return proc


def ps(pid, field):
    r = subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip()


def is_shell_wait(proc):
    return "wait_lean.sh" in ps(proc.pid, "args")


def finish(proc, timeout):
    """-> (exit code or None when it is still running, stdout) and ends it when it is."""
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        return None, out


def read_marker(base_port, node):
    try:
        with open(wake_marker.marker_path(HOME, base_port, node), encoding="utf-8") as fh:
            return wake_marker.parse_marker(fh.read())
    except OSError:
        return None


def rss(pid):
    value = ps(pid, "rss")
    return int(value) if value else None


def tabd_log(log):
    with open(log, encoding="utf-8", errors="replace") as fh:
        return fh.read()


# A. the main path
shim = make_shim()
tabd, port, base, log, dbpath = start_tabd("a", shim)
NODES = ["erin", "gus"] + [f"n{i}" for i in range(9)]
register(base, *NODES)
rss_tabd_before = rss(tabd.pid)

code, r = signed(base, "GET", "/status?node=erin", None, "erin")
check("tabd: an unsigned-style plain /status has no lean field (nothing registered)", code == 200 and "lean" not in r and read_marker(port, "erin") is None, f"{code} {sorted(r)}")
code, r = signed(base, "GET", "/status?node=erin&lean=1", None, "erin")
mk = read_marker(port, "erin")
check("tabd: /status?lean=1 from loopback adds {boot, seq, unread} and writes the marker with the same values", code == 200 and wake_marker.lean_fields(r) is not None and mk is not None and (mk[0], mk[1], mk[2]) == (r["lean"]["boot"], r["lean"]["seq"], r["lean"]["unread"]), f"{r.get('lean')} {mk}")
code, r2 = signed(base, "GET", "/status?node=erin&lean=1", None, "erin")
check("tabd: a second answer has a higher seq of the same boot (fresh count, +1 per write)", r2["lean"]["boot"] == r["lean"]["boot"] and r2["lean"]["seq"] > r["lean"]["seq"], f"{r['lean']} {r2['lean']}")
req = urllib.request.Request(base + "/status?node=erin&lean=1")
try:
    urllib.request.urlopen(req, timeout=10)
    unsigned = 200
except urllib.error.HTTPError as e:
    unsigned = e.code
check("tabd: an unsigned /status?lean=1 is refused like any unsigned /status", unsigned == 401, unsigned)
check("tabd: the marker dir is wake/<port> under the home, mode 0700, file 0600", (os.stat(os.path.dirname(wake_marker.marker_path(HOME, port, "erin"))).st_mode & 0o777) == 0o700 and (os.stat(wake_marker.marker_path(HOME, port, "erin")).st_mode & 0o777) == 0o600)

# lean wait: becomes the shell, same PID, wakes on mail, the line is the doorbell line
w = start_wait(shim, base, "erin")
time.sleep(1.5)
check("A: wait with default options is running as the packaged shell script (same PID)", w.poll() is None and is_shell_wait(w), ps(w.pid, "args"))
rss_lean = [rss(w.pid)]
pw = start_wait(shim, base, "erin", "--every", "3")
time.sleep(1.5)
check("A: wait with a non-default --every stays the Python wait", pw.poll() is None and not is_shell_wait(pw), ps(pw.pid, "args"))
rss_py = [rss(pw.pid)]
time.sleep(1.0)
rss_lean.append(rss(w.pid))
rss_py.append(rss(pw.pid))
pw.kill()
pw.communicate()
print(f"RSS (KB) while waiting: shell wait {rss_lean}, Python wait {rss_py}")
check("8: the shell wait is far smaller than the Python wait and within the 4 MB goal", max(rss_lean) < min(rss_py) / 2 and max(rss_lean) <= 4096, f"{rss_lean} {rss_py}")
pid0 = w.pid
time.sleep(7.5)
log_text = tabd_log(log)
rechecks = log_text.count("lean=1")
check("7: after two recheck periods the same process is still waiting, and tabd saw the lean queries again", w.poll() is None and w.pid == pid0 and rechecks >= 4, f"lean=1 lines: {rechecks}")
t0 = time.time()
send(base, "gus", "erin", "hello")
rc, out = finish(w, 10)
took = time.time() - t0
check("1: mail wakes the lean wait with the doorbell line (exit 0)", rc == 0 and out == "[dm] 1 unread · from: gus\n" and took <= 3.0, f"{rc} {out!r} {took:.2f}")

# 8. tabd memory with every node in NODES registered
for n in NODES:
    signed(base, "GET", f"/status?node={n}&lean=1", None, n)
time.sleep(1.0)
rss_tabd_after = rss(tabd.pid)
print(f"RSS (KB) tabd: before any lean registration {rss_tabd_before}, with {len(NODES)} nodes registered {rss_tabd_after}, growth {rss_tabd_after - rss_tabd_before}")
check(f"8: tabd with {len(NODES)} registered nodes grew by less than 8 MB", rss_tabd_after - rss_tabd_before < 8192, f"{rss_tabd_before} -> {rss_tabd_after}")
check("tabd: one marker file per node in NODES, all in the port directory", len(os.listdir(os.path.dirname(wake_marker.marker_path(HOME, port, "erin")))) == len(NODES))
server_harness.stop(tabd)

# B. 10: a cached marker is never the base
shim = make_shim(check_sec=3.0, recheck=60.0, registration=120.0, deadline=6.0)
tabd, port, base, log, dbpath = start_tabd("b", shim)
register(base, "erin", "gus")
send(base, "gus", "erin", "one")
w1 = start_wait(shim, base, "erin")
time.sleep(1.0)
con = sqlite3.connect(dbpath)
con.execute("UPDATE deliveries SET state='READ' WHERE recipient_id='erin'")
con.commit()
con.close()
cached = read_marker(port, "erin")
w2 = start_wait(shim, base, "erin", "--wake-on-existing")
time.sleep(2.0)
check("10: the marker still says 1 (a cached sample), but the new wait counts fresh 0 and does not wake", cached is not None and cached[2] == 1 and w2.poll() is None and w1.poll() is None, f"{cached} {w2.poll()} {w1.poll()}")
for p_ in (w1, w2):
    p_.kill()
    p_.communicate()
server_harness.stop(tabd)

# 9 with a real tabd: mail arriving right before the first query is the base, one more wakes
shim = make_shim()
tabd, port, base, log, dbpath = start_tabd("c", shim)
register(base, "erin", "gus")
send(base, "gus", "erin", "before")
w = start_wait(shim, base, "erin")
time.sleep(1.5)
alive_after_one = w.poll() is None
send(base, "gus", "erin", "after")
rc, out = finish(w, 8)
check("9: one mail before the start is the base (no wake); the next mail wakes", alive_after_one and rc == 0 and out == "[dm] 2 unread · from: gus\n", f"{alive_after_one} {rc} {out!r}")
w = start_wait(shim, base, "erin", "--wake-on-existing")
rc, out = finish(w, 5)
check("9: --wake-on-existing at the first answer wakes on the 2 waiting", rc == 0 and out == "[dm] 2 unread · from: gus\n", f"{rc} {out!r}")

# 4 / 18 / 20. tabd stopped but the port open (SIGSTOP)
register(base, "n0")
w = start_wait(shim, base, "n0")
time.sleep(1.5)
lean_before = is_shell_wait(w)
os.kill(tabd.pid, signal.SIGSTOP)
t0 = time.time()
rc, out = finish(w, 20)
took = time.time() - t0
os.kill(tabd.pid, signal.SIGCONT)
check("4/18/20: tabd stopped (port open, no answer) -> exit 1 within the deadline, the stop line printed", lean_before and rc == 1 and "wait stopped" in out and took <= 6.0 + 2.0, f"{lean_before} {rc} {out!r} {took:.2f}")
server_harness.stop(tabd)

# 19 with a real tabd: killed (port refuses)
tabd, port, base, log, dbpath = start_tabd("d", shim)
register(base, "erin", "gus")
w = start_wait(shim, base, "erin")
time.sleep(1.5)
lean_before = is_shell_wait(w)
tabd.kill()
tabd.wait()
t0 = time.time()
rc, out = finish(w, 20)
took = time.time() - t0
check("19: tabd killed (port refuses) -> exit 1 within the deadline", lean_before and rc == 1 and "wait stopped" in out and took <= 6.0 + 2.0, f"{lean_before} {rc} {out!r} {took:.2f}")

# 3. tabd restarted on the same port and ledger: new boot, new base, still waiting, wakes on mail
tabd, port, base, log, dbpath = start_tabd("e", shim)
register(base, "erin", "gus")
w = start_wait(shim, base, "erin")
time.sleep(1.5)
boot_before = read_marker(port, "erin")[0]
server_harness.stop(tabd)
tabd, port, base, log, dbpath = start_tabd("e", shim, port=port, dbpath=dbpath)
time.sleep(4.0)
alive = w.poll() is None
boot_after = read_marker(port, "erin")[0]
send(base, "gus", "erin", "after restart")
rc, out = finish(w, 10)
check("3: tabd restarted -> the wait goes back to Python, takes the new boot, and still wakes on mail", alive and boot_after != boot_before and rc == 0 and out == "[dm] 1 unread · from: gus\n", f"{alive} {boot_before} {boot_after} {rc} {out!r}")
server_harness.stop(tabd)

# 2. the ledger file is replaced under a running tabd: lean and plain waits answer alike
for label, a_unread, b_unread in (("a ledger with more mail replaces one with none", 0, 2), ("a ledger with less mail replaces one with one", 1, 0)):
    tabd, port, base, log, dbpath = start_tabd("f", shim, dbpath=os.path.join(WORK, f"swap_{a_unread}{b_unread}.db"))
    register(base, "erin", "gus")
    spare = dbpath + ".spare"
    donor = dbpath + ".donor"
    for _ in range(b_unread):
        send(base, "gus", "erin", "donor")
    src = sqlite3.connect(dbpath)
    dst = sqlite3.connect(donor)
    src.backup(dst)
    dst.close()
    src.execute("UPDATE deliveries SET state='READ' WHERE recipient_id='erin'")
    src.commit()
    src.close()
    for _ in range(a_unread):
        send(base, "gus", "erin", "own")
    lean_wait = start_wait(shim, base, "erin")
    plain_wait = start_wait(shim, base, "erin", "--every", "3")
    time.sleep(2.0)
    kinds = (is_shell_wait(lean_wait), is_shell_wait(plain_wait))
    keep = sqlite3.connect(dbpath)
    keep.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    keep.close()
    for suffix in ("-wal", "-shm"):
        if os.path.exists(dbpath + suffix):
            os.unlink(dbpath + suffix)
    os.replace(donor, dbpath)
    results = [finish(lean_wait, 7), finish(plain_wait, 7)] if b_unread > a_unread else None
    if results is None:
        time.sleep(4.0)
        quiet = (lean_wait.poll() is None, plain_wait.poll() is None)
        send(base, "gus", "erin", "after swap")
        results = [finish(lean_wait, 8), finish(plain_wait, 8)]
        same = quiet == (True, True)
    else:
        same = True
    check(f"2: {label}: the lean wait and the plain wait end the same way", kinds == (True, False) and same and results[0] == results[1] and results[0][0] == 0, f"{kinds} {results} {same}")
    server_harness.stop(tabd)

# 5 / 15. a tabd that gives no lean field, and a client that is not on loopback
for label, mode in (("5: a tabd without the lean answer (older)", "old"), ("15: a client address that is not loopback", "remote")):
    s2 = make_shim(mode=mode)
    tabd, port, base, log, dbpath = start_tabd("g" + mode, s2)
    register(base, "erin", "gus")
    code, r = signed(base, "GET", "/status?node=erin&lean=1", None, "erin")
    w = start_wait(s2, base, "erin")
    time.sleep(2.0)
    plain = w.poll() is None and not is_shell_wait(w)
    send(base, "gus", "erin", "m")
    rc, out = finish(w, 8)
    check(f"{label}: no lean field, no marker file, the Python wait runs and wakes", code == 200 and "lean" not in r and read_marker(port, "erin") is None and plain and rc == 0 and out == "[dm] 1 unread · from: gus\n", f"{r.get('lean')} {plain} {rc} {out!r}")
    server_harness.stop(tabd)

# 6. a registration that is not renewed stops the file
s3 = make_shim(registration=1.5)
tabd, port, base, log, dbpath = start_tabd("h", s3)
register(base, "erin")
signed(base, "GET", "/status?node=erin&lean=1", None, "erin")
time.sleep(0.8)
early = read_marker(port, "erin")[1]
time.sleep(0.6)
mid = read_marker(port, "erin")[1]
time.sleep(2.5)
late_a = read_marker(port, "erin")[1]
time.sleep(1.0)
late_b = read_marker(port, "erin")[1]
check("6: seq rises while registered, then stops moving after LEAN_REGISTRATION_SEC without renewal", mid > early and late_a == late_b and late_a >= mid, f"{early} {mid} {late_a} {late_b}")
server_harness.stop(tabd)

# the tabd sample reads the ledger read-only
probe = (
    "import sys, tabus.daemon as d\n"
    "try:\n"
    "    print(d.lean_sample('alice')[0])\n"
    "except Exception as e:\n"
    "    print('raised', type(e).__name__)\n"
)
gone_home = tempfile.mkdtemp(prefix="ro_", dir=WORK)
gone_db = os.path.join(gone_home, "missing.db")
r = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, timeout=30, env=dict(os.environ, TABC_HOME=gone_home, TABC_DB=gone_db))
check("sample: a missing ledger raises and no ledger file is created", r.stdout.startswith("raised") and not os.path.exists(gone_db), f"{r.stdout} {r.stderr[-200:]} {os.path.exists(gone_db)}")
seed = (
    "import tabus.bus as b\n"
    "con = b.connect()\n"
    "con.executescript(b.SCHEMA)\n"
    "b.migrate(con)\n"
    "con.close()\n"
)
ro_home = tempfile.mkdtemp(prefix="ro_", dir=WORK)
ro_db = os.path.join(ro_home, "ledger.db")
env_ro = dict(os.environ, TABC_HOME=ro_home, TABC_DB=ro_db)
subprocess.run([sys.executable, "-c", seed], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30, env=env_ro)
before = os.stat(ro_db).st_mtime_ns
r = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, timeout=30, env=env_ro)
check("sample: an existing empty ledger counts 0 through the read-only path and is not written", r.stdout.strip() == "0" and os.stat(ro_db).st_mtime_ns == before, f"{r.stdout} {r.stderr[-200:]}")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
