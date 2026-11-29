#!/usr/bin/env python3
"""tabc wait: the decision, the /status answer check, the printed line, the loop's exit codes, and a real daemon.

Contract:
- decide(base, unopened): wake only when the unopened count rose; the base follows the count down.
- A /status answer counts only when by_state holds ACCEPTED, CLAIMED and INJECTED as non-negative integers.
- The wake line is the server's doorbell line when it is safe to show, else "[dm/tac] N unread".
- Exit 0 on new mail, 1 after --max-failures failed queries in a row, 2 when refused.
- A failed query never looks like an empty inbox; one success resets the failure count.
- Against a real daemon: wait writes nothing, wakes on a DM, and --follow prints one line per rise.
"""

import atexit
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server_harness  # noqa: E402

import shutil  # noqa: E402

KEYDIR = tempfile.mkdtemp(prefix="wait_keys_")
atexit.register(shutil.rmtree, KEYDIR, True)
os.environ["TABC_HOME"] = KEYDIR
sys.path.insert(0, ROOT)
from tabus import cli, nodekey, wake  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


def status(acc=0, cla=0, inj=0, oldest=None):
    """Counts -> a /status answer shaped like the daemon's."""
    return {"by_state": {"ACCEPTED": acc, "CLAIMED": cla, "INJECTED": inj}, "oldest": {"unopened": oldest}}


# 1. decide
check("decide: rise wakes", wake.decide(0, 1) == (True, 1))
check("decide: same does not wake", wake.decide(2, 2) == (False, 2))
check("decide: drop lowers the base", wake.decide(5, 0) == (False, 0))
b = 5
_, b = wake.decide(b, 0)
w, b = wake.decide(b, 1)
check("decide: 5 -> 0 -> 1 wakes at 1", w and b == 1)
w, _ = wake.decide(2, 2)
check("decide: one opened and one arrived in the same interval is missed (stated limit)", w is False)

# 2. unopened_count
check("count: accepted + claimed", wake.unopened_count(status(2, 1, 7)) == 3)
for label, bad in [
    ("not an object", []),
    ("no by_state", {}),
    ("by_state not an object", {"by_state": [1]}),
    ("a state missing", {"by_state": {"ACCEPTED": 1, "CLAIMED": 0}}),
    ("negative", status(-1)),
    ("bool", {"by_state": {"ACCEPTED": True, "CLAIMED": 0, "INJECTED": 0}}),
    ("text", {"by_state": {"ACCEPTED": "1", "CLAIMED": 0, "INJECTED": 0}}),
    ("float", {"by_state": {"ACCEPTED": 1.0, "CLAIMED": 0, "INJECTED": 0}}),
]:
    check(f"count: malformed ({label}) is None, never zero", wake.unopened_count(bad) is None)

# 3. wake_line: the server's doorbell line, or the fallback line
from tabus import doorbell, ring  # noqa: E402

RING = "[dm] 2 unread · from: gus"
check("line: a shown ring is printed as is", wake.wake_line(2, {**status(2), "ring": RING}) == RING)
check("line: the fallback names the unopened count only", wake.wake_line(4, status(4)) == "[dm/tac] 4 unread")
for label, value in (("missing", ...), ("null", None), ("number", 5), ("list", [RING]), ("empty", ""), ("blank", "  \t "),
                     ("501 characters", "x" * 501), ("newline", "a\nb"), ("ESC", "a\x1b[2Jb"), ("DEL", "a\x7fb"),
                     ("C1", "a\x85b"), ("line separator", "a\u2028b"), ("paragraph separator", "a\u2029b"),
                     ("bidi override", "a\u202eb"), ("lone surrogate", "a\ud800b"), ("low surrogate", "a\udfffb"), ("bidi isolate", "a\u2066b"), ("LRM", "a\u200eb"), ("ALM", "a\u061cb")):
    ans = status(1) if value is ... else {**status(1), "ring": value}
    got = wake.wake_line(1, ans)
    check(f"line: ring {label} -> fallback", got == "[dm/tac] 1 unread", repr(got))
for label, value in (("500 characters", "x" * 500), ("Hangul", "[dm] 1 unread · from: \uac00\ub098\ub2e4"), ("emoji with ZWJ", "a 👨\u200d👩 b"),
                     ("tac part", "[tac] plans · 2 unread · from: gus / [dm] 1 unread · from: ivy")):
    check(f"line: ring {label} is shown unchanged", wake.wake_line(1, {**status(1), "ring": value}) == value)
check("line: a non-dict answer -> fallback", wake.wake_line(3, None) == "[dm/tac] 3 unread")
check("line: a non-BMP character is shown", wake.wake_line(1, {**status(1), "ring": "a \U0001F600 b"}) == "a \U0001F600 b")
PAIR = json.loads('"a \\ud83d\\ude00 b"')
check("line: a JSON surrogate pair decodes to one character and is shown", len(PAIR) == 5 and wake.wake_line(1, {**status(1), "ring": PAIR}) == PAIR)
LONE = json.loads('"a \\ud83d b"')
for value in (LONE, PAIR, RING, None):
    out = wake.wake_line(1, {**status(1), "ring": value})
    try:
        out.encode("utf-8")
        printable = True
    except UnicodeEncodeError:
        printable = False
    check(f"line: what wait prints encodes as UTF-8 ({ascii(value)[:24]})", printable, ascii(out))
check("line: a lone surrogate from JSON -> fallback", wake.wake_line(1, {**status(1), "ring": LONE}) == "[dm/tac] 1 unread")

# 3a. one text for the notifier and wait
SENDERS = [{"sender": "gus", "count": 3, "tac_id": None, "tac_name": None},
           {"sender": "ivy", "count": 1, "tac_id": "t-1", "tac_name": "plans"},
           {"sender": "old", "count": 9, "tac_id": None, "tac_name": None}]
TEXT = ring.ring_text(SENDERS)
check("ring: one part per scope, latest sender of each", TEXT == "[dm] 3 unread · from: gus / [tac] plans · 1 unread · from: ivy", TEXT)
check("ring: a latest row without a sender or a count -> None",
      ring.ring_text([{"sender": "", "count": 1}]) is None and ring.ring_text([{"sender": "gus"}]) is None and ring.ring_text(["x"]) is None)


def notifier(senders):
    """deliver_doorbell with lookups replaced -> (result, text handed to the adapter or None, adapter calls)."""
    sent = []
    old = doorbell.unread_senders, doorbell.route_for, doorbell.send_to_iterm_session
    doorbell.unread_senders = lambda node: senders
    doorbell.route_for = lambda node: ("iterm2", "pane", True)
    doorbell.send_to_iterm_session = lambda target, msg, enter=False: (sent.append(msg), (doorbell.DELIVER_SUCCESS, 1))[1]
    try:
        result = doorbell.deliver_doorbell("erin", 4, "erin:1")
    finally:
        doorbell.unread_senders, doorbell.route_for, doorbell.send_to_iterm_session = old
    return result, (sent[0] if sent else None), len(sent)


res, text, n = notifier(SENDERS)
check("same: the notifier hands the adapter ring_text", n == 1 and text == TEXT, f"{res} {text!r}")
check("same: wait prints the same bytes for that ring", wake.wake_line(1, {**status(1), "ring": TEXT}).encode() == text.encode())
res, text, n = notifier(None)
check("notifier: failed sender lookup -> UNKNOWN -1, no adapter call", res == (doorbell.DELIVER_UNKNOWN, "metadata", -1) and n == 0, f"{res} {n}")
res, text, n = notifier([])
check("notifier: empty sender list -> STALE 0, no adapter call", res == (doorbell.DELIVER_STALE, "metadata", 0) and n == 0, f"{res} {n}")
res, text, n = notifier([{"sender": "gus"}])
check("notifier: text cannot be built -> UNKNOWN -1, no adapter call", res == (doorbell.DELIVER_UNKNOWN, "metadata", -1) and n == 0, f"{res} {n}")


# 3b. one source for the rules
from tabus import bus  # noqa: E402

from tabus import states  # noqa: E402

check("same: bus and wake take the states from one module", bus.UNREAD_STATES is states.UNREAD_STATES and wake.UNREAD_STATES is states.UNREAD_STATES and wake.UNOPENED_STATES is states.UNOPENED_STATES)
check("same: the send gate's SQL is built from UNOPENED_STATES", bus.BLOCKING_STATES_SQL == "d.state IN ('ACCEPTED','CLAIMED')")
for ans in (status(2, 1, 7), status(0, 0, 3), status(5, 0, 0)):
    shown = [l for l in cli._status_lines({**ans, "node": "erin"}) if "unread" in l][0]
    check(f"same: tabc status and tabc wait count the same unopened ({wake.unopened_count(ans)})",
          f"not opened {wake.unopened_count(ans)} " in shown, shown)

# 3c. _status_query with call replaced: HTTP codes and odd bodies
def query_with(code, body):
    old = cli.call
    cli.call = lambda *a, **k: (code, body)
    try:
        return cli._status_query("erin")
    finally:
        cli.call = old


for body in ([], None, "x", 3, {"error": 5}):
    for code, want in ((403, "refused"), (401, "refused"), (400, "refused"), (500, "failed"), (404, "failed"), (200, "failed")):
        kind, reason, _ = query_with(code, body)
        check(f"query: HTTP {code} with body {body!r} -> {want}, never a crash", kind == want, f"{kind} {reason}")
kind, reason, _ = query_with(404, {"error": "not found"})
check("query: 404 not found -> refused (old tabd)", kind == "refused" and "older than 0.2.5" in reason)
kind, reason, _ = query_with(500, {"error": "boom\n\x1b[2Jrm -rf"})
check("query: a server error text is not passed on", kind == "failed" and reason == "HTTP 500", repr(reason))
kind, reason, _ = query_with(503, {"detail": "secret-ish"})
check("query: an answer without error is not printed whole", reason == "HTTP 503", repr(reason))
kind, r, u = query_with(200, status(1, 0, 0))
check("query: a good answer -> ok with the count", kind == "ok" and u == 1)



def status_exit(code, body):
    """fn_status with call replaced -> (exit code, printed text)."""
    old = cli.call
    cli.call = lambda *a, **k: (code, body)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            try:
                cli.fn_status(SimpleNamespace(node="erin"))
                rc = 0
            except SystemExit as e:
                rc = e.code
    finally:
        cli.call = old
    return rc, out.getvalue()


for code, body, want in ((403, [], 2), (500, None, 1), (500, {"error": "x\x1b[2J"}, 1), (200, {"by_state": {"ACCEPTED": 1}}, 1), (200, status(1), 0)):
    rc, text = status_exit(code, body)
    check(f"status: HTTP {code} body {str(body)[:20]!r} -> exit {want}, no server text", rc == want and "\x1b" not in text, f"{rc} {text!r}")

def raise_in_call(*a, **k):
    raise OSError("socket says \x1b[31m hi")


old = cli.call
cli.call = raise_in_call
try:
    kind, reason, _ = cli._status_query("erin")
finally:
    cli.call = old
check("query: a connection error -> failed with the exception type only", kind == "failed" and reason == "no answer (OSError)", repr(reason))


# 4. the loop, with the query and sleep replaced
def run_wait(results, **kw):
    """Query results in order -> (exit code, printed lines, number of queries)."""
    seq = list(results)
    calls = []

    def fake_query(node):
        calls.append(node)
        if not seq:
            raise KeyboardInterrupt
        return seq.pop(0)

    args = SimpleNamespace(node="erin", every=2.0, follow=False, wake_on_existing=False, max_failures=3)
    args.__dict__.update(kw)
    out = io.StringIO()
    old_q, old_sleep, old_key = cli._status_query, cli.time.sleep, cli._node_key_path
    cli._status_query, cli.time.sleep = fake_query, lambda s: None
    cli._node_key_path = lambda nk, n: __file__
    try:
        with contextlib.redirect_stdout(out):
            try:
                cli.fn_wait(args)
                code = 0
            except SystemExit as e:
                code = e.code
    finally:
        cli._status_query, cli.time.sleep, cli._node_key_path = old_q, old_sleep, old_key
    return code, out.getvalue().splitlines(), len(calls)


def ok(u, oldest=None):
    return ("ok", status(u, oldest=oldest), u)


FAIL = ("failed", "ConnectionRefusedError: x", None)

code, lines, _ = run_wait([ok(0), ok(0), ok(1)])
check("loop: rise -> exit 0 with one line", code == 0 and len(lines) == 1 and lines[0] == "[dm/tac] 1 unread", f"{code} {lines}")
code, lines, _ = run_wait([ok(3), ok(3)])
check("loop: mail waiting before start does not wake by default", code == 130 and lines == [], f"{code} {lines}")
code, lines, _ = run_wait([ok(3)], wake_on_existing=True)
check("loop: --wake-on-existing wakes at the first query", code == 0 and lines[0] == "[dm/tac] 3 unread", f"{code} {lines}")
code, lines, _ = run_wait([ok(0)], wake_on_existing=True)
check("loop: --wake-on-existing with nothing waiting keeps waiting", code == 130 and lines == [])
code, lines, _ = run_wait([ok(5), ok(0), ok(1)])
check("loop: 5 -> 0 -> 1 wakes at 1", code == 0 and lines[0] == "[dm/tac] 1 unread", f"{code} {lines}")
code, lines, n = run_wait([FAIL, FAIL, FAIL, ok(1)])
check("loop: failures in a row reach the limit -> exit 1", code == 1 and n == 3 and "do not assume the inbox is clear" in lines[-1], f"{code} {n} {lines}")
code, lines, _ = run_wait([ok(0), FAIL, FAIL, ok(0), FAIL, FAIL, ok(1)])
check("loop: one success resets the failure count", code == 0 and lines[-1] == "[dm/tac] 1 unread", f"{code} {lines}")
code, lines, _ = run_wait([FAIL, ok(2), ok(3)])
check("loop: the first successful query after a failure sets the base", code == 0 and lines[0] == "[dm/tac] 3 unread", f"{code} {lines}")
code, lines, _ = run_wait([ok(0), FAIL, ok(1)])
check("loop: mail arriving during a failure wakes at the next success", code == 0 and lines[0] == "[dm/tac] 1 unread", f"{code} {lines}")
code, lines, _ = run_wait([("failed", "malformed /status answer", None)] * 3)
check("loop: malformed answers count as failures", code == 1, f"{code} {lines}")
code, lines, _ = run_wait([ok(0), ("refused", "HTTP 403: x", None)])
check("loop: refused -> exit 2 at once", code == 2 and "refused" in lines[-1], f"{code} {lines}")
code, lines, _ = run_wait([ok(0), ok(1), ok(1), ok(0), ok(2), ok(3)], follow=True)
check("loop: --follow prints one line per rise and keeps running", code == 130 and len(lines) == 3, f"{code} {lines}")
for label, kw in [("every low", {"every": 1.0}), ("every high", {"every": 601.0}), ("every nan", {"every": float("nan")}), ("failures 0", {"max_failures": 0}), ("failures 101", {"max_failures": 101})]:
    code, lines, n = run_wait([ok(0)], **kw)
    check(f"loop: bad {label} -> exit 2 before any query", code == 2 and n == 0, f"{code} {n}")
code, lines, n = run_wait([ok(0)], node="")
check("loop: empty node -> exit 2", code == 2 and n == 0)


# 5. a real daemon
def call(base, method, path, payload, acting):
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
        with urllib.request.urlopen(req, data=data, timeout=35) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}


def ledger(dbpath):
    c = sqlite3.connect(dbpath)
    try:
        return {
            t: sorted(tuple(r) for r in c.execute(f'SELECT * FROM "{t}"'))
            for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        }
    finally:
        c.close()


def start_wait(base, *args):
    env = dict(os.environ, TABC_BUS_URL=base)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.Popen(
        [sys.executable, "-m", "tabus.cli", "wait", "--node", "erin", "--every", "2", *args],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


tmpdir = tempfile.mkdtemp(prefix="wait_srv_")
atexit.register(shutil.rmtree, tmpdir, True)
dbpath = os.path.join(tmpdir, "t.db")
proc, _port, base, _log = server_harness.start(ROOT, tmpdir, dbpath)
atexit.register(server_harness.stop, proc)
try:
    for n in ("erin", "gus"):
        code, r = call(base, "POST", "/register", {"node": n, "kind": "test", "pubkey": nodekey.public_key_b58(nodekey.key_path(n))}, n)
        check(f"daemon: register {n}", code == 200)
    before = ledger(dbpath)
    w = start_wait(base)
    time.sleep(5)
    still = w.poll() is None
    w.terminate()
    w.wait(timeout=10)
    check("daemon: wait with no mail keeps waiting", still)
    check("daemon: wait wrote nothing (mailbox_opens included)", ledger(dbpath) == before)

    w = start_wait(base)
    time.sleep(3)
    t0 = time.time()
    code, _ = call(base, "POST", "/send", {"from": "gus", "to": ["erin"], "subject": "SECRET-SUBJECT", "body": "SECRET-BODY"}, "gus")
    check("daemon: gus sends erin a DM", code == 200)
    try:
        out, err = w.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        w.kill()
        out, err = w.communicate()
    took = time.time() - t0
    check("daemon: wait exits 0 within every + 5 s", w.returncode == 0 and took <= 7, f"rc={w.returncode} took={took:.1f} {out} {err}")
    check("daemon: the line is the doorbell line, without subject or body", out == "[dm] 1 unread · from: gus\n", repr(out))

    w = start_wait(base, "--follow")
    time.sleep(3)
    for i in range(2):
        call(base, "POST", "/send", {"from": "gus", "to": ["erin"], "subject": f"s{i}", "body": "b"}, "gus")
        time.sleep(3)
    w.terminate()
    out, _ = w.communicate(timeout=10)
    check("daemon: --follow prints one doorbell line per new DM", out.splitlines() == ["[dm] 2 unread · from: gus", "[dm] 3 unread · from: gus"], repr(out))

    w = start_wait(base, "--wake-on-existing")
    try:
        out, _ = w.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        w.kill()
        out, _ = w.communicate()
    check("daemon: --wake-on-existing wakes at once on mail already waiting", w.returncode == 0 and out == "[dm] 3 unread · from: gus\n", repr(out))

    code, r = call(base, "GET", "/status?node=gus", None, "gus")
    check("daemon: /status ring is null with no unread mail", code == 200 and "ring" in r and r["ring"] is None, f"{code} {r}")
    code, r = call(base, "GET", "/status?node=erin", None, "erin")
    check("daemon: /status ring is the doorbell line", code == 200 and r.get("ring") == "[dm] 3 unread · from: gus", f"{code} {r.get('ring')!r}")

    c = sqlite3.connect(dbpath)
    ids = [row[0] for row in c.execute("SELECT id FROM deliveries WHERE recipient_id='erin' ORDER BY id")]
    c.execute("UPDATE deliveries SET state='INJECTED' WHERE id IN (?, ?)", ids[:2])
    c.execute("UPDATE deliveries SET state='READ' WHERE id=?", ids[2:3])
    c.commit()
    c.close()
    w = start_wait(base)
    time.sleep(3)
    call(base, "POST", "/send", {"from": "gus", "to": ["erin"], "subject": "s", "body": "b"}, "gus")
    try:
        out, _ = w.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        w.kill()
        out, _ = w.communicate()
    check("daemon: unopened 0 -> 1 wakes, and the line counts unread 3 (2 opened, 1 new) like the notifier",
          w.returncode == 0 and out == "[dm] 3 unread · from: gus\n", repr(out))
finally:
    server_harness.stop(proc)

# 5b. a daemon whose sender lookup raises: the request fails, it is not answered 200 with ring null
shim = tempfile.mkdtemp(prefix="wait_shim_")
atexit.register(shutil.rmtree, shim, True)
with open(os.path.join(shim, "sitecustomize.py"), "w") as f:
    f.write("import tabus.bus as b\n\n\ndef boom(*a, **k):\n    raise RuntimeError('lookup failed')\n\n\nb.bus_unread_senders = boom\n")
tmp2 = tempfile.mkdtemp(prefix="wait_srv2_")
atexit.register(shutil.rmtree, tmp2, True)
proc2, _p2, base2, _l2 = server_harness.start(ROOT, tmp2, os.path.join(tmp2, "t.db"), env_extra={"PYTHONPATH": shim})
atexit.register(server_harness.stop, proc2)
try:
    code, _ = call(base2, "POST", "/register", {"node": "erin", "kind": "test", "pubkey": nodekey.public_key_b58(nodekey.key_path("erin"))}, "erin")
    check("broken lookup: register still works", code == 200, code)
    try:
        code, r = call(base2, "GET", "/status?node=erin", None, "erin")
        answered = f"{code} {r}"
        hidden = code == 200
    except Exception as e:
        answered, hidden = type(e).__name__, False
    check("broken lookup: /status is not answered 200", not hidden, answered)
    w = start_wait(base2, "--max-failures", "2")
    try:
        out, _ = w.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        w.kill()
        out, _ = w.communicate()
    check("broken lookup: wait counts failures and exits 1", w.returncode == 1 and "do not assume the inbox is clear" in out, f"{w.returncode} {out}")
finally:
    server_harness.stop(proc2)

env = dict(os.environ, TABC_BUS_URL="http://127.0.0.1:9")
env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
r = subprocess.run(
    [sys.executable, "-m", "tabus.cli", "wait", "--node", "erin", "--every", "2", "--max-failures", "2"],
    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
)
check("nothing listening: exit 1 after the failure limit, the reason is one plain line", r.returncode == 1 and "do not assume the inbox is clear" in r.stdout and "no answer (URLError)" in r.stdout and r.stdout.count("\n") == 1, r.stdout + r.stderr)
r = subprocess.run(
    [sys.executable, "-m", "tabus.cli", "wait", "--node", "nokey", "--every", "2"],
    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
)
check("no signing key: exit 2 at once", r.returncode == 2 and "no signing key" in r.stdout, r.stdout + r.stderr)

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
