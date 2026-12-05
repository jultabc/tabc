#!/usr/bin/env python3
"""Wake marker: the file names and format, the tabd writer, and the packaged shell wait read against wake.decide.

Contract:
- marker_path hashes the node id, so no node id can leave the marker directory.
- The writer counts, writes and updates the last value under one lock; a file is replaced whole, never half written.
- A directory that is a link, and a target name that is a link, never send a write outside the marker directory.
- The shell wait gives the same answer as wake.decide for every row of one table, and follows the boot / seq rules.
- Every ledger, home and key directory is a temp directory made by this run; processes started here are the only ones signalled.
"""

import atexit
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tabus import wake, wake_marker  # noqa: E402

FAILS = []
WORK = tempfile.mkdtemp(prefix="wake_marker_")
atexit.register(shutil.rmtree, WORK, True)


def check(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


def fresh_dir(label):
    path = tempfile.mkdtemp(prefix=label + "_", dir=WORK)
    return path


# 1. names and formats
home = fresh_dir("names")
p = wake_marker.marker_path(home, 8765, "alice")
check("path: <home>/wake/<port>/<32 hex>", p.startswith(os.path.join(home, "wake", "8765") + os.sep) and len(os.path.basename(p)) == wake_marker.MARKER_NAME_HEX and all(c in "0123456789abcdef" for c in os.path.basename(p)), p)
check("path: stable, and different per node and per port", p == wake_marker.marker_path(home, 8765, "alice") and p != wake_marker.marker_path(home, 8765, "bob") and p != wake_marker.marker_path(home, 8766, "alice"))
for node in ("../x", "a/b", "", "..", "/etc/passwd", "a\x00b", "\ud800"):
    q = wake_marker.marker_path(home, 8765, node)
    check(f"path: node {node!r} stays inside the port directory", os.path.dirname(q) == os.path.dirname(p) and os.sep not in os.path.basename(q))

check("line: shape", wake_marker.marker_line("ab12", 7, 3, "[dm] 3 unread · from: bob") == "v4 ab12 7 3 [dm] 3 unread · from: bob\n")
check("parse: round trip with a ring that has spaces", wake_marker.parse_marker(wake_marker.marker_line("ab12", 7, 3, "[dm] 3 unread · from: bob")) == ("ab12", 7, 3, "[dm] 3 unread · from: bob"))
for label, text in (("no newline", "v4 b 1 1 x"), ("other version", "v3 b 1 1 x\n"), ("four fields", "v4 b 1 1\n"), ("empty ring", "v4 b 1 1 \n"),
                    ("seq text", "v4 b x 1 r\n"), ("unread negative", "v4 b 1 -1 r\n"), ("two lines", "v4 b 1 1 r\nv4 b 2 1 r\n"), ("not text", None), ("unicode digit", "v4 b ² 1 r\n")):
    check(f"parse: {label} -> None", wake_marker.parse_marker(text) is None)

good = {"lean": {"boot": "ab", "seq": 2, "unread": 0}}
check("lean_fields: a well formed field", wake_marker.lean_fields(good) == ("ab", 2, 0))
for label, answer in (("no field", {}), ("not an object", {"lean": [1]}), ("empty boot", {"lean": {"boot": "", "seq": 1, "unread": 1}}), ("boot with space", {"lean": {"boot": "a b", "seq": 1, "unread": 1}}),
                      ("bool seq", {"lean": {"boot": "a", "seq": True, "unread": 1}}), ("float unread", {"lean": {"boot": "a", "seq": 1, "unread": 1.0}}), ("negative", {"lean": {"boot": "a", "seq": -1, "unread": 1}}),
                      ("answer not an object", None)):
    check(f"lean_fields: {label} -> None", wake_marker.lean_fields(answer) is None)

check("stale_elapsed: the wall delta when larger", wake_marker.stale_elapsed(30, 5) == 30)
check("stale_elapsed: a negative wall delta uses the check floor", wake_marker.stale_elapsed(-40, 5) == 5 * wake_marker.LEAN_CHECK_SEC)
check("stale_elapsed: a very large delta is at least the deadline", wake_marker.stale_elapsed(10**6, 5) >= wake_marker.LEAN_EXIT_DEADLINE_SEC)
check("port_of_url", wake_marker.port_of_url("http://127.0.0.1:8765") == 8765 and wake_marker.port_of_url("http://example.test") == 80 and wake_marker.port_of_url("ftp://x") is None and wake_marker.port_of_url("http://h:99999") is None)
check("constants: registration is twice the recheck", wake_marker.LEAN_REGISTRATION_SEC == 2 * wake_marker.RECHECK_SEC and wake_marker.STALE_CHECKS == 5 and wake_marker.LEAN_CHECK_SEC == 2 and wake_marker.LEAN_EXIT_DEADLINE_SEC == 60 and wake_marker.MARKER_VERSION == "v4")


# 2. the writer
def read_marker(path):
    with open(path, encoding="utf-8") as fh:
        return wake_marker.parse_marker(fh.read())


class Counts:
    """A fake sample: a count per node, an optional failing set, and a call log."""

    def __init__(self, **counts):
        self.counts, self.failing, self.calls = dict(counts), set(), []

    def __call__(self, node):
        self.calls.append(node)
        if node in self.failing:
            raise OSError("db gone")
        n = self.counts.get(node, 0)
        return n, f"[dm] {n} unread · from: x", {"node": node, "unread": n}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


home = fresh_dir("writer")
logs = []
sample = Counts(alice=2, bob=0)
clock = Clock()
w = wake_marker.LeanMarkers(home, 4000, sample, log=logs.append, clock=clock)
pa = wake_marker.marker_path(home, 4000, "alice")
a1 = w.answer("alice")
check("writer: the answer carries boot, seq 1 and the fresh count", a1 == {"boot": w.boot, "seq": 1, "unread": 2}, a1)
check("writer: the file holds the same value", read_marker(pa) == (w.boot, 1, 2, "[dm] 2 unread · from: x"))
sample.counts["alice"] = 5
a2 = w.answer("alice")
check("writer: a second answer is counted again (fresh, not cached), seq +1", a2 == {"boot": w.boot, "seq": 2, "unread": 5} and read_marker(pa)[1:3] == (2, 5))
check("writer: the last value is updated with the write", w.last("alice") == (2, 5))
w.round()
check("writer: a round writes each live node, seq +1 per write", read_marker(pa)[1] == 3 and w.last("alice") == (3, 5))
w.answer("bob")
w.round()
check("writer: nodes count separately", read_marker(wake_marker.marker_path(home, 4000, "bob"))[1] == 2 and read_marker(pa)[1] == 4)
mode_file = os.stat(pa).st_mode & 0o777
mode_dir = os.stat(os.path.dirname(pa)).st_mode & 0o777
mode_wake = os.stat(os.path.join(home, "wake")).st_mode & 0o777
check("writer: file 0600, port directory 0700, wake directory 0700", (mode_file, mode_dir, mode_wake) == (0o600, 0o700, 0o700), f"{mode_file:o} {mode_dir:o} {mode_wake:o}")
check("writer: no temp file is left behind", all(not n.endswith(".tmp") for n in os.listdir(os.path.dirname(pa))))

clock.now = wake_marker.LEAN_REGISTRATION_SEC - 1
w.round()
seq_before = read_marker(pa)[1]
clock.now = wake_marker.LEAN_REGISTRATION_SEC + 1
w.round()
check("writer: a registration that is not renewed expires; the file stops moving", read_marker(pa)[1] == seq_before and w.registered() == [], f"{seq_before} {read_marker(pa)[1]}")
w.answer("alice")
check("writer: an answer registers the node again", w.registered() == ["alice"] and read_marker(pa)[1] == seq_before + 1)

# exception in a round: logged once, the other nodes go on, the failing node's seq does not rise
home = fresh_dir("failing")
logs = []
sample = Counts(alice=1, bob=1)
w = wake_marker.LeanMarkers(home, 4000, sample, log=logs.append, clock=Clock())
w.answer("alice")
w.answer("bob")
sample.failing = {"alice"}
before = {n: read_marker(wake_marker.marker_path(home, 4000, n))[1] for n in ("alice", "bob")}
w.round()
after = {n: read_marker(wake_marker.marker_path(home, 4000, n))[1] for n in ("alice", "bob")}
check("round exception: one log line naming the exception kind and the node count", len(logs) == 1 and "OSError" in logs[0] and "1 node" in logs[0], logs)
check("round exception: the failing node's seq stays, the other node's rises", after["alice"] == before["alice"] and after["bob"] == before["bob"] + 1, f"{before} {after}")
sample.failing = set()
w.round()
check("round exception: the next round writes again, seq +1", read_marker(wake_marker.marker_path(home, 4000, "alice"))[1] == before["alice"] + 1 and len(logs) == 1)
try:
    sample.failing = {"alice"}
    w.answer("alice")
    raised = False
except OSError:
    raised = True
check("answer: a failing count is not answered with a made-up value", raised)

# 13. node ids that look like paths
home = fresh_dir("names2")
outside = fresh_dir("outside")
w = wake_marker.LeanMarkers(home, 4000, Counts(), log=lambda line: None, clock=Clock())
for node in ("../x", "a/b", "", "..", os.path.join(outside, "z")):
    w.answer(node)
files = [os.path.join(d, f) for d, _, fs in os.walk(home) for f in fs]
dirs = sorted(os.path.relpath(d, home) for d, _, _ in os.walk(home))
check("13: path-like node ids write only inside wake/<port>", len(files) == 5 and all(os.path.dirname(f) == os.path.join(home, "wake", "4000") for f in files) and dirs == [".", "wake", os.path.join("wake", "4000")], f"{dirs} {len(files)}")
check("13: nothing was written outside", os.listdir(outside) == [])

# 14. links
for label, setup in (("wake directory is a link", "wake"), ("port directory is a link", "port")):
    home = fresh_dir("link")
    outside = fresh_dir("target")
    logs = []
    w = wake_marker.LeanMarkers(home, 4000, Counts(alice=1), log=logs.append, clock=Clock())
    if setup == "wake":
        os.symlink(outside, os.path.join(home, "wake"))
    else:
        os.mkdir(os.path.join(home, "wake"), 0o700)
        os.symlink(outside, os.path.join(home, "wake", "4000"))
    got = w.answer("alice")
    w.round()
    check(f"14: {label} -> not written, no answer value, a log line", got is None and os.listdir(outside) == [] and len(logs) >= 1, f"{got} {os.listdir(outside)} {logs}")
home = fresh_dir("linkmany")
outside = fresh_dir("targetmany")
os.symlink(outside, os.path.join(home, "wake"))
logs = []
many = {f"n{i}": i for i in range(5)}
w = wake_marker.LeanMarkers(home, 4000, Counts(**many), log=logs.append, clock=Clock())
for node in many:
    w.answer(node)
logs.clear()
rounds = 3
for _ in range(rounds):
    w.round()
check("14: link folder with several nodes -> one log line per round, naming the node count", len(logs) == rounds and all(f"{len(many)} node(s)" in line for line in logs) and os.listdir(outside) == [], logs)
home = os.path.join(fresh_dir("gone"), "missing", "home")
logs = []
w = wake_marker.LeanMarkers(home, 4000, Counts(alice=1), log=logs.append, clock=Clock())
try:
    got, raised = w.answer("alice"), None
except Exception as e:
    got, raised = None, e
check("14: a home that cannot be created -> no answer value, no exception, a log line", raised is None and got is None and len(logs) == 1, f"{raised!r} {logs}")
home = fresh_dir("link2")
outside = fresh_dir("target2")
keep = os.path.join(outside, "keep")
with open(keep, "w") as fh:
    fh.write("KEEP")
w = wake_marker.LeanMarkers(home, 4000, Counts(alice=1), log=lambda line: None, clock=Clock())
w.answer("alice")
target = wake_marker.marker_path(home, 4000, "alice")
os.unlink(target)
os.symlink(keep, target)
w.answer("alice")
check("14: a target name that is a link is replaced by a file; the link target is unchanged", open(keep).read() == "KEEP" and not os.path.islink(target) and read_marker(target) is not None)

# 17. two ports, one home
home = fresh_dir("ports")
w1 = wake_marker.LeanMarkers(home, 1111, Counts(alice=1), log=print, clock=Clock())
w2 = wake_marker.LeanMarkers(home, 2222, Counts(alice=7), log=print, clock=Clock())
w1.answer("alice")
w2.answer("alice")
p1, p2 = wake_marker.marker_path(home, 1111, "alice"), wake_marker.marker_path(home, 2222, "alice")
check("17: two ports -> two directories that do not overwrite each other", p1 != p2 and read_marker(p1)[2] == 1 and read_marker(p2)[2] == 7 and read_marker(p1)[0] != read_marker(p2)[0])

# atomic replace and one lock
home = fresh_dir("atomic")
sample = Counts(alice=3)
w = wake_marker.LeanMarkers(home, 4000, sample, log=print, clock=Clock())
w.answer("alice")
path = wake_marker.marker_path(home, 4000, "alice")
stop = threading.Event()
bad = []


def reader():
    while not stop.is_set():
        try:
            text = open(path, encoding="utf-8").read()
        except OSError as e:
            bad.append(("open", type(e).__name__))
            continue
        if wake_marker.parse_marker(text) is None:
            bad.append(("parse", text))


answers = []
threads = [threading.Thread(target=reader) for _ in range(3)]
for t in threads:
    t.start()
workers = [threading.Thread(target=lambda: [answers.append(w.answer("alice")["seq"]) for _ in range(100)]) for _ in range(3)]
rounder = threading.Thread(target=lambda: [w.round() for _ in range(100)])
for t in workers + [rounder]:
    t.start()
for t in workers + [rounder]:
    t.join()
stop.set()
for t in threads:
    t.join()
check("atomic: readers never saw a missing file or a half line during 400 writes", bad == [], bad[:2])
check("one lock: 300 concurrent answers got 300 different seq values, and the file ends at the highest", len(set(answers)) == 300 and read_marker(path)[1] == w.last("alice")[0] and w.last("alice")[0] >= max(answers))

# the writer thread
home = fresh_dir("thread")
sample = Counts(alice=1)
saved = wake_marker.LEAN_CHECK_SEC
wake_marker.LEAN_CHECK_SEC = 0.05
try:
    w = wake_marker.LeanMarkers(home, 4000, sample, log=print)
    w.answer("alice")
    thread, stop = w.start()
    time.sleep(0.5)
    first = read_marker(wake_marker.marker_path(home, 4000, "alice"))[1]
    sample.counts["alice"] = 4
    time.sleep(0.4)
    last = read_marker(wake_marker.marker_path(home, 4000, "alice"))
    stop.set()
    thread.join(2)
finally:
    wake_marker.LEAN_CHECK_SEC = saved
check("thread: it is a daemon thread that writes rounds on its own and follows the count", thread.daemon and first >= 3 and last[2] == 4 and not thread.is_alive(), f"{first} {last}")


# 3. the shell wait
SH = wake_marker.SHELL_PATH
SCRIPT = wake_marker.script_path()
TOOLS = fresh_dir("tools")
BOOT = "b0b0"
HAND = [os.path.join(TOOLS, "handback")]
with open(HAND[0], "w") as fh:
    fh.write('#!/bin/sh\necho "HANDBACK $*"\n')
os.chmod(HAND[0], 0o755)


def put_marker(path, boot, seq, unread, ring="[dm] x unread · from: x"):
    tmp = path + ".w"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(wake_marker.marker_line(boot, seq, unread, ring))
    os.replace(tmp, path)


def shell_args(marker, seq0, base, check_sec="0.05", stale="3", recheck="40", version=None):
    return [SH, SCRIPT, marker, BOOT, str(seq0), str(base), check_sec, stale, recheck, version or wake_marker.MARKER_VERSION, "--"] + HAND


def run_shell(marker, seq0, base, env=None, timeout=20, **kw):
    r = subprocess.run(shell_args(marker, seq0, base, **kw), capture_output=True, text=True, timeout=timeout, env=env)
    return r.returncode, r.stdout.strip()


def fake_path_with_swap(dates, call, src, dst):
    """Like fake_path, and on the given call number also copies src over dst (a marker changing between two checks); returns the environment."""
    env = fake_path(dates)
    d = env["PATH"].split(os.pathsep)[0]
    with open(os.path.join(d, "date"), "a") as fh:
        fh.write(f'[ "$(cat "{d}/count")" -eq {call} ] && cp "{src}" "{dst}.s" && mv "{dst}.s" "{dst}"\nexit 0\n')
    return env


def fake_path(dates):
    """A directory holding a `date` that prints the given epoch seconds one per call (the last one repeats); returns the environment."""
    d = fresh_dir("fakedate")
    with open(os.path.join(d, "values"), "w") as fh:
        fh.write("\n".join(str(v) for v in dates) + "\n")
    with open(os.path.join(d, "count"), "w") as fh:
        fh.write("0")
    script = f'#!/bin/sh\nn=$(cat "{d}/count")\nn=$((n + 1))\necho $n > "{d}/count"\ntotal=$(wc -l < "{d}/values")\n[ "$n" -gt "$total" ] && n=$total\nsed -n "${{n}}p" "{d}/values"\n'
    with open(os.path.join(d, "date"), "w") as fh:
        fh.write(script)
    os.chmod(os.path.join(d, "date"), 0o755)
    return dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"])


marker = os.path.join(fresh_dir("sh"), "m")
RING = "[dm] 9 unread · from: zed"

# 12. one table through wake.decide and the real shell
rows = [(0, 1), (1, 1), (2, 2), (5, 0), (0, 0), (3, 4), (4, 3), (1, 2), (10, 9), (0, 100), (7, 0), (2, 1), (1, 3)]
same = True
detail = []
for base, obs in rows:
    wake_ok, new_base = wake.decide(base, obs)
    put_marker(marker, BOOT, 11, obs, RING)
    rc, out = run_shell(marker, 10, base, recheck="2")
    ok = (rc, out) == (0, RING) if wake_ok else rc == 0 and out.startswith(f"HANDBACK --resume-base {new_base} --stale-wall ")
    if not ok:
        same = False
        detail.append((base, obs, rc, out))
check(f"12: wake.decide and the shell agree on all {len(rows)} rows (wake, and the base the shell hands back)", same, detail[:3])

# 1. the order counter-example, in one run: seq 9 and 10 are not above seq0 = 10, 11 with the base count is no wake, 12 with more wakes
put_marker(marker, BOOT, 9, 5, RING)
proc = subprocess.Popen(shell_args(marker, 10, 4, check_sec="0.1", recheck="400", stale="400"), stdout=subprocess.PIPE, text=True)
steps = [(0.35, (10, 5)), (0.35, (11, 4)), (0.35, (11, 3)), (0.35, (12, 4))]
woke_early = False
for pause, (seq, unread) in steps:
    time.sleep(pause)
    woke_early = woke_early or proc.poll() is not None
    put_marker(marker, BOOT, seq, unread, RING)
    time.sleep(0.05)
check("1: seq 9 and 10 with 5 do not wake, seq 11 with 4 does not wake, the base follows 3 down, then 12 with 4 wakes", not woke_early)
try:
    out, _ = proc.communicate(timeout=5)
except subprocess.TimeoutExpired:
    proc.kill()
    out, _ = proc.communicate()
check("1: the wake prints the ring line and exits 0", proc.returncode == 0 and out.strip() == RING, f"{proc.returncode} {out!r}")

put_marker(marker, BOOT, 12, 5, RING)
proc = subprocess.Popen(shell_args(marker, 10, 4, check_sec="0.1", recheck="400", stale="400"), stdout=subprocess.PIPE, text=True)
proc.wait(timeout=5)
check("1: seq 12 with 5 (base 4) wakes at once", proc.returncode == 0 and proc.stdout.read().strip() == RING)

# boot, stale, malformed, missing, version
put_marker(marker, "other", 50, 9, RING)
rc, out = run_shell(marker, 10, 4)
check("boot: a different boot is handed back at once, with the base and the time since the last seq change", rc == 0 and out.startswith("HANDBACK --resume-base 4 --stale-wall ") and out.endswith("--stale-checks 0"), out)
put_marker(marker, BOOT, 10, 9, RING)
rc, out = run_shell(marker, 10, 4)
check("stale: seq unchanged for the stale count -> handed back with the checks counted and a small wall delta", rc == 0 and out.startswith("HANDBACK --resume-base 4 --stale-wall ") and out.endswith("--stale-checks 3"), out)
os.unlink(marker)
rc, out = run_shell(marker, 10, 4)
check("missing file counts as no change -> stale hand-back", out.startswith("HANDBACK --resume-base 4 --stale-wall") and "--clock-unreliable" not in out, out)
for label, text in (("garbled line", "garbage\n"), ("other version", "v3 b0b0 11 9 ring\n"), ("seq not a number", "v4 b0b0 x 9 ring\n"), ("no ring", "v4 b0b0 11 9\n")):
    with open(marker, "w") as fh:
        fh.write(text)
    rc, out = run_shell(marker, 10, 4)
    check(f"{label}: never wakes, handed back as stale", out.startswith("HANDBACK --resume-base 4 --stale-wall") and out.endswith("--stale-checks 3"), out)
put_marker(marker, BOOT, 11, 9, RING)
rc, out = run_shell(marker, 10, 9, stale="40", recheck="3")
check("recheck: handed back after the recheck count, the base kept, with the time since the last seq change", rc == 0 and out.startswith("HANDBACK --resume-base 9 --stale-wall ") and out.endswith("--stale-checks 2"), out)
rc, out = run_shell(marker, 10, 12, stale="40", recheck="3")
check("recheck: a lower count lowers the base that is handed back", rc == 0 and out.startswith("HANDBACK --resume-base 9 --stale-wall "), out)
rc, out = run_shell(marker, 10, 9, stale="5", recheck="2", env=fake_path([1000, 1002, 1004]))
check("recheck before stale: the hand-back still carries the wall time since the last seq change, so the deadline applies", out == "HANDBACK --resume-base 9 --stale-wall 2 --stale-checks 1", out)

# 27 / 28 / 29. the wall clock
put_marker(marker, BOOT, 10, 4, RING)
rc, out = run_shell(marker, 10, 4, env=fake_path([1000, 1002, 1004, 949, 951, 953, 955]), stale="5")
check("27: a reading that drops 55 s sets the clock flag in the stale hand-back", out.endswith("--stale-checks 5 --clock-unreliable"), out)
rc, out = run_shell(marker, 10, 4, env=fake_path([1000, 1002, 1004, 1006, 1008, 1010]), stale="5")
check("28: readings that never drop leave the flag off; the wall delta is what the clock showed", out == "HANDBACK --resume-base 4 --stale-wall 10 --stale-checks 5", out)
rc, out = run_shell(marker, 10, 4, env=fake_path([1000, 1002, 1002, 1002, 1003, 1004]), stale="5")
check("28: equal readings are not a drop", "--clock-unreliable" not in out, out)
rc, out = run_shell(marker, 10, 4, env=fake_path([1000, 1002, 1004, 1006, 1008, 1100]), stale="5")
check("29: a jump forward gives a wall delta above the deadline", out.startswith("HANDBACK --resume-base 4 --stale-wall 100 ") and wake_marker.stale_elapsed(100, 5) >= wake_marker.LEAN_EXIT_DEADLINE_SEC, out)
moved = marker + ".moved"
put_marker(moved, BOOT, 11, 4, RING)
put_marker(marker, BOOT, 10, 4, RING)
rc, out = run_shell(marker, 10, 4, env=fake_path_with_swap([1000, 1002, 949, 951, 953, 955, 957, 959, 961], 4, moved, marker), stale="5")
check("L36 window: a drop before a later seq change does not mark the stale window after it", rc == 0 and "--clock-unreliable" not in out and out.endswith("--stale-checks 5"), out)
rc, out = run_shell(marker, 10, 4, env=fake_path([1000, "x", "y", "z", "w", "v"]), stale="5")
check("28: a reading that is not a number sets the flag", "--clock-unreliable" in out, out)

# interrupt
put_marker(marker, BOOT, 10, 4, RING)
proc = subprocess.Popen(shell_args(marker, 10, 4, check_sec="0.1", stale="900", recheck="900"), stdout=subprocess.PIPE, text=True)
time.sleep(0.5)
proc.send_signal(signal.SIGINT)
try:
    proc.wait(timeout=5)
except subprocess.TimeoutExpired:
    proc.kill()
    proc.wait()
check("Ctrl-C: the shell exits 130", proc.returncode == 130, proc.returncode)
proc.stdout.close()

# script is shipped
with open(os.path.join(ROOT, "pyproject.toml")) as fh:
    check("package data lists the shell script", wake_marker.SHELL_SCRIPT in fh.read())

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
