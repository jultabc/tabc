#!/usr/bin/env python3
"""Run the comparisons of this directory and answer with one exit code.

Without arguments: all of them, with the programs of a debug build. With --release: those that use
a Rust program, with the programs scripts/release_programs.py builds. With --part N/M: of these the
N-th and every M-th after it, so the parts 1/M to M/M together are all of them.

A comparison holds (its exit code 0) or finds a difference (1) only when the last line of its
standard output starts with RESULT; anything else, the time limit included, is not measured.
Those that use a Rust program run the one the build says it has just made, wherever it is.
Each runs in a session of its own, and whatever it started is ended with it.

Exit codes: 0 all hold, 1 one of them found a difference, 2 none did but one was not measured
or this command failed (wrong usage, no build, or the lists below differ from the directory),
128 + n stopped by signal n.

Imports the standard library only: a module that is missing stops a comparison, not this file.

Run: python3 tests/compare/all.py [--release] [--part N/M]
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MANIFEST = os.path.join(ROOT, "rust", "Cargo.toml")
# The programs the comparisons call, and the variable that tells them where each one is.
PROGRAMS = {"tabc-probe": "COMPARE_PROBE", "tabd": "COMPARE_TABD", "tabc": "COMPARE_TABC"}
BUILD = ("cargo", "build", "--locked", "--manifest-path", MANIFEST)
BUILD += tuple(word for name in PROGRAMS for word in ("-p", name))
BUILD += ("--message-format", "json-render-diagnostics")
RELEASE_BUILD = (sys.executable, os.path.join(ROOT, "scripts", "release_programs.py"), "--with-probe")
BUILD_LIMIT_SEC = 900

# Every .py file here is in one of the two: {comparison: time limit in seconds}, and the rest.
COMPARISONS = {
    "self_check.py": 1200,
    "sign_compare.py": 300,
    "ledger_compare.py": 300,
    "config_compare.py": 300,
    "serve_compare.py": 600,
    "reads_compare.py": 600,
    "tacs_compare.py": 600,
    "tac_write_compare.py": 600,
    "register_compare.py": 600,
    "admin_compare.py": 300,
    "moved_compare.py": 300,
    "restart_compare.py": 300,
    "send_compare.py": 600,
    "receive_compare.py": 600,
    "wake_compare.py": 600,
    "back_compare.py": 600,
    "client_compare.py": 600,
    "process_compare.py": 300,
    "register_client_compare.py": 600,
    "letters_compare.py": 600,
    "tac_file_compare.py": 600,
    "taken_check.py": 300,
    "turns_compare.py": 300,
    "wait_compare.py": 300,
    "doorbell_compare.py": 600,
    "codex_compare.py": 600,
    "codex_admin_compare.py": 600,
}
# The comparisons that use no Rust program: they say nothing about a build.
WITHOUT_RUST = ("self_check.py",)
PARTS = (
    "all.py",
    "cases_config.py",
    "cases_send.py",
    "client_sides.py",
    "codex_server.py",
    "config_refusals.py",
    "harness.py",
    "ledger_states.py",
    "python_side.py",
    "rust_probe.py",
)

HOLDS, DIFFERS, UNMEASURED = 0, 1, 2
WORDS = {HOLDS: "holds", DIFFERS: "DIFFERS", UNMEASURED: "NOT MEASURED"}
RESULT = "RESULT:"
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
POLL_SEC = 0.1
END_LIMIT_SEC = 10
LINES_SHOWN = 40


class Stopped(Exception):
    """A stop signal arrived; the argument is its number."""


class StopSignals:
    """Notes a stop signal instead of ending at once, so what was started can be ended first."""

    def __init__(self):
        self.number = None

    def __enter__(self):
        self.before = {n: signal.signal(n, self._note) for n in STOP_SIGNALS}
        return self

    def __exit__(self, *_):
        for number, handler in self.before.items():
            signal.signal(number, handler)

    def _note(self, number, _frame):
        self.number = number


def list_problems(directory, comparisons, parts):
    """What is wrong between the two lists and the .py files of directory, as lines."""
    files = {name for name in os.listdir(directory) if name.endswith(".py")}
    listed = set(comparisons) | set(parts)
    return (
        [f"{name}: in neither list" for name in sorted(files - listed)]
        + [f"{name}: in both lists" for name in sorted(set(comparisons) & set(parts))]
        + [f"{name}: listed, but there is no such file" for name in sorted(listed - files)]
    )


def end_group(group):
    """End every process of the group; False when some are still there after the limit."""
    until = time.monotonic() + END_LIMIT_SEC
    while time.monotonic() < until:
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass  # only processes that have ended and are not yet collected
        time.sleep(POLL_SEC)
    return False


def run(command, limit, directory, stop, variables=None):
    """Run command with directory for its output and temporary files, and with these variables
    besides the environment.

    Ends every process of the command, then returns (exit code or None, why there is none, lines
    of stdout, of stderr) or raises Stopped when a stop signal came. Processes that are still
    there after the limit are such a reason, and are printed when stopped.
    """
    temporary = os.path.join(directory, "tmp")
    os.makedirs(temporary)
    paths = [os.path.join(directory, name) for name in ("stdout", "stderr")]
    with open(paths[0], "wb") as out, open(paths[1], "wb") as err:
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env={
                    **os.environ,
                    **(variables or {}),
                    "TMPDIR": temporary,
                    "PYTHONUNBUFFERED": "1",
                },
                start_new_session=True,
            )
        except OSError as e:
            return None, f"could not be started: {e}", [], []
        until = time.monotonic() + limit
        while process.poll() is None and stop.number is None and time.monotonic() < until:
            time.sleep(POLL_SEC)
        code, why = process.returncode, f"not finished within {limit}s"
        process.kill()  # does nothing to one that has ended
        process.wait()
        ended = end_group(process.pid)
    if not ended:
        code, why = None, f"processes it started are still there (group {process.pid})"
    if stop.number is not None:
        if not ended:
            print(why)
        raise Stopped(stop.number)
    return code, why, *(lines(path) for path in paths)


def lines(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read().splitlines()


def built_program(out, name):
    """The path of this program in what cargo wrote (one JSON message a line), or None when it
    names no such file or more than one."""
    try:
        messages = [json.loads(line) for line in out]
        found = {
            m["executable"]
            for m in messages
            if m["reason"] == "compiler-artifact" and m["target"]["name"] == name
        }
    except (ValueError, KeyError, TypeError):
        return None
    path = found.pop() if len(found) == 1 else None
    return path if is_file(path) else None


def is_file(path):
    return isinstance(path, str) and os.path.isabs(path) and os.path.isfile(path)


def built_programs(out):
    """{name: path or None} of PROGRAMS in what cargo wrote."""
    return {name: built_program(out, name) for name in PROGRAMS}


def released_programs(out):
    """The same from lines NAME=PATH; every path is None when the lines are not one for each name."""
    said = [line.partition("=")[::2] for line in out]
    if sorted(name for name, _ in said) != sorted(PROGRAMS):
        return dict.fromkeys(PROGRAMS)
    return {name: path if is_file(path) else None for name, path in said}


def verdict(code, why, out):
    """(one of the three verdicts, what to print about it) for what run() returned."""
    if code is None:
        return UNMEASURED, why
    if code not in (HOLDS, DIFFERS):
        return UNMEASURED, f"exit {code}"
    if not out or not out[-1].startswith(RESULT):
        return UNMEASURED, f"exit {code} without a last line that starts with {RESULT}"
    return code, out[-1]


def names_for(is_release):
    """The names of the comparisons that say something about this build."""
    return [name for name in COMPARISONS if not (is_release and name in WITHOUT_RUST)]


def compare_all(directory, comparisons, parts, build, stop, names, programs_of):
    """Build, then run the comparisons with these names; returns the exit code for all of them."""
    problems = list_problems(directory, comparisons, parts)
    if problems:
        print("\n".join(problems))
        return UNMEASURED
    with tempfile.TemporaryDirectory(prefix="tabc-compare-all-") as work:
        code, why, out, err = run(build, BUILD_LIMIT_SEC, os.path.join(work, "build"), stop)
        if code != 0:
            print("\n".join(err[-LINES_SHOWN:]))
            print(f"build: {why if code is None else f'exit {code}'}")
            return UNMEASURED
        programs = {}
        for name, path in programs_of(out).items():
            if path is None:
                print(f"build: it did not say where {name} is")
                return UNMEASURED
            programs[PROGRAMS[name]] = path
            print(f"built {path}", flush=True)
        found = []
        for name in names:
            limit = comparisons[name]
            started = time.monotonic()
            command = (sys.executable, os.path.join(directory, name))
            code, why, out, err = run(command, limit, os.path.join(work, name), stop, programs)
            what, about = verdict(code, why, out)
            if what != HOLDS:
                print("\n".join(f"  {line}" for line in out[-LINES_SHOWN:] + err[-LINES_SHOWN:]))
            seconds = time.monotonic() - started
            print(f"{WORDS[what]:<12}  {name}  ({seconds:.0f}s)  {about}", flush=True)
            found.append(what)
    if DIFFERS in found:
        return DIFFERS
    return UNMEASURED if UNMEASURED in found else HOLDS


def main(directory=HERE, comparisons=COMPARISONS, parts=PARTS, build=BUILD, names=None, programs_of=built_programs):
    with StopSignals() as stop:
        try:
            names = comparisons if names is None else names
            return compare_all(directory, comparisons, parts, build, stop, names, programs_of)
        except Stopped as e:
            print(f"stopped by signal {e.args[0]}")
            return 128 + e.args[0]
        except Exception:  # Python itself would end with 1, which means a difference here
            traceback.print_exc()
            return UNMEASURED


def part(text):
    """(N, M) of N/M, for argparse."""
    found = re.fullmatch(r"([0-9]+)/([0-9]+)", text)
    number, count = map(int, found.groups()) if found else (0, 0)
    if not 1 <= number <= count:
        raise argparse.ArgumentTypeError(f"not N/M with N from 1 to M: {text!r}")
    return number, count


def command(words=None):
    """Run what these words (those of the command line) ask for; the exit code."""
    parser = argparse.ArgumentParser(description="Run the comparisons of this directory.")
    parser.add_argument("--release", action="store_true", help="compare the programs built for release")
    parser.add_argument("--part", type=part, default=(1, 1), metavar="N/M", help="run one part of M")
    asked = parser.parse_args(words)
    of_build, (number, count) = names_for(asked.release), asked.part
    if count > len(of_build):
        parser.error(f"--part: more parts than the {len(of_build)} comparisons")
    names = of_build[number - 1 :: count]
    kind = "release" if asked.release else "debug"
    print(f"{kind} build, part {number} of {count}: {len(names)} of {len(of_build)} comparisons", flush=True)
    if asked.release:
        return main(build=RELEASE_BUILD, names=names, programs_of=released_programs)
    return main(names=names)


if __name__ == "__main__":
    sys.exit(command())
