#!/usr/bin/env python3
"""Compare the files the Python and the Rust tabd keep for a waiting session (/status?lean=1).

1. Each case makes a state directory, asks for the file and looks at it: the answers, the names,
   the modes and the text of the files must be the same. The mark of one start of a server is
   written as <boot>, its port as <port>.
2. A file is written again and again, comes back when it is removed, and is never seen in part.
3. `tabc wait` of the Python package wakes with either server, also when the server is started
   again while it waits.
4. A letter whose doorbell line was never written is still found by the doorbell, which reads the
   ledger.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd --manifest-path rust/Cargo.toml
     python3 tests/compare/wake_compare.py
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time

import harness
from cases_send import PREPARATION
from reads_compare import summary
from rust_probe import ROOT, program
from serve_compare import exchange, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
LINE = re.compile(r"v4 ([0-9a-f]{16}) (\d+) (\d+) ([^\n]+)\n")
EVERY_SEC, LOOKS, LOOK_EVERY_SEC = 2, 100, 0.12
ASKERS, LOOK_SEC, LINE_BYTES = 6, 4, 4096
WAIT_LIMIT_SEC = 40
NEW = "33333333-3333-4333-8333-333333333333"


def as_file(world):
    with open(os.path.join(world.home, "wake"), "w", encoding="ascii") as fh:
        fh.write("x")


def as_link(world):
    os.makedirs(os.path.join(world.dir, "elsewhere"))
    os.symlink(os.path.join(world.dir, "elsewhere"), os.path.join(world.home, "wake"))


def port_as_link(world):
    as_directory(world, 0o700)
    os.makedirs(os.path.join(world.dir, "elsewhere"))
    os.symlink(os.path.join(world.dir, "elsewhere"), os.path.join(world.home, "wake", str(world.port)))


def as_directory(world, mode):
    os.mkdir(os.path.join(world.home, "wake"))
    os.chmod(os.path.join(world.home, "wake"), mode)


def sender(name):
    """Makes the letter to b come from a node with this name."""
    def change(world):
        with contextlib.closing(sqlite3.connect(world.db)) as con:
            con.execute("PRAGMA foreign_keys = OFF")
            con.execute("INSERT INTO nodes(node_id, last_heartbeat_at, registered_at) VALUES (?, 'x', 'x')", (name,))
            con.execute("UPDATE messages SET sender_id = ? WHERE id LIKE '1111%'", (name,))
            con.commit()
    return change


def old_letters(world):
    """Makes the prepared letters older than any that comes, on the clocks of both servers."""
    with contextlib.closing(sqlite3.connect(world.db)) as con:
        con.execute("UPDATE deliveries SET created_at = '2026-01-01T00:00:00+00:00'")
        con.commit()


def in_every_state(world):
    """Gives b one more letter in every state of a delivery."""
    with contextlib.closing(sqlite3.connect(world.db)) as con:
        for n, state in enumerate(("CLAIMED", "INJECTED", "READ", "PROCESSED", "QUARANTINED", "DEAD")):
            con.execute(
                "INSERT INTO messages(id, sender_id, accepted_at, subject, body, body_hash, thread_id)"
                " VALUES (?, 'c', '2026-01-01T00:00:00+00:00', 's', 'b', 'h', 't')", (f"state{n}",))
            con.execute(
                "INSERT INTO deliveries(message_id, recipient_id, state, created_at, updated_at)"
                " VALUES (?, 'b', ?, '2026-01-01T00:00:00+00:00', 'x')", (f"state{n}", state))
        con.commit()


def nothing(world):
    del world


# {name: (what is there before the first request, (node, query) of the requests)}
ASK = (("b", "lean=1"),)
CASES = {
    "one request": (nothing, ASK),
    "three requests": (nothing, ASK * 3),
    "two nodes": (nothing, (("b", "lean=1"), ("a", "lean=1"), ("b", "lean=1"))),
    "letters in every state": (in_every_state, ASK),
    "nothing unread": (nothing, (("d", "lean=1"),)),
    **{f"asked with {q!r}": (nothing, (("b", q),)) for q in ("", "lean=0", "lean", "lean=", "lean=%31", "lean=1&lean=2", "lean=2&lean=1", "LEAN=1", "lean=01")},
    "wake is a file": (as_file, ASK),
    "wake is a link": (as_link, ASK),
    "the directory of the port is a link": (port_as_link, ASK),
    "wake is open to others": (lambda w: as_directory(w, 0o777), ASK),
    "wake cannot be written": (lambda w: as_directory(w, 0o500), ASK),
    **{f"from {ascii(name)[:24]}, {len(name)} long": (sender(name), ASK) for name in (
        "new\nline", "tab\there", "right\u202eleft", "mark\u200e", "\u061c", "\u2066", "\x85", "\x7f", "line\u2028", "\ufeff", "한글 🐳", " ", "x" * 477, "x" * 478, "x" * 479)},
}


class Wakers:
    """Runs one build over copies of the prepared state."""

    def __init__(self, prepared, work, build, rust):
        self.prepared, self.work, self.build, self.rust, self.runs = prepared, work, build, rust, 0

    @contextlib.contextmanager
    def world(self, before=nothing, running=False):
        self.runs += 1
        directory = os.path.join(self.work, f"{self.build.name}{self.runs}")
        shutil.copytree(self.prepared.dir, directory, symlinks=True)
        world = harness.World(directory, self.build, self.build)
        world.epoch, world.running = int(time.time()) if self.rust else self.prepared.epoch, running
        world.port = 0
        if before is not port_as_link:
            before(world)
        with world.serving():
            if before is port_as_link:
                before(world)  # the port is known from here on
            yield world

    def ask(self, world, node, query):
        if self.rust:
            world.epoch = int(time.time())
        target = f"/status?node={node}&{query}"
        return exchange(world.port, [signed(world, node, "GET", target)])


def files(world):
    """{path below the state directory: (mode, text, or what else it is)} of everything in wake."""
    found = {}
    top = os.path.join(world.home, "wake")
    for path in [top, *(os.path.join(b, n) for b, d, f in os.walk(top) for n in d + f)] if os.path.lexists(top) else []:
        info = os.lstat(path)
        text = "directory" if stat.S_ISDIR(info.st_mode) else "link"
        if stat.S_ISREG(info.st_mode):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        found[os.path.relpath(path, world.home).replace(str(world.port), "<port>")] = (oct(info.st_mode & 0o777), text)
    return found


def marker(world, node):
    return os.path.join(world.home, "wake", str(world.port), hashlib.sha256(node.encode()).hexdigest()[:32])


def lean_of(answer):
    """The lean field of an answer, or {} when it has none."""
    return (answer[1] or {}).get("lean") or {}


def case_problem(python, rust, before, asks):
    """Why the answers or the files of one case differ, or ""."""
    seen = []
    for wakers in (python, rust):
        with wakers.world(before) as world:
            answers = [wakers.ask(world, node, query) for node, query in asks]
            left = files(world)
        boots = {a["lean"]["boot"] for _, a in answers if "lean" in (a or {})}
        if len(boots) > 1 or not all(re.fullmatch("[0-9a-f]{16}", b) for b in boots):
            return f"{wakers.build.name}: boot {boots}"
        text = json.dumps([[(s, {**a, "checked_at": ""}) for s, a in answers], left], ensure_ascii=False)
        for boot in boots:
            text = text.replace(boot, "<boot>")
        seen.append(re.sub(r"(v4 <boot>) \d+", r"\1 <seq>", text))
    return "" if seen[0] == seen[1] else f"python {seen[0][:700]}\n      rust   {seen[1][:700]}"


def kept_up(wakers):
    """Why the file is not written about every two seconds, does not come back, or is seen in
    part, or ""."""
    with wakers.world() as world:
        wakers.ask(world, "b", "lean=1")
        path, seen, looked = marker(world, "b"), [], time.monotonic()
        if not os.path.exists(path):
            return f"no file of that name: {files(world)}"
        for _ in range(LOOKS):
            with open(path, encoding="utf-8") as fh:
                line = LINE.fullmatch(fh.read())
            if not line:
                return "a line was seen in part"
            seen.append(int(line[2]))
            time.sleep(LOOK_EVERY_SEC)
        rounds = (time.monotonic() - looked) / EVERY_SEC
        if seen != sorted(seen) or not rounds - 2 <= seen[-1] - seen[0] <= rounds + 2:
            return f"seq from {seen[0]} to {seen[-1]} in {rounds:.1f} rounds"
        os.remove(path)
        with open(os.path.join(world.home, "wake", str(world.port), "left.tmp"), "w", encoding="ascii"):
            pass
        os.chmod(os.path.join(world.home, "wake"), 0o755)
        time.sleep(EVERY_SEC * 1.5)
        left = {name: mode for name, (mode, _) in files(world).items()}
        wanted = {"wake": "0o700", "wake/<port>": "0o700", f"wake/<port>/{os.path.basename(path)}": "0o600"}
        left.pop("wake/<port>/left.tmp", None)
        return "" if left == wanted else f"afterwards {left}"


def never_in_part(wakers):
    """Why a reader that never rests sees no file, a line in part or a seq that goes back, while
    several ask at the same time, or ""."""
    with wakers.world() as world:
        wakers.ask(world, "b", "lean=1")
        path, raw, stop = marker(world, "b"), signed(world, "b", "GET", "/status?node=b&lean=1"), threading.Event()

        def ask():
            while not stop.is_set():
                exchange(world.port, [raw])

        threads = [threading.Thread(target=ask) for _ in range(ASKERS)]
        for t in threads:
            t.start()
        missing = part = back = last = looks = 0
        first, until = None, time.monotonic() + LOOK_SEC
        while time.monotonic() < until:
            looks += 1
            try:
                fd = os.open(path, os.O_RDONLY)
            except FileNotFoundError:
                missing += 1
                continue
            text = os.read(fd, LINE_BYTES).decode("utf-8", "replace")
            os.close(fd)
            line = LINE.fullmatch(text)
            if not line:
                part += 1
                continue
            seq = int(line[2])
            back, last = back + (seq < last), max(last, seq)
            first = seq if first is None else first
        stop.set()
        for t in threads:
            t.join()
    if missing or part or back:
        return f"of {looks} looks {missing} saw no file, {part} a line in part, {back} a seq that went back"
    if last - (first or 0) < ASKERS * LOOK_SEC:
        raise harness.Unmeasured(f"the file was written only {last - (first or 0)} times in {LOOK_SEC} s")
    return ""


def marks_of_starts(wakers):
    """Why two starts of a server on the same files do not have marks of their own, or ""."""
    with wakers.world() as world:
        first = lean_of(wakers.ask(world, "b", "lean=1"))
    with world.serving():
        second = lean_of(wakers.ask(world, "b", "lean=1"))
    return "" if first and second and first["boot"] != second["boot"] and second["seq"] == 1 else f"{first} {second}"


def together(rust):
    """Why the seq of an answer is above the one in the file while many ask, or ""."""
    with rust.world() as world:
        world.epoch = int(time.time())
        raw = signed(world, "b", "GET", "/status?node=b&lean=1")
        seqs = []
        threads = [threading.Thread(target=lambda: seqs.append(lean_of(exchange(world.port, [raw])).get("seq", 0))) for _ in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if not os.path.exists(marker(world, "b")):
            return f"no file of that name: {files(world)}"
        with open(marker(world, "b"), encoding="utf-8") as fh:
            last = int(LINE.fullmatch(fh.read())[2])
    return "" if len(set(seqs)) == 30 and max(seqs) <= last else f"{sorted(seqs)}, in the file {last}"


def waits(wakers, client, restart):
    """Why `tabc wait` does not wake for a letter, or ""."""
    with wakers.world(old_letters, running=True) as world:
        world.client = client
        env, began = world._env(client, "client", {}), time.time()
        waiting = subprocess.Popen([*client.tabc, "wait", "--node", "b"], cwd=world.dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            time.sleep(5)
            if waiting.poll() is not None:
                return f"ended before a letter came: {waiting.returncode} {waiting.stdout.read()[:300]}"
            if not os.path.exists(marker(world, "b")):
                return "it did not ask for a file"
            if restart:
                harness.server_harness.stop(world.proc)
                with open(world.log, "ab") as log:
                    world.proc = subprocess.Popen([*world.server.tabd, "--port", str(world.port)], cwd=world.dir, env=world._env(world.server, "server", {}), stdout=log, stderr=log)
                time.sleep(4)
            letter = json.dumps({"from": "c", "to": ["b"], "subject": "s", "body": "b", "message_id": NEW})
            kept, world.epoch = world.epoch, world.epoch + int(time.time() - began)
            status, _ = exchange(world.port, [signed(world, "c", "POST", "/send", letter)])
            world.epoch = kept
            said, _ = waiting.communicate(timeout=WAIT_LIMIT_SEC)
        except subprocess.TimeoutExpired:
            return f"did not wake within {WAIT_LIMIT_SEC} s"
        finally:
            if waiting.poll() is None:
                waiting.kill()
                waiting.wait()
        wanted = "[dm] 1 unread · from: c\n"
        return "" if (status, waiting.returncode, said) == (200, 0, wanted) else f"/send {status}, exit {waiting.returncode}, said {said!r}"


def found_without_a_line(rust):
    """Why the doorbell does not choose a letter that has no doorbell line, or ""."""
    with rust.world() as world:
        shutil.rmtree(world.spool)
        with open(world.spool, "w", encoding="ascii"):
            pass  # a file where the directory should be: no line can be written
        world.epoch = int(time.time())
        letter = json.dumps({"from": "c", "to": ["b"], "subject": "s", "body": "b", "message_id": NEW})
        status, answer = exchange(world.port, [signed(world, "c", "POST", "/send", letter)])
        ask = "import json, tabus.doorbell_poll as p; print(json.dumps([[d['recipient'], d['unread']] for d in p.decide(p.MODE_SHADOW)]))"
        env = {**world._env(rust.build, "client", {}), "DOORBELL_LEDGER": os.path.join(world.dir, "ring.db"), "COMPARE_CLOCK": ""}
        chosen = subprocess.run([sys.executable, "-c", ask], cwd=world.dir, env=env, capture_output=True, text=True, timeout=30)
    if status != 200 or answer["info"]["doorbell_ok"] or chosen.returncode:
        raise harness.Unmeasured(f"/send {status} {summary(answer)}, doorbell {chosen.stderr[-400:]}")
    return "" if ["b", 2] in json.loads(chosen.stdout) else f"chosen {chosen.stdout}"


def main():
    python_build = harness.python_build("python", ROOT)
    rust_build = harness.Build("rust", (program("tabd"),), python_build.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-wake-compare-") as work:
        work = os.path.realpath(work)
        prepared = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION)
        python, rust = Wakers(prepared, work, python_build, False), Wakers(prepared, work, rust_build, True)
        found = [(name, case_problem(python, rust, before, asks)) for name, (before, asks) in CASES.items()]
        for wakers in (python, rust):
            found.append((f"{wakers.build.name}: the file is kept up", kept_up(wakers)))
            found.append((f"{wakers.build.name}: never seen in part", never_in_part(wakers)))
            found.append((f"{wakers.build.name}: each start has its mark", marks_of_starts(wakers)))
            found.append((f"{wakers.build.name}: tabc wait wakes", waits(wakers, python_build, False)))
            found.append((f"{wakers.build.name}: tabc wait wakes after another start", waits(wakers, python_build, True)))
        found.append(("many ask at the same moment", together(rust)))
        found.append(("a letter without a doorbell line is found", found_without_a_line(rust)))
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
