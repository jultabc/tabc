#!/usr/bin/env python3
"""Run every comparison of this directory and answer with one exit code.

A comparison holds (its exit code 0) or finds a difference (1) only when the last line of its
standard output starts with RESULT; anything else, the time limit included, is not measured.
Those that use a Rust program run the one cargo says it has just built, wherever it put it.
Each runs in a session of its own, and whatever it started is ended with it.

Exit codes: 0 all hold, 1 one of them found a difference, 2 none did but one was not measured
or this command failed (no build, or the lists below differ from the directory), 128 + n
stopped by signal n.

Imports the standard library only: a module that is missing stops a comparison, not this file.

Run: python3 tests/compare/all.py
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST = os.path.join(os.path.dirname(os.path.dirname(HERE)), "rust", "Cargo.toml")
# The programs the comparisons call, and the variable that tells them where each one is.
PROGRAMS = {"tabc-probe": "COMPARE_PROBE", "tabd": "COMPARE_TABD", "tabc": "COMPARE_TABC"}
BUILD = ("cargo", "build", "--locked", "--manifest-path", MANIFEST)
BUILD += tuple(word for name in PROGRAMS for word in ("-p", name))
BUILD += ("--message-format", "json-render-diagnostics")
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
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
        return None
    return path


def verdict(code, why, out):
    """(one of the three verdicts, what to print about it) for what run() returned."""
    if code is None:
        return UNMEASURED, why
    if code not in (HOLDS, DIFFERS):
        return UNMEASURED, f"exit {code}"
    if not out or not out[-1].startswith(RESULT):
        return UNMEASURED, f"exit {code} without a last line that starts with {RESULT}"
    return code, out[-1]


def compare_all(directory, comparisons, parts, build, stop):
    """Build, then run every comparison; returns the exit code for all of them."""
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
        for name, variable in PROGRAMS.items():
            programs[variable] = built_program(out, name)
            if programs[variable] is None:
                print(f"build: cargo did not say where {name} is")
                return UNMEASURED
            print(f"built {programs[variable]}", flush=True)
        found = []
        for name, limit in comparisons.items():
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


def main(directory=HERE, comparisons=COMPARISONS, parts=PARTS, build=BUILD):
    with StopSignals() as stop:
        try:
            return compare_all(directory, comparisons, parts, build, stop)
        except Stopped as e:
            print(f"stopped by signal {e.args[0]}")
            return 128 + e.args[0]
        except Exception:  # Python itself would end with 1, which means a difference here
            traceback.print_exc()
            return UNMEASURED


if __name__ == "__main__":
    sys.exit(main())
