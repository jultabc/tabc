#!/usr/bin/env python3
"""Compare `register` of the Python and of the Rust `tabc`.

1. A server that gives an answer made beforehand: every combination of options, with no terminal,
   with one that is not proved and with one that is; every way a command can stand to a terminal;
   answers that confirm less than was asked; files of the state directory that are odd.
2. Both real servers: registering, again, as a program, and giving a route back.
3. Many `register` of one new node at once: one key.

The terminals are made here; `tmux` and `osascript` are scripts that answer as a case says, and what
they were asked is compared too. A Codex thread cannot be made here: process_compare.py asks the
Codex processes of the machine, and the tests of tabc-core have the rest.

Exit codes: 0 all hold, 1 a difference, 2 could not be measured.
"""

import concurrent.futures
import ctypes
import dataclasses
import itertools
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

import harness
from client_sides import PYTHON, RUST, Fixed, Seen, answered, environment, problem_of, run, signature_is_good
from python_side import nodekey
from reads_compare import PREPARATION, Side
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
WORKERS = 24
WORKERS_IN_TERMINALS = 4  # with more, `lsof` and the scripts do not answer in the time a command gives them
AT_ONCE = 24
KEY = bytes(range(32))
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
THREAD = "0fc9e5d4-1a2b-4c3d-8e9f-a0b1c2d3e4f5"
KEPT = {"auto_enter_policy": "preserve-same-route"}
TMUX = {"TMUX": "/tmp/socket,1,2", "TMUX_PANE": "%3"}
ITERM = {"ITERM_SESSION_ID": "w0t0p0:0A1B"}

TOOL = """#!/bin/sh
printf '%s\\n' "$(basename "$0")" "$@" >> "$FAKE_LOG"
case "$FAKE" in
right) echo "$FAKE_TTY" ;;
bare) echo "  ${FAKE_TTY#/dev/}  "; echo ;;
wrong) echo /dev/ttys999 ;;
two) echo "$FAKE_TTY"; echo "$FAKE_TTY" ;;
none) echo '??' ;;
fails) echo "$FAKE_TTY"; exit 1 ;;
hangs) sleep 20 ;;
esac
"""

# Runs in the foreground of a new terminal and starts the command as the shape says.
FRONTEND = """
import os, subprocess, sys, json, time
shape, out, err, code, *command = sys.argv[1:]
if shape == "a program without the terminal as input":
    os.dup2(os.open("/dev/null", os.O_RDONLY), 0)
own_input = shape == "left, with the terminal as input"
left = shape.startswith("left") or shape == "a program without the terminal as input"
if shape == "left by a program in the background":
    # Another group takes the foreground.
    other = subprocess.Popen(["sleep", "30"], process_group=0)
    import signal
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    os.tcsetpgrp(0, other.pid)
if shape == "left, twice":
    command = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:], start_new_session=True, stdin=subprocess.DEVNULL).returncode)", *command]
with open(out, "wb") as o, open(err, "wb") as e:
    done = subprocess.run(command, stdin=None if own_input else subprocess.DEVNULL, stdout=o, stderr=e, start_new_session=left)
if shape == "left by a program in the background":
    other.kill()
with open(code, "w") as c:
    c.write(str(done.returncode))
"""
IN = "in the terminal"
SHAPES = (IN, "left", "left, twice", "left, with the terminal as input", "left by a program in the background", "a program without the terminal as input")


@dataclasses.dataclass(frozen=True)
class Case:
    """One command line. `shape` is None for a command that no terminal is near."""

    name: str
    args: tuple
    raw: bytes
    more: tuple = ()
    shape: object = None
    fake: str = "right"
    files: tuple = ()
    mode: int = 0o700


def terminal_name(main):
    """The path of the terminal whose main end is given, such as /dev/ttys012.

    os.ttyname sometimes fails on a Mac while other programs open terminals.
    """
    # PyDLL keeps other Python threads out: ptsname answers in one place shared by all.
    ptsname = ctypes.PyDLL(None).ptsname
    ptsname.restype = ctypes.c_char_p
    name = ptsname(main)
    if name is None:
        raise harness.Unmeasured("the new terminal has no name")
    return os.fsdecode(name)


def in_terminal(work, shape, command, env):
    """(exit code, stdout, stderr) of a command started in a terminal of its own."""
    import pty

    paths = [os.path.join(work, name) for name in ("out", "err", "code")]
    main, child = pty.openpty()
    try:
        try:
            env = {**env, "FAKE_TTY": terminal_name(main)}
            process = subprocess.Popen([sys.executable, "-c", "import fcntl, os, sys, termios; os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])", sys.executable, "-c", FRONTEND, shape, *paths, *command], env=env, stdin=child, stdout=child, stderr=child)
        finally:
            os.close(child)
        try:
            process.wait(harness.COMMAND_TIMEOUT_SEC)
        except subprocess.TimeoutExpired as e:
            process.kill()
            raise harness.Unmeasured(f"no end in a terminal: {shape} {command}") from e
        said = os.read(main, 4000) if process.returncode else b""
    finally:
        os.close(main)
    if process.returncode:
        raise harness.Unmeasured(f"the frontend failed: {shape}: {said!r}")
    out, err, code = (open(path, encoding="utf-8").read() for path in paths)
    return int(code), out, err


def files_of(home):
    """{name: (mode, bytes)} of the state directory."""
    found = {".": oct(stat.S_IMODE(os.stat(home).st_mode))}
    for name in sorted(os.listdir(home)):
        path = os.path.join(home, name)
        info = os.lstat(path)
        found[name] = (oct(stat.S_IMODE(info.st_mode)), open(path, "rb").read() if stat.S_ISREG(info.st_mode) else None)
    return found


def one_run(case, number, work, command):
    """What a command printed, asked and left behind, with what is random replaced."""
    folder = os.path.join(work, f"{number}-{os.path.basename(command[0])}")
    home, tools, log = (os.path.join(folder, name) for name in ("home", "tools", "log"))
    os.makedirs(tools)
    os.makedirs(home)
    open(log, "w").close()
    for tool in ("tmux", "osascript"):
        path = os.path.join(tools, tool)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(TOOL)
        os.chmod(path, 0o755)
    for name, content in case.files:
        path = os.path.join(home, name)
        if content is None:
            os.mkdir(path)
            continue
        with open(path, "wb") as fh:
            fh.write(content)
        os.chmod(path, 0o600)
    os.chmod(home, case.mode)
    with Fixed(case.raw) as server:
        nothing = dict.fromkeys(("TMUX", "TMUX_PANE", "ITERM_SESSION_ID", "CODEX_THREAD_ID"))
        env = environment(home, server.url, **{**nothing, "PATH": tools + os.pathsep + os.environ["PATH"], "FAKE": case.fake, "FAKE_LOG": log, "FAKE_TTY": "/dev/ttys998", **dict(case.more)})
        if case.shape is None:
            code, out, err = run(command, ("register", *case.args), env, cwd=folder)
        else:
            code, out, err = in_terminal(folder, case.shape, [*command, "register", *case.args], env)
    left = files_of(home)
    asked, new = None, {}
    for name, (mode, content) in [(name, one) for name, one in left.items() if name != "." and one[1] is not None]:
        if name.startswith(".node_key.") and len(content) == 32:
            new[nodekey.public_key_b58(os.path.join(home, name))] = "<key>"
            if (name, content) not in case.files:
                left[name] = (mode, "<a new key>")
        if name == "host_id" and (name, content) not in case.files:
            identifier = content.decode()
            if not UUID.fullmatch(identifier):
                raise harness.Unmeasured(f"no identifier: {content!r}")
            new[identifier], left[name] = "<id>", (mode, "<a new id>")
    if len(server.got) > 1:
        raise harness.Unmeasured(f"{len(server.got)} requests")
    for first, headers, body in server.got:
        if not signature_is_good(home, first, headers, body):
            raise harness.Unmeasured(f"a signature that is not the one of the request: {case.name}")
        method, target, _ = first.split(" ")
        body = json.loads(body)
        asked = (method, target, headers["x-node"], sorted((name, new.get(value, value) if isinstance(value, str) else value) for name, value in body.items()))
    port = server.url.rsplit(":", 1)[1]

    def named(text):
        return text.replace(os.path.realpath(folder), "<folder>").replace(folder, "<folder>")

    seen = Seen(code, *(named(text).replace(port, "<port>") for text in (out, err)), json.loads(named(json.dumps(asked))))
    return seen, left, named(open(log, encoding="utf-8").read())


def told(case, number, work):
    (python, python_left, python_log), (rust, rust_left, rust_log) = (one_run(case, number, work, command) for command in (PYTHON, RUST))
    problem = problem_of(python, rust)
    if not problem and python_left != rust_left:
        problem = f"files: python {python_left}\n      rust   {rust_left}"
    if not problem and python_log != rust_log:
        problem = f"asked: python {python_log}\n      rust   {rust_log}"
    return case.name, problem


def done(**more):
    return answered(200, {"ok": True, "msg": "registered a (claude) route=x", **KEPT, **more})


def option_cases():
    """Every combination of options, beside three states of the terminal."""
    kinds = ("claude", "CODEX")
    flags = ((), ("--codex-queue",)), ((), ("--take-route",)), ((), ("--release-terminal-route",)), ((), ("--program",), ("--pgm", "h:1")), ((), ("--auto-enter", "on"), ("--auto-enter", "off"))
    for kind, *given in itertools.product(kinds, *flags):
        args = ("--node", "a", "--kind", kind, *itertools.chain(*given))
        enter = {"auto_enter": "on" in args} if "--auto-enter" in args else {}
        raw = done(released_routes=[], **enter)
        yield Case(f"{args[3:]}, no terminal", args, raw)
        yield Case(f"{args[3:]}, not proved", args, raw, tuple(TMUX.items()))
        yield Case(f"{args[3:]}, proved", args, raw, tuple(ITERM.items()), IN)


def line_cases():
    """Other ways to write the options."""
    lines = (
        ("--node", "a"), ("--kind", "x"), ("--node", "", "--kind", "x"), ("--node", " a ", "--kind", "x"), ("--node", "a/b", "--kind", "x"), ("--node", "a/b", "--kind", "x", "--program", "--take-route"), ("--node", "a", "--kind", ""), ("--node", "a", "--kind", "Straße 가 İ"),
        ("--node", "a", "--kind", "x", "--program", "--pgm", "h"), ("--node", "a", "--kind", "x", "--pgm", "h", "--program"), ("--node", "a", "--kind", "x", "--program="), ("--node", "a", "--kind", "x", "--program=h"), ("--program", "h", "--node", "a", "--kind", "x"),
        ("--node", "a", "--kind", "x", "--prog"), ("--node", "a", "--kind", "x", "--pg", "h"), ("--node", "a", "--kind", "x", "--p"), ("--node", "a", "--kind", "x", "--program", "-5"), ("--node", "a", "--kind", "x", "--program", "--"), ("--node", "a", "--kind", "x", "--program", "a", "b"),
        ("--node", "a", "--kind", "x", "--program", "-x"), ("--node", "a", "--kind", "x", "--auto-enter"), ("--node", "a", "--kind", "x", "--auto-enter", "yes"), ("--node", "a", "--kind", "x", "--auto-enter", "on", "--auto-enter", "off"), ("--node", "a", "--kind", "x", "word"), ("--help",),
        ("--node", "a", "--kind", "x", "--take"), ("--node", "a", "--kind", "x", "--rel"),
    )
    for args in lines:
        yield Case(f"written {args}", args, done(released_routes=[], auto_enter=False))


def terminal_cases():
    """Every way to stand to a terminal, and every answer of the terminal."""
    args = ("--node", "a", "--kind", "x")
    for shape, (word, env), fake in itertools.product((None, *SHAPES), (("tmux", TMUX), ("iterm", ITERM)), ("right", "bare", "wrong", "two", "none", "fails")):
        for more in ((), ("--take-route",)) if fake == "right" else ((),):
            yield Case(f"{word} {fake}, {shape} {more}", (*args, *more), done(), tuple(env.items()), shape, fake)
    for word, env in (("tmux", TMUX), ("iterm", ITERM)):
        yield Case(f"{word} that hangs", args, done(), tuple(env.items()), IN, "hangs")
    odd = (
        {**TMUX, "TMUX": "socket"}, {**TMUX, "TMUX": ",1"}, {**TMUX, "TMUX": "../x/./socket,1"}, {**TMUX, "TMUX": ""}, {**TMUX, "TMUX_PANE": ""}, {"TMUX": "/tmp/s"}, {**TMUX, "TMUX": "/tmp/a\tb"}, {**TMUX, **ITERM}, {**TMUX, "TMUX": "", **ITERM}, {"ITERM_SESSION_ID": "0A1B"},
        {"ITERM_SESSION_ID": "a:b:"}, {"ITERM_SESSION_ID": ":"}, {"ITERM_SESSION_ID": 'a:b"\\c'}, {"ITERM_SESSION_ID": " "}, {"ITERM_SESSION_ID": "가"},
    )
    for env in odd:
        yield Case(f"named by {env}", args, done(), tuple(env.items()), IN)


def answer_cases():
    """What tabd can say."""
    base = ("--node", "a", "--kind", "x")
    said = [
        {}, {"ok": True}, {"ok": False, "msg": "no"}, {"ok": True, "msg": "m"}, {"ok": True, "msg": "m", **KEPT}, {"ok": True, "error": "왜", **KEPT}, {"ok": True, "msg": "", "error": "", **KEPT}, {"ok": True, "msg": {"route=": 1}, **KEPT}, {"ok": 1, "msg": "m", "auto_enter_policy": "other"},
        *({"ok": True, "msg": "m", **KEPT, "auto_enter": value} for value in (True, False, None, 1, 0, "on")),
        *({"ok": True, "msg": "m", **KEPT, "auto_enter": False, "route_active": active, **proof} for active in (True, False, 1, None) for proof in ({}, {"route_provenance_verified": True}, {"route_provenance_verified": 1})),
        *({"ok": True, "msg": "m", **KEPT, "auto_enter": False, "released_routes": released} for released in ([], [{"adapter": "tmux"}], None, {}, "x")),
    ]
    raws = [(200, body) for body in said] + [(status, body) for status in (400, 401, 409, 500) for body in ({}, {"error": "왜 'x'"}, {"ok": True, "msg": "m", **KEPT}, {"ok": False, "msg": "no", "code": "X"}, b"")] + [(200, b""), (200, b"[]"), (200, b"{")]
    for n, (status, body) in enumerate(raws):
        raw = answered(status, body)
        for more in ((), ("--program",), ("--release-terminal-route",), ("--auto-enter", "off")):
            yield Case(f"answer {n} {status} {str(body)[:80]} {more}", (*base, *more), raw)
        yield Case(f"answer {n} {status} {str(body)[:80]}, in a terminal", (*base, "--auto-enter", "on"), raw, tuple(TMUX.items()), IN)


def file_cases():
    """What lies in the state directory."""
    args, release = ("--node", "a", "--kind", "x"), ("--release-terminal-route",)
    raw = done(released_routes=[])
    key = (".node_key.a", KEY)
    for files in ((), (key,), ((".node_key.b", KEY),), ((".node_key.a", b""),), ((".node_key.a", b"x" * 33),), ((".node_key.a", None),)):
        yield Case(f"key {files}", args, raw, files=files)
    for content in (b"id-1", b" id-1 \n", b"", b" \n", b"\xff", None, "가".encode()):
        yield Case(f"host_id {content}", (*args, *release), raw, files=(key, ("host_id", content)))
    for content in (b"a@b.c", b" a@b.c\n", b"", b"\n", b"\xff", None, b"a@b.c\nd@e.f\n"):
        yield Case(f"user_email {content}", args, raw, files=(key, ("user_email", content)))
    for mode in (0o755, 0o750, 0o500):
        yield Case(f"a state directory of mode {mode:o}", args, raw, mode=mode)
    for thread in (THREAD, "x", THREAD.upper()):
        for more in (("--auto-enter", "on"), ("--auto-enter", "on", "--codex-queue"), ("--codex-queue",)):
            yield Case(f"thread {thread} {more}", ("--node", "a", "--kind", "codex", *more), done(auto_enter=True), (("CODEX_THREAD_ID", thread),), files=(key,))


def many_at_once(work):
    """Every `register` of a new node sends the one key that stays."""
    home = os.path.join(work, "many")
    os.mkdir(home, 0o700)
    with Fixed(done()) as server:
        env = environment(home, server.url)
        waiting = [subprocess.Popen([*RUST, "register", "--node", "a", "--kind", "x"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for _ in range(AT_ONCE)]
        ends = [(process.communicate(timeout=60)[1], process.returncode) for process in waiting]
        keys = {json.loads(body)["pubkey"] for _, _, body in server.got}
    key = nodekey.public_key_b58(os.path.join(home, ".node_key.a"))
    holds = set(ends) == {(b"", 0)} and len(server.got) == AT_ONCE and keys == {key} and os.listdir(home) == [".node_key.a"]
    return f"{AT_ONCE} at once", "" if holds else f"{set(ends)} {len(server.got)} requests, {len(keys)} keys, {os.listdir(home)}"


def bad_addresses(work):
    """[(name, problem)]: an address that cannot be used ends the command before it makes a file."""
    found = []
    for n, url in enumerate(("https://127.0.0.1:1", "http://a:x", "nonsense", "ftp://a")):
        home = os.path.join(work, f"address{n}")
        os.mkdir(home, 0o700)
        code, out, err = run(RUST, ("register", "--node", "a", "--kind", "x"), environment(home, url))
        holds = code == 1 and out == "" and err.count("\n") == 1 and os.listdir(home) == []
        found.append((f"the address {url}", "" if holds else f"{code} {out!r} {err!r} {os.listdir(home)}"))
    return found


REAL_LINES = (
    ("--node", "new", "--kind", "claude"), ("--node", "new", "--kind", "Claude", "--auto-enter", "off"), ("--node", "new", "--kind", "claude", "--release-terminal-route"), ("--node", "bot", "--kind", "script", "--program"), ("--node", "bot", "--kind", "script"), ("--node", "a", "--kind", "codex"),
    ("--node", "가", "--kind", "x"),
)


def real_case(prepared, work, server, is_rust, command):
    """What a command says of each line, with a real tabd."""
    name = f"real-{server.name}-{os.path.basename(command[0])}"
    side = Side(prepared, os.path.join(work, name), server, is_rust, seeded=False)
    world = side.world
    world.epoch = int(time.time())
    nothing = dict.fromkeys(("TMUX", "TMUX_PANE", "ITERM_SESSION_ID"))
    with side.serving():
        env = environment(world.home, f"http://127.0.0.1:{world.port}", TABC_DB=world.db, **nothing)
        return [run(command, ("register", *args), env) for args in REAL_LINES] + [run(command, ("beat", "--node", "new"), env)]


def main():
    for name in ("tabc", "tabd"):
        if not os.path.isfile(program(name)):
            print(f"no {name} built: cargo build --manifest-path rust/Cargo.toml")
            return EXIT_UNMEASURED
    cases = [*option_cases(), *line_cases(), *terminal_cases(), *answer_cases(), *file_cases()]
    try:
        with tempfile.TemporaryDirectory(prefix="tabc-register-") as work:
            def all_of(numbered, workers):
                with concurrent.futures.ThreadPoolExecutor(workers) as some:
                    return list(some.map(lambda one: told(one[1], one[0], work), numbered))

            far, near = ([(n, case) for n, case in enumerate(cases) if (case.shape is None) == is_far] for is_far in (True, False))
            found = all_of(far, WORKERS)
            # Both commands give the programs they ask a second or two, which a busy machine can take
            # longer: what differs in a terminal is measured once more, alone.
            measured = all_of(near, WORKERS_IN_TERMINALS)
            again = [(len(cases) + n, case) for (n, case), (_, problem) in zip(near, measured) if problem]
            found += [one for one in measured if not one[1]] + all_of(again, 1)
            found += [many_at_once(work), *bad_addresses(work)]
            harness.use_fake_tools(work, "#!/bin/sh\nexit 1\n")
            python = harness.python_build("python", ROOT)
            rust = harness.Build("rust", (program("tabd"),), RUST)
            prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
            for server, is_rust in ((python, False), (rust, True)):
                one, two = (real_case(prepared, work, server, is_rust, command) for command in (PYTHON, RUST))
                found += [(f"real {server.name} tabd: {args}", "" if a == b else f"python {a}\n      rust   {b}") for args, a, b in zip((*REAL_LINES, "beat"), one, two)]
    except harness.Unmeasured as e:
        print(f"could not be measured: {e}")
        return EXIT_UNMEASURED
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"  {name}\n      {problem}")
    print(f"RESULT: {len(wrong)} of {len(found)} do not hold" if wrong else f"RESULT: all {len(found)} hold")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
