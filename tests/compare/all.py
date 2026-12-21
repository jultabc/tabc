#!/usr/bin/env python3
"""Run every comparison of this directory and answer with one exit code.

A comparison holds (its exit code 0) or finds a difference (1) only when the last line of its
standard output starts with RESULT; anything else, the time limit included, is not measured.
Each runs in a session of its own, and whatever it started is ended with it.

Exit codes: 0 all hold, 1 one of them found a difference, 2 none did but one was not measured
or the lists below do not match the directory, 128 + n stopped by signal n.

Run: python3 tests/compare/all.py
"""

import os
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST = os.path.join(os.path.dirname(os.path.dirname(HERE)), "rust", "Cargo.toml")
BUILD = ("cargo", "build", "--locked", "-p", "tabc-probe", "--manifest-path", MANIFEST)
BUILD_LIMIT_SEC = 900

# Every .py file here is in one of the two: {comparison: time limit in seconds}, and the rest.
COMPARISONS = {
    "self_check.py": 1200,
    "sign_compare.py": 300,
    "ledger_compare.py": 300,
    "config_compare.py": 300,
}
PARTS = (
    "all.py",
    "cases_config.py",
    "cases_send.py",
    "config_refusals.py",
    "harness.py",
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


def run(command, limit, directory, stop):
    """Run command with directory for its output and temporary files.

    Returns (exit code or None, why there is none, last lines of stdout, of stderr). Raises
    Stopped when a stop signal came. No process of the command is left in any of these cases.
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
                env={**os.environ, "TMPDIR": temporary, "PYTHONUNBUFFERED": "1"},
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
    if stop.number is not None:
        raise Stopped(stop.number)
    if not ended:
        code, why = None, f"processes it started are still there (group {process.pid})"
    return code, why, *(last_lines(path) for path in paths)


def last_lines(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read().splitlines()[-LINES_SHOWN:]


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
        code, why, _, err = run(build, BUILD_LIMIT_SEC, os.path.join(work, "build"), stop)
        if code != 0:
            print("\n".join(err + [f"build: {why if code is None else f'exit {code}'}"]))
            return UNMEASURED
        found = []
        for name, limit in comparisons.items():
            started = time.monotonic()
            command = (sys.executable, os.path.join(directory, name))
            code, why, out, err = run(command, limit, os.path.join(work, name), stop)
            what, about = verdict(code, why, out)
            if what != HOLDS:
                print("\n".join(f"  {line}" for line in out + err))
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


if __name__ == "__main__":
    sys.exit(main())
