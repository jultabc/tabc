#!/usr/bin/env python3
"""Check that the Rust `tabc read` marks READ only what the reader of its output took.

A server made here gives three letters and counts the marks. The output goes into a pipe or a
socket, empty or with bytes of another program in it.

1. The reader takes a number of bytes chosen at random (SEED) and closes. A letter of which not
   every byte was taken must stay unread; a letter must be marked when a byte of the next one was
   taken; the exit code is 1.
2. The reader takes everything, at once or slowly, also with a letter that takes
   longer than the time limit: all are marked, exit 0.
3. The reader takes a part, or nothing, and keeps the pipe open: exit 1 after the time limit, and
   only what was taken whole is marked. Once with a pipe that another program filled.
4. The output is a file: all are marked.
5. Standard error goes into the same pipe or socket: as in 1, and as in 3 with twice the time when
   the pipe is full.
6. Nobody reads standard error, or standard output of tabd, because the reader closed or because
   the pipe is full: the exit code is the same. When it is read only after the end, the words are the
   same too, and the end does not wait for that.
7. Nobody reads the log of tabd, a full pipe: it serves, and what is read afterwards is the log.

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build --manifest-path rust/Cargo.toml
     python3 tests/compare/taken_check.py
"""

import concurrent.futures
import itertools
import os
import random
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import harness
from client_compare import state_home
from client_sides import RUST, Fixed, answered, environment
from letters_compare import DIVIDER, Post, id_of, message
from rust_probe import program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
SEED = 20261227
LENGTHS = (300, 3_000, 20_000, 65_536)
CUTS = 20
OTHERS = (0, 5_000)
LETTERS = 3
WAIT_SEC = 5  # TAKEN_WAIT of outlet.rs
LONGER_SEC = 4
LOGGED = 20
WORKERS = 24
SLOW_PIECE, SLOW_PAUSE_SEC = 2_000, 0.002
STEADY_LENGTH, STEADY_PIECE, STEADY_PAUSE_SEC = 7_000, 1_000, 0.9  # each letter over WAIT_SEC, and none fills a socket
MERGED_TAKEN = 300
ARGS = ("read", "--node", "a")


def ends(kind):
    """(the end that reads, the end that writes) as file descriptors."""
    if kind == "pipe":
        return os.pipe()
    one, two = socket.socketpair()
    return one.detach(), two.detach()


def fill(writer):
    """Puts bytes into the pipe until no more go in; returns how many."""
    os.set_blocking(writer, False)
    put = 0
    for size in (4096, 512, 1):
        try:
            while True:
                put += os.write(writer, b"x" * size)
        except BlockingIOError:
            pass
    os.set_blocking(writer, True)
    return put


def take(reader, size, piece=65_536, pause=0):
    """Reads up to `size` bytes."""
    got = b""
    while len(got) < size:
        more = os.read(reader, min(piece, size - len(got)))
        if not more:
            break
        got += more
        time.sleep(pause)
    return got


def letters(length):
    return {id_of(n): message(n, chr(97 + n) * length) for n in range(LETTERS)}


def whole_output(home, length):
    """(all that is printed, where each letter ends in it)."""
    with Fixed(Post(letters(length))) as server:
        done = subprocess.run([*RUST, *ARGS], env=environment(home, server.url), capture_output=True, timeout=harness.COMMAND_TIMEOUT_SEC)
    starts = [done.stdout.index(f"\n{DIVIDER}\nid      {id_of(n)}".encode()) for n in range(LETTERS)]
    return done.stdout, [*starts[1:], done.stdout.index(b"\nread ")]


def one(home, kind, length, other, size, stays=False, merged=False, **how):
    """Runs with a reader that takes `other` bytes of another program and `size` more; `merged`:
    standard error goes the same way. Returns (exit code, what was taken, how many were marked READ, stderr, seconds)."""
    post = Post(letters(length))
    reader, writer = ends(kind)
    with Fixed(post) as server:
        other = fill(writer) if other == "full" else os.write(writer, b"x" * other) if other else 0
        began = time.monotonic()
        run = subprocess.Popen([*RUST, *ARGS], env=environment(home, server.url), stdin=subprocess.DEVNULL, stdout=writer, stderr=writer if merged else subprocess.PIPE)
        os.close(writer)
        got = take(reader, other + size, **how)[other:] if size is not None else b""
        if not stays:
            os.close(reader)
        try:
            err = (run.communicate(timeout=harness.COMMAND_TIMEOUT_SEC)[1] or b"").decode("utf-8")
        except subprocess.TimeoutExpired as e:
            run.kill()
            run.communicate()
            os.close(reader)
            return None, b"", 0, f"no end: {kind} {length} {other} {size}", time.monotonic() - began
        if stays:
            os.close(reader)
    return run.returncode, got, sum(state == "READ" for _, state in post.marks), err, time.monotonic() - began


def lookup(first, _headers, _body):
    """A server with one tac, which does whatever is asked."""
    exact = {"name": "topic", "tac_id": id_of(9), "closed_at": None}
    return answered(200, {"exact": exact, "similar": []} if "/tac_lookup" in first else {"ok": True, "msg": "done"})


def unread_words(work):
    """[(name, problem)] of part 6."""
    home, tabd = state_home(work, "words"), (program("tabd"),)
    nobody = f"http://127.0.0.1:{harness.server_harness.free_port()}"
    lines = {
        "no such command": (RUST, ("nonsense",), nobody), "no server": (RUST, ("who", "--node", "a"), nobody),
        "the name of a tac": (RUST, ("tac", "close", "topic", "--node", "a"), lookup),
        "a body as it is": (RUST, ("open", "--node", "a", "--id", id_of(0), "--raw"), Post(letters(300))),
        "a state directory open to others": (RUST, ("tac", "close", id_of(9), "--node", "a"), lookup),
        "tabd, no such option": (tabd, ("--nonsense",), nobody), "tabd, no server": (tabd, ("admin", "disable", "--node", "a", "--yes"), nobody),
        "tabd, help": (tabd, ("--help",), nobody),
    }
    found = []
    for name, (command, args, server) in lines.items():
        def ended(shut, is_full=False, is_late=False):
            os.chmod(home, 0o755 if "open to others" in name else 0o700)
            reader, writer = os.pipe()
            if is_full:
                fill(writer)
            elif not is_late:
                os.close(reader)
            to = {**{"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}, **({shut: writer} if shut else {})}
            with Fixed(server if callable(server) else answered(200, {})) as fixed:
                url = fixed.url if callable(server) else server
                try:
                    done = subprocess.run([*command, *args], env=environment(home, url), stdin=subprocess.DEVNULL, timeout=WAIT_SEC - 1 if is_late else harness.COMMAND_TIMEOUT_SEC, **to)
                    if is_late:
                        has_words = select.select([reader], [], [], 0)[0]
                        setattr(done, shut, os.read(reader, 65_536) if has_words else b"")
                    return done
                except subprocess.TimeoutExpired:
                    return subprocess.CompletedProcess(args, None)
                finally:
                    os.close(writer)
                    if is_full or is_late:
                        os.close(reader)

        shut = "stdout" if name == "tabd, help" else "stderr"
        read = ended(None)
        for why, unread in (("closed", ended(shut)), ("full", ended(shut, is_full=True))):
            right = getattr(read, shut) != b"" and read.returncode == unread.returncode and read.returncode in (0, 1, 2)
            found.append((f"unread, {why}: {name}", "" if right else f"{read} {unread}"))
        late = ended(shut, is_late=True)
        same = [(done.returncode, done.stdout, done.stderr) for done in (read, late)]
        found.append((f"read after the end: {name}", "" if same[0] == same[1] else f"{read} {late}"))
    return found


def unread_log(work):
    """[(name, problem)] of part 7."""
    port, (reader, writer) = harness.server_harness.free_port(), os.pipe()
    filled = fill(writer)
    env = environment(state_home(work, "log"), f"http://127.0.0.1:{port}")
    process = subprocess.Popen([program("tabd"), "--port", str(port)], env=env, stdin=subprocess.DEVNULL, stdout=writer, stderr=writer)
    os.close(writer)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    answered_at, until = [], time.monotonic() + LONGER_SEC
    while len(answered_at) < LOGGED and time.monotonic() < until and process.poll() is None:
        try:
            with direct.open(f"http://127.0.0.1:{port}/health", timeout=LONGER_SEC) as answer:
                answered_at += [time.monotonic()] if answer.status == 200 else []
        except OSError:
            time.sleep(0.02)
    if len(answered_at) < LOGGED:
        harness.server_harness.stop(process)
        os.close(reader)
        return [("the log is a full pipe", f"{len(answered_at)} of {LOGGED} answers")]
    late = threading.Timer(LONGER_SEC, process.kill)
    late.start()
    text = take(reader, filled)[filled:]
    while b"left out" not in text and (more := os.read(reader, 65_536)):
        text += more
    late.cancel()
    harness.server_harness.stop(process)
    os.close(reader)
    return [("the log is a full pipe", "" if b"left out" in text else repr(text))]


def main():
    for name in ("tabc", "tabd"):
        if not os.path.isfile(program(name)):
            print(f"no {name} built: cargo build --manifest-path rust/Cargo.toml")
            return EXIT_UNMEASURED
    rng = random.Random(SEED)
    try:
        with tempfile.TemporaryDirectory(prefix="tabc-taken-") as work, concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            home = state_home(work, "home")
            whole = {length: whole_output(home, length) for length in (*LENGTHS, STEADY_LENGTH)}

            def cut(case):
                kind, length, other, size, stays = case
                code, got, marked, err, took = one(home, kind, length, other, size, stays)
                text, stops = whole[length]
                least, most = sum(stop < len(got) for stop in stops), sum(stop <= len(got) for stop in stops)
                name = f"{kind}, {length} bytes, {other} before, {size} taken{', kept open' if stays else ''}"
                right = got == text[: len(got)] and least <= marked <= most and code == 1 and err.count("\n") == 1 and "stopped" in err
                right = right and (WAIT_SEC <= took < WAIT_SEC + LONGER_SEC if stays else took < WAIT_SEC)
                return name, "" if right else f"exit {code}, {marked} marked, {least} to {most} taken whole, {took:.1f} s, {err!r}"

            def all_taken(case):
                kind, length, other, how = case
                text, _ = whole[length]
                code, got, marked, err, took = one(home, kind, length, other, len(text), **how)
                # With the last byte taken the reader closes, maybe before the program looks.
                right = got == text and marked == LETTERS and (code == 0 or "the reader closed" in err)
                right = right and (how is not steady or took > WAIT_SEC)
                return f"{kind}, {length} bytes, {other} before, all taken {how}", "" if right else f"exit {code}, {marked} marked, {took:.1f} s, {err!r}"

            kinds = ("pipe", "socket")
            places = list(itertools.product(kinds, LENGTHS, OTHERS))
            cuts = [(*place, rng.randrange(whole[place[1]][1][-1]), False) for place in places for _ in range(CUTS)]
            # Just before, at and just after the end of the first letter.
            cuts += [(*place, whole[place[1]][1][0] + step, False) for place in places for step in (-1, 0, 1)]
            cuts += [(kind, length, 0, size, True) for kind in kinds for length in LENGTHS for size in (0, 700, whole[length][1][0] - 1)]
            cuts += [("pipe", length, "full", None, True) for length in LENGTHS]
            slow = {"piece": SLOW_PIECE, "pause": SLOW_PAUSE_SEC}
            steady = {"piece": STEADY_PIECE, "pause": STEADY_PAUSE_SEC}
            taken = [(*place, how) for place in places for how in ({}, slow)] + [(kind, STEADY_LENGTH, 0, steady) for kind in kinds]
            found = [*pool.map(cut, cuts), *pool.map(all_taken, taken)]

            def merged(case):
                kind, length, other, size, stays = case
                code, _, marked, _, took = one(home, kind, length, other, size, stays, merged=True)
                least = WAIT_SEC * (2 if other == "full" else stays)
                right = (code, marked) == (1, 0) and least <= took < 2 * WAIT_SEC + LONGER_SEC
                return f"{case}, with standard error", "" if right else f"exit {code}, {marked} marked, {took:.1f} s"

            together = [(kind, length, 0, MERGED_TAKEN, False) for kind in kinds for length in LENGTHS if length > MERGED_TAKEN]
            together += [("pipe", length, "full", None, True) for length in LENGTHS] + [("socket", LENGTHS[-1], 0, 0, True)]
            found += [*pool.map(merged, together), *unread_words(work), *unread_log(work)]
            for length in LENGTHS:
                post = Post(letters(length))
                path = os.path.join(work, f"out{length}")
                with Fixed(post) as server, open(path, "wb") as out:
                    code = subprocess.run([*RUST, *ARGS], env=environment(home, server.url), stdout=out, timeout=harness.COMMAND_TIMEOUT_SEC).returncode
                with open(path, "rb") as fh:
                    text = fh.read()
                marked = sum(state == "READ" for _, state in post.marks)
                found.append((f"a file, {length} bytes", "" if (code, text, marked) == (0, whole[length][0], LETTERS) else f"exit {code}, {marked} marked"))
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
