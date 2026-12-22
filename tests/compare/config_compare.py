#!/usr/bin/env python3
"""Compare the settings and state paths of Python and the tabc-probe binary (Rust) (G5).

1. Config files, written by hand and at random: both must refuse the file, or both read the same
   values. A refusal must name the file and the key.
2. Values from environment variables, over a config file.
3. Where the config file and the ledger are.

What Rust takes, Python must take with the same value. The other way round only the inputs
that expected_refusal() describes may differ, and those must. Config files are made in a new
temporary directory; no path of part 3 is opened by the probe.

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/config_compare.py [--seed N] [--cases N]
"""

import argparse
import collections
import concurrent.futures
import json
import os
import random
import subprocess
import sys
import tempfile

import harness
from cases_config import (
    WRONG_IN_ITS_OWN_WAY,
    ledger_environments,
    number_texts,
    path_environments,
    random_urls,
    written,
)
from config_refusals import VARIABLES, expected_refusal, subject
from python_side import paths
from rust_probe import PROBE, PROBE_REFUSED, ROOT, run_probe

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
PROBES_AT_ONCE = 8


def python_answer():
    """What Python reads now: {"file": values, "used": values}. "used" is the refusal as text when
    an environment variable is refused; all of it is that text when the file is."""
    try:
        read = paths.config()
    except (paths.ConfigError, RecursionError) as e:
        return f"{type(e).__name__}: {e}"
    file = {key: read.get(key) for key in paths.CONFIG_KEYS}
    try:
        used = {
            "port": paths.bus_port(),
            "bus_url": paths.bus_url(),
            "doorbell_poll_sec": paths.doorbell_poll_sec(),
            "attach_dirs": paths.attach_dirs(),
        }
    except paths.ConfigError as e:
        used = f"{type(e).__name__}: {e}"
    return {"file": file, "used": used}


def with_environment(changes, ask):
    """What `ask()` returns while VARIABLES are as in `changes` ({name: bytes}) and else not set."""
    before = {name: os.environb.get(name.encode()) for name in VARIABLES}
    try:
        for name in VARIABLES:
            os.environb.pop(name.encode(), None)
        os.environb.update({name.encode(): value for name, value in changes.items()})
        return ask()
    finally:
        for name, value in before.items():
            os.environb.pop(name.encode(), None)
            if value is not None:
                os.environb[name.encode()] = value


def probe_environment(changes):
    kept = {k: v for k, v in os.environb.items() if k.decode("ascii", "replace") not in VARIABLES}
    return {**kept, **{name.encode(): value for name, value in changes.items()}}


def settings_problem(config, changes, word, python, answer):
    """(problem, "") or ("", what happened) for one config file and environment. Takes Python's
    answer and the probe's (exit code, stdout, stderr)."""
    code, out, err = answer
    if code not in (0, PROBE_REFUSED):
        return f"probe exit {code}: {err.strip()}", ""
    why, about = expected_refusal(python, changes, word, config)
    if code == 0:
        if why:
            return f"Rust takes {about}, which it must refuse ({why}); {str(python)[:200]}", ""
        same = json.dumps(json.loads(out), sort_keys=True) == json.dumps(python, sort_keys=True)
        return ("", "read") if same else (f"python {python} rust {out.strip()}", "")
    if not why:
        return f"only Python takes it; {err.strip()[:200]}", ""
    if out or subject(err, config) != about:
        return f"the refusal is not about {about}: {out}{err.strip()[:200]}", ""
    return "", why


def ask_probe(config, changes):
    return run_probe(["settings", "--config", config], env=probe_environment(changes))


def swapped_refusals(work):
    """[(name, problem, what happened)]: for one file after another at the same path, each wrong in
    its own way, the probe's own answer must be right and its answer to any other one a problem."""
    home = os.path.join(work, "swapped")
    config = os.path.join(home, paths.CONFIG_NAME)
    os.mkdir(home)
    asked = []
    for text, changes, word in WRONG_IN_ITS_OWN_WAY:
        if text is None:
            os.mkdir(config)
        else:
            with open(config, "wb") as fh:
                fh.write(text)
        python = with_environment({"TABC_HOME": os.fsencode(home), **changes}, python_answer)
        asked.append((text, changes, word, python, ask_probe(config, changes)))
        (os.rmdir if text is None else os.remove)(config)
    found = []
    for i, (text, changes, word, python, _) in enumerate(asked):
        for j, (other, _, _, _, answer) in enumerate(asked):
            problem = settings_problem(config, changes, word, python, answer)[0]
            if i != j:
                problem = "" if problem else "not noticed"
            found.append((f"{text!r} {changes} with the answer to {other!r}", problem, "judged"))
    return found


def judged_checks():
    """[(name, problem, what happened)]: answers a wrong probe could give must be problems."""
    config = "/c/config.json"
    taken = with_environment({"TABC_HOME": b"/none"}, python_answer)
    other = json.dumps({**taken, "used": {**taken["used"], "port": 1}})
    refused, about = f"ConfigError: {config}: port must be 1", f"{config}: port must be 1"
    wrong = (
        ("the key is not named", refused, (2, "", f"{config}: wrong")),
        ("the file is not named", refused, (2, "", "port must be 1")),
        ("another file is named", refused, (2, "", "/d/config.json: port must be 1")),
        ("a refusal that prints values", refused, (2, "{}", about)),
        ("a crash", refused, (101, "", about)),
        ("Rust takes it alone", refused, (0, "{}", "")),
        ("Python takes it alone", taken, (2, "", about)),
        ("another value", taken, (0, other, "")),
    )
    found = []
    for name, python, answer in wrong:
        problem = settings_problem(config, {}, "port", python, answer)[0]
        found.append((f"noticed: {name}", "" if problem else "not noticed", "judged"))
    return found


def file_jobs(cases, work):
    """[(name, config, environment, word)] for config files, then for paths that hold no file."""
    jobs = []
    for i, (text, word) in enumerate(cases):
        home = os.path.join(work, f"c{i}")
        os.mkdir(home)
        config = os.path.join(home, paths.CONFIG_NAME)
        with open(config, "wb") as fh:
            fh.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        jobs.append((repr(text)[:90], config, {}, word))
    empty, folder, closed = (os.path.join(work, n) for n in ("empty", "folder", "closed"))
    for home in (empty, folder, closed):
        os.mkdir(home)
    os.mkdir(os.path.join(folder, paths.CONFIG_NAME))
    shut = os.path.join(closed, paths.CONFIG_NAME)
    with open(shut, "w", encoding="ascii") as fh:
        fh.write("{}")
    os.chmod(shut, 0)
    if os.access(shut, os.R_OK):
        raise harness.Unmeasured("the file stays readable (run by the superuser?)")
    for name, home in (("no file", empty), ("no directory", os.path.join(work, "none")),
                       ("a directory", folder),
                       ("a file that may not be read", closed), ("a file as the directory", shut)):
        jobs.append((name, os.path.join(home, paths.CONFIG_NAME), {}, ""))
        below = os.path.join(home, os.fsdecode(b"n\xff"), paths.CONFIG_NAME)
        jobs.append((f"{name}, then a name that is not UTF-8", below, {}, ""))
    return jobs


def environment_jobs(texts, work):
    """[(name, config, environment, word)] for values from environment variables."""
    jobs = []
    files = {"plain": "{}", "port": '{"port": 9}',
             "url": '{"bus_url": "http://file/", "doorbell_poll_sec": 7}',
             "broken": '{"port": 0}', "differs": '{"bus_url": "http://h?"}'}
    words = {"differs": "bus_url"}
    configs = {}
    for name, text in files.items():
        os.mkdir(os.path.join(work, name))
        configs[name] = os.path.join(work, name, paths.CONFIG_NAME)
        with open(configs[name], "w", encoding="ascii") as fh:
            fh.write(text)
    urls = [b"", b" ", b"http://e", b" http://e// \n", b"/", b" / ", b"not a url",
            b"ftp://u:p@h/x?y", b"\x1chttp://e\x1f",
            "http://\ud55c".encode(), b"http://\xff"]
    for file, config in configs.items():
        for url in urls:
            jobs.append((f"{file}, TABC_BUS_URL={url!r}", config, {"TABC_BUS_URL": url},
                         words.get(file, "port")))
        for text in ("", " ", "5", "0", "two", "1_000"):
            jobs.append((f"{file}, DOORBELL_POLL_SEC={text!r}", config,
                         {"DOORBELL_POLL_SEC": text.encode()},
                         words.get(file, "port")))
    for text in texts:
        jobs.append((f"DOORBELL_POLL_SEC={text!r}", configs["plain"],
                     {"DOORBELL_POLL_SEC": text.encode()}, ""))
    jobs.append(("DOORBELL_POLL_SEC not UTF-8", configs["plain"], {"DOORBELL_POLL_SEC": b"\xff5"},
                 ""))
    return jobs


def python_config_path(changes, cwd):
    """The bytes of the config path Python uses in the directory `cwd`."""
    before = os.getcwd()
    os.chdir(cwd)
    try:
        return os.fsencode(with_environment(changes, paths.config_path))
    finally:
        os.chdir(before)


def python_ledger_path(changes, work):
    """The bytes of the ledger path tabus.bus uses. Importing it makes the state directory."""
    script = "import os, sys; from tabus import bus; sys.stdout.buffer.write(os.fsencode(bus.DB_PATH))"
    r = subprocess.run(
        [sys.executable, "-c", script],
        env={**probe_environment(changes), b"PYTHONPATH": os.fsencode(ROOT)},
        cwd=work,
        capture_output=True,
        timeout=harness.COMMAND_TIMEOUT_SEC,
    )
    if r.returncode != 0:
        raise harness.Unmeasured(f"tabus.bus: {r.stderr.decode(errors='replace')[-300:]}")
    return r.stdout


def path_problem(which, changes, cwd, python):
    """"" when the probe finds the file `which` at the bytes `python`."""
    code, out, err = run_probe(["state-paths"], env=probe_environment(changes), cwd=cwd)
    if code != 0:
        return f"probe exit {code}: {err.strip()}"
    found = bytes(json.loads(out)[which])
    return "" if found == python else f"python {python!r} rust {found!r}"


def untouched_homes(work):
    """[(name, problem, what happened)]: loading any script of this directory must leave an empty
    home directory empty."""
    here = os.path.dirname(os.path.abspath(__file__))
    scripts = sorted(name[:-3] for name in os.listdir(here) if name.endswith(".py"))
    found = []
    for script in scripts:
        home = os.path.join(work, f"home of {script}")
        os.mkdir(home)
        r = subprocess.run(
            [sys.executable, "-c", f"import {script}"],
            env={**probe_environment({"HOME": os.fsencode(home)}),
                 b"PYTHONPATH": os.fsencode(here)},
            cwd=work,
            capture_output=True,
            timeout=harness.COMMAND_TIMEOUT_SEC,
        )
        if r.returncode != 0:
            raise harness.Unmeasured(f"{script}: {r.stderr.decode(errors='replace')[-300:]}")
        made = os.listdir(home)
        found.append((f"home after loading {script}", f"found {made}" if made else "", "home"))
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seed", type=int, default=20261221)
    parser.add_argument("--cases", type=int, default=1500, help="random cases of each kind")
    args = parser.parse_args()
    if not os.path.exists(PROBE):
        raise harness.Unmeasured("probe binary missing: " + PROBE)
    rng = random.Random(args.seed)
    with tempfile.TemporaryDirectory(prefix="tabc-config-compare-") as work:
        jobs = file_jobs(written() + random_urls(rng, args.cases), work)
        jobs += environment_jobs(number_texts(rng, args.cases), work)
        # the environment of this process changes here, so Python answers before the probes start
        answers = [
            with_environment({"TABC_HOME": os.fsencode(os.path.dirname(config)), **changes},
                             python_answer)
            for _, config, changes, _ in jobs
        ]
        environments = path_environments(rng, args.cases, work)
        places = [
            ("config", changes, cwd, python_config_path(changes, cwd))
            for cwd in (work, "/")
            for changes in environments
        ]
        with concurrent.futures.ThreadPoolExecutor(PROBES_AT_ONCE) as pool:
            ledgers = ledger_environments(work)
            asked = pool.map(lambda c: python_ledger_path(c, work), ledgers)
            places += [("ledger", c, work, python) for c, python in zip(ledgers, asked)]
            given = pool.map(lambda job: ask_probe(job[1], job[2]), jobs)
            results = [
                (name, *settings_problem(config, changes, word, python, answer))
                for (name, config, changes, word), python, answer in zip(jobs, answers, given)
            ]
            results += [
                (f"{which} path in {cwd}, {changes}", problem, "path")
                for (which, changes, cwd, _), problem in zip(
                    places, pool.map(lambda place: path_problem(*place), places)
                )
            ]
        results += judged_checks() + swapped_refusals(work)
        results += untouched_homes(work)
    counts = collections.Counter(what for _, problem, what in results if not problem)
    failures = [f"{name}: {problem}" for name, problem, _ in results if problem]
    missing = [number for number in ("D3", "D4", "D5") if not counts[number]]
    failures += [f"no case shows the known difference {number}" for number in missing]
    for failure in failures:
        print("[FAIL]", failure.encode(errors="backslashreplace").decode())
    seen = ", ".join(f"{n} {what}" for what, n in sorted(counts.items()))
    print(f"RESULT: seed {args.seed}, {len(results)} checks, {len(failures)} wrong ({seen})")
    return EXIT_WRONG if failures else EXIT_OK


if __name__ == "__main__":
    try:
        code = main()
    except harness.Unmeasured as e:
        print(f"NOT MEASURED: {e}")
        code = EXIT_UNMEASURED
    sys.exit(code)
