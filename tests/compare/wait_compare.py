#!/usr/bin/env python3
"""Compare `wait` and `attach` of the Python and of the Rust `tabc`.

1. A server that gives answers made beforehand and writes the wake marker at set times: each scene
   runs with both commands at the same time. The exit code, both outputs and the requests must be
   the same, and the end may not differ by more than TIME_SLACK_SEC (--renew: RENEW_SLACK_SEC).
2. Both real servers: a letter that comes while a command waits, also after tabd was started anew.
3. What only the Rust command does: the signal that ends it (S3-D19).

Allowed: another reason for the same refusal (S3-D15), and no hidden options (S3-D8).

A marker that goes on for the 300 seconds after which tabd is asked again is a scene of its own,
which takes that long: --renew.

Exit codes: 0 all hold, 1 a difference, 2 could not be measured.

Run: python3 tests/compare/wait_compare.py [--renew]
"""

import concurrent.futures
import dataclasses
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

import harness
import server_harness
from client_compare import state_home
from client_sides import PYTHON, RUST, Fixed, Seen, answered, environment, plain, problem_of, run
from reads_compare import PREPARATION, Side
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
WORKERS = 64
END_LIMIT_SEC = 100
RENEW_LIMIT_SEC = 360
TIME_SLACK_SEC = 1.9  # less than the shortest time between two looks
RENEW_SLACK_SEC = 150 * 0.05  # 150 sleeps, each of which may last that much longer
AFTER_LAST_SEC = 0.7
RING = "[dm] {} unread · from: gus"
HANG = b"hang"
NO_KEY = re.compile(r"\Await refused: no (?:signing )?key for .*")


def marker(boot, seq, unread, ring=None):
    return f"v4 {boot} {seq} {unread} {ring or RING.format(unread)}\n"


def counts(unopened, opened=0, ring=None, lean=None):
    """An answer of /status."""
    body = {"node": "a", "by_state": {"ACCEPTED": unopened, "CLAIMED": 0, "INJECTED": opened}}
    if ring is not False:
        body["ring"] = ring or RING.format(unopened)
    if lean is not None:
        body["lean"] = dict(zip(("boot", "seq", "unread"), lean))
    return answered(200, body)


@dataclass(frozen=True)
class Turn:
    """One answer. `writes`: (seconds after the request, text or None for no file) of the marker;
    those at 0 are there before the answer goes out."""

    raw: bytes
    writes: tuple = ()


@dataclass(frozen=True)
class Scene:
    """The last turn is given again and again, unless `ends`: then the command is ended after it."""

    args: tuple
    turns: tuple
    ends: bool = False
    limit: float = END_LIMIT_SEC
    env: dict = field(default_factory=dict)


def usual(count, seq=5, boot="b1", later=(), unread=None):
    """A turn that names a marker and writes it, and writes it again later."""
    unread = count if unread is None else unread
    return Turn(counts(count, lean=(boot, seq, unread)), ((0, marker(boot, seq, unread)), *later))


def beating(first, last, unread, boot="b1", start=0.0, seq=100):
    """Markers that go on, one each second."""
    return tuple((start + n, marker(boot, seq + n, unread)) for n in range(first, last))


def scenes():
    """{name: scene}."""
    fast = ("wait", "--node", "a", "--every", "2")
    lean = ("wait", "--node", "a")
    fail = Turn(answered(500, {}))
    no = Turn(answered(403, {"error": "x"}))
    found = {
        "a rise": Scene(fast, (Turn(counts(1)), Turn(counts(1)), Turn(counts(3)))),
        "mail that is there": Scene((*fast, "--wake-on-existing"), (Turn(counts(2)),)),
        "none there, then some": Scene((*fast, "--wake-on-existing"), (Turn(counts(0)), Turn(counts(1)))),
        "a fall, then a rise": Scene(fast, tuple(Turn(counts(n)) for n in (3, 1, 2))),
        "opened mail does not count": Scene(fast, (Turn(counts(1)), Turn(counts(1, 5)), Turn(counts(2)))),
        "--follow": Scene((*fast, "--follow"), (*(Turn(counts(n)) for n in (1, 2, 2, 5, 0, 1)), no)),
        "--follow with usual options": Scene((*lean, "--follow", "--wake-on-existing"), (usual(1), no)),
        "failures in a row": Scene((*fast, "--max-failures", "2"), (Turn(counts(1)), fail, Turn(counts(1)), fail, Turn(b""))),
        "one failure is the most": Scene((*fast, "--max-failures", "1"), (fail,)),
        "failures of several kinds": Scene((*fast, "--max-failures", "5"), tuple(Turn(raw) for raw in (answered(200, b"<"), answered(200, {}), answered(404, {"error": "x"}), answered(200, []), answered(503, b"<")))),
        "five failures with usual options": Scene(lean, (fail,)),
        "no lean field": Scene(lean, (Turn(counts(1)), Turn(counts(2)))),
        "a lean field that is none": Scene(lean, (Turn(counts(1, lean=("b 1", 1, 1))), Turn(counts(2)))),
        "lean counts otherwise": Scene((*lean, "--wake-on-existing"), (usual(0, unread=2),)),
        "no marker file": Scene(lean, (Turn(counts(1, lean=("b1", 5, 1))), Turn(counts(2, lean=("b1", 6, 2))))),
        "a marker of before": Scene(lean, (Turn(counts(1, lean=("b1", 5, 1)), ((0, marker("b1", 4, 1)),)), Turn(counts(2)))),
        "a marker of another start": Scene(lean, (Turn(counts(1, lean=("b1", 5, 1)), ((0, marker("b2", 9, 1)),)), Turn(counts(2)))),
        "the marker rises": Scene(lean, (usual(1, later=(*beating(1, 5, 1), (5.2, marker("b1", 200, 2)))),)),
        "the marker is there with mail": Scene((*lean, "--wake-on-existing"), (usual(2),)),
        "the marker falls, then rises": Scene(lean, (usual(3, later=((3, marker("b1", 6, 0)), (7, marker("b1", 7, 1)))),)),
        "a ring with spaces": Scene(lean, (usual(0, later=((3, marker("b1", 6, 1, "a  b c")),)),)),
        "another start, more mail": Scene(lean, (usual(1, later=((3, marker("b2", 1, 1)),)), usual(2, 2, "b2"))),
        "another start, the same mail": Scene(lean, (usual(1, later=((3, marker("b2", 1, 1)),)), usual(1, 2, "b2", ((3, marker("b2", 3, 2)),)))),
        "another start, less mail": Scene(lean, (usual(3, later=((3, marker("b2", 1, 1)),)), usual(1, 2, "b2", ((3, marker("b2", 3, 2)),)))),
        "another start without lean": Scene(lean, (usual(1, later=((3, marker("b2", 1, 1)),)), Turn(counts(1)), Turn(counts(2)))),
        "another start that fails, then not": Scene(lean, (usual(1, later=((3, marker("b2", 1, 1)),)), fail, usual(2, 2, "b2"))),
        "another start that refuses": Scene(lean, (usual(1, later=((3, marker("b2", 1, 1)),)), no)),
        "the marker stands still": Scene(lean, (usual(1, later=((3, marker("b1", 6, 1)),)), usual(2, 7))),
        "the marker is gone": Scene(lean, (usual(1, later=((3, None),)), usual(2, 7))),
        "the marker is broken": Scene(lean, (usual(1, later=((3, "v4 b1\n"),)), usual(2, 7))),
        "still, then no good answer": Scene(lean, (usual(1), fail)),
        "still, then no end of an answer": Scene(lean, (usual(1), Turn(HANG))),
        "still, then half an answer": Scene(lean, (usual(1), Turn(counts(1)[:-9]))),
        "attach": Scene(("attach", "--node", "a", "--every", "2"), attached(), ends=True),
        "attach, a short time between": Scene(("attach", "--node", "a", "--every", "-3"), attached()[:4], ends=True),
        "attach, refused first": Scene(("attach", "--node", "a", "--every", "2"), attached()[4:], ends=True),
    }
    rings = {"blank": " ", "of two lines": "a\nb", "hidden": "a\u202eb", "longest": "가" * 500, "too long": "가" * 501, "missing": False, "a number": 5}
    found |= {f"a ring that is {name}": Scene((*fast, "--wake-on-existing"), (Turn(counts(2, ring=ring)),)) for name, ring in rings.items()}
    for code, body in ((400, {}), (401, {}), (403, b"<"), (404, {"error": "not found"})):
        found[f"refused {code}"] = Scene(fast, (Turn(answered(code, body)),))
    lines = [("--every", every) for every in ("1.99", "2.0", "600", "600.1", "nan", "inf", "-1", "x", "", " 2 ", "2e0", "0x2")]
    lines += [("--max-failures", most) for most in ("0", "1", "100", "101", "-1", "1.5", "x")]
    lines += [("--every", "1", "--max-failures", "0"), ("--every", "10.0"), ("--max-failures", "05"), ("--follow=1",), ("word",), ("--wake",), ("--node", "nobody"), ("--node", "nobody", "--every", "1"), ("--node", "a/b"), ("--node", ""), ("--node", " a "), ("--every", "1", "--node", "")]
    found |= {f"wait {line}": Scene(("wait", "--node", "a", *line), (no,)) for line in lines}
    found["no node"] = Scene(("wait",), (no,))
    found["no node, a wrong time"] = Scene(("wait", "--every", "1"), (no,))
    found["the node of the environment"] = Scene(("wait",), (no,), env={"TABC_NODE": "a"})
    found["a tabd that is not there"] = Scene((*fast, "--max-failures", "2"), (), env={"TABC_BUS_URL": "http://127.0.0.1:1"})
    found |= {f"attach {line}": Scene(("attach", *line), attached()[:2], ends=line[:2] == ("--node", "a") and line[-1] != "x") for line in ((), ("--node", ""), ("--node", "a/b"), ("--node", "a", "--every", "x"), ("--node", "a"), ("--node", "a", "--every", "1.5"[:1]))}
    return found


def attached():
    """Turns of `attach`: a heartbeat and what is new, again and again."""
    beat = Turn(answered(200, {"ok": True, "msg": "x"}))
    title = {"id": "01234567-89ab-4def-8123-456789abcdef", "priority": "normal", "subject": "제목", "from": "gus", "state": "ACCEPTED"}
    new = Turn(answered(200, {"messages": [title, {**title, "state": "INJECTED"}]}))
    none = Turn(answered(200, {"messages": []}))
    refusal = Turn(answered(403, {"error": "x"}))
    gone = Turn(b"")
    return (beat, none, beat, new, beat, refusal, beat, Turn(answered(500, {})), beat, none, gone, beat, new, beat, gone, beat, refusal, beat, new)


class Script:
    """Gives the turns of a scene in order and writes the marker of node a."""

    def __init__(self, scene, home):
        self.scene, self.home = scene, home
        self.at, self.timers = 0, []
        self.over, self.last = threading.Event(), threading.Event()
        self.path = None

    def __call__(self, *_):
        turn = self.scene.turns[min(self.at, len(self.scene.turns) - 1)]
        self.at += 1
        for timer in self.timers:
            timer.cancel()
        self.timers = []
        for after, text in turn.writes:
            if after == 0:
                self._write(text)
                continue
            self.timers.append(threading.Timer(after, self._write, (text,)))
            self.timers[-1].start()
        if self.scene.ends and self.at == len(self.scene.turns):
            self.last.set()
        if turn.raw is HANG:
            self.over.wait()
            return b""
        return turn.raw

    def _write(self, text):
        if text is None:
            os.remove(self.path)
            return
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        new = f"{self.path}.{threading.get_ident()}.tmp"
        with open(new, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(new, self.path)

    def end(self):
        self.over.set()
        for timer in self.timers:
            timer.cancel()


def play(work, name, scene, command):
    """(what one command gave, seconds to its end)."""
    home = state_home(work, name)
    script = Script(scene, home)
    with Fixed(script) as server:
        port = server.url.rsplit(":", 1)[1]
        script.path = os.path.join(home, "wake", port, hashlib.sha256(b"a").hexdigest()[:32])
        env = environment(home, server.url, PYTHONUNBUFFERED="1", **{"DOORBELL_SPOOL": None, **scene.env})
        began = time.monotonic()
        process = subprocess.Popen([*command, *scene.args], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if scene.ends:
                if not script.last.wait(scene.limit):
                    raise harness.Unmeasured(f"{name}: only {script.at} requests")
                time.sleep(AFTER_LAST_SEC)
                process.kill()
            out, err = process.communicate(timeout=scene.limit)
        except subprocess.TimeoutExpired as e:
            raise harness.Unmeasured(f"{name}: no end within {scene.limit}s") from e
        finally:
            process.kill()
            process.wait()
            script.end()
        took = time.monotonic() - began
    requests = [(first.split(" ")[:2], headers["x-node"], json.loads(body) if body else None) for first, headers, body in server.got]
    out, err = (text.decode("utf-8").replace(home, "<home>").replace(port, "<port>") for text in (out, err))
    return Seen(process.returncode, NO_KEY.sub("wait refused: <no key>", out), err, requests), took


def scene_case(work, number, name, scene, pool):
    """(name, problem) of one scene with both commands."""
    runs = [pool.submit(play, work, f"{number}-{which}", scene, command) for which, command in (("python", PYTHON), ("rust", RUST))]
    return name, runs


def scene_problem(runs, slack=TIME_SLACK_SEC):
    (python, python_took), (rust, rust_took) = (one.result() for one in runs)
    problem = problem_of(python, rust)
    if not problem and abs(python_took - rust_took) > slack:
        return f"python ended after {python_took:.1f}s, rust after {rust_took:.1f}s"
    return problem


def real_wait(prepared, work, server, is_rust, command, is_new_start):
    """What `wait` printed for a letter that came while it waited, with a real tabd."""
    name = f"real-{server.name}-{os.path.basename(command[0])}-{is_new_start}"
    side = Side(prepared, os.path.join(work, name), server, is_rust, seeded=False)
    world = side.world
    world.epoch = int(time.time())
    with side.serving():
        env = environment(world.home, f"http://127.0.0.1:{world.port}", TABC_DB=world.db)
        process = subprocess.Popen([*command, "wait", "--node", "b"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            time.sleep(3)
            if is_new_start:
                old = world.proc
                server_harness.stop(old)
                with open(world.log, "ab") as log:
                    world.proc = subprocess.Popen(old.args, cwd=world.dir, env=world._env(server, "server", world.server_env), stdout=log, stderr=log)
                server_harness.wait_until_ready(world.proc, world.port, world.log, time.time() + 20)
                time.sleep(5)
            if process.poll() is not None:
                return name, f"ended before the letter came: {process.communicate()}"
            sent = run(PYTHON, ("send", "--sender", "c", "--to", "b", "--subject", "s", "--body", "t"), env)
            if sent[0] != 0:
                raise harness.Unmeasured(f"{name}: the letter was not sent: {sent}")
            out, err = process.communicate(timeout=30)
        finally:
            process.kill()
            process.wait()
    got = (sent[0], process.returncode, err, bool(re.fullmatch(r"\[dm\] \d+ unread · from: [ac]\n", out.decode())))
    return name, "" if got == (0, 0, b"", True) else f"{got} {out} {sent}"


def signal_case(work):
    """S3-D19: Ctrl-C ends the Rust command by the signal."""
    home = state_home(work, "signal")
    scene = Scene((), (Turn(counts(1)),))
    with Fixed(Script(scene, home)) as server:
        process = subprocess.Popen([*RUST, "wait", "--node", "a"], env=environment(home, server.url), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(1)
        process.send_signal(signal.SIGINT)
        got = (*process.communicate(timeout=5), process.returncode)
    return "S3-D19: a signal", "" if got == (b"", b"", -signal.SIGINT) else f"{got}"


def main():
    for name in ("tabc", "tabd"):
        if not os.path.isfile(program(name)):
            print(f"no {name} built: cargo build --manifest-path rust/Cargo.toml")
            return EXIT_UNMEASURED
    is_renew = sys.argv[1:] == ["--renew"]
    if sys.argv[1:] and not is_renew:
        print(__doc__)
        return EXIT_UNMEASURED
    try:
        with tempfile.TemporaryDirectory(prefix="tabc-wait-compare-") as made, concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            work = os.path.realpath(made)
            harness.use_fake_tools(work, "#!/bin/sh\nexit 1\n")
            if is_renew:
                turns = (usual(1, later=beating(1, 320, 1)), usual(1, 900, later=((3, marker("b1", 901, 2)),)))
                played = {"tabd is asked again": Scene(("wait", "--node", "a"), turns, limit=RENEW_LIMIT_SEC)}
            else:
                played = scenes()
            started = [scene_case(work, number, name, scene, pool) for number, (name, scene) in enumerate(played.items())]
            real = []
            if not is_renew:
                python = harness.python_build("python", ROOT)
                rust = harness.Build("rust", (program("tabd"),), RUST)
                prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
                real = [pool.submit(real_wait, prepared, work, server, is_rust, command, is_new) for server, is_rust in ((python, False), (rust, True)) for command in (PYTHON, RUST) for is_new in (False, True)]
                real.append(pool.submit(signal_case, work))
            found = [(name, scene_problem(runs, RENEW_SLACK_SEC if is_renew else TIME_SLACK_SEC)) for name, runs in started] + [one.result() for one in real]
    except harness.Unmeasured as e:
        print(f"could not be measured: {e}")
        return EXIT_UNMEASURED
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"  {name}\n      {problem}")
    if wrong:
        print(f"RESULT: {len(wrong)} of {len(found)} do not hold")
        return EXIT_WRONG
    print(f"RESULT: all {len(found)} hold")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
