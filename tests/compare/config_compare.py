#!/usr/bin/env python3
"""Compare the settings and state paths of Python and the tabc-probe binary (Rust) (G5).

1. Config files, written by hand and at random: both must refuse the file, or both read the same
   values. A refusal must name the file and the key.
2. Values from environment variables, over a config file.
3. Where the config file and the ledger are.

What Rust takes, Python must take with the same value. The other way round only the inputs
that known_difference() describes may differ, and those must. Config files are made in a new
temporary directory; no path of part 3 is opened by the probe.

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/config_compare.py [--seed N] [--cases N]
"""

import argparse
import collections
import concurrent.futures
import ipaddress
import json
import os
import random
import re
import subprocess
import sys
import tempfile

import harness
from cases_config import (
    ledger_environments,
    number_texts,
    path_environments,
    random_urls,
    written,
)
from python_side import paths
from rust_probe import PROBE, PROBE_REFUSED, ROOT, run_probe

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
PROBES_AT_ONCE = 8
VARIABLES = ("TABC_HOME", "TABC_DB", "TABC_BUS_URL", "DOORBELL_POLL_SEC", "HOME")

# The bus_url Rust takes from a config file; is_ipv6() checks the address in brackets.
ORIGIN = re.compile(r"(?i:https?)://(?:[A-Za-z0-9._-]+|\[(?P<six>[0-9A-Fa-f:.]+)\])(?::[0-9]{1,5})?/?")
SURROGATE = re.compile("[\ud800-\udfff]")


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


def expected_refusal(python, changes, word):
    """(why, name) of what Rust must refuse, or ("", "") when it must read the values. `why` is
    "refused" for what Python refuses too, else the number of the known difference; `name` is the
    environment variable or the key in the file, `word` when Python refuses the file. The file
    goes before the environment."""
    if isinstance(python, str):
        return "refused", word
    url, dirs = python["file"]["bus_url"], python["file"]["attach_dirs"]
    if SURROGATE.search(url or ""):
        return "D4", "bus_url"
    if SURROGATE.search("".join(dirs or [])):
        return "D4", "attach_dirs"
    if url is not None and not is_origin(url):
        return "D3", "bus_url"
    if isinstance(python["used"], str):
        return "refused", re.match(r"ConfigError: (\w+)", python["used"])[1]
    if SURROGATE.search(python["used"]["bus_url"]):
        return "D4", "TABC_BUS_URL"
    seconds = changes.get("DOORBELL_POLL_SEC", b"").decode().strip()
    if "_" in seconds or not seconds.isascii():
        return "D5", "DOORBELL_POLL_SEC"
    return "", ""


def is_origin(url):
    shape = ORIGIN.fullmatch(url)
    return bool(shape) and (shape["six"] is None or is_ipv6(shape["six"]))


def is_ipv6(text):
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False


def settings_problem(config, changes, word, python, answer):
    """(problem, "") or ("", what happened) for one config file and environment. Takes Python's
    answer and the probe's (exit code, stdout, stderr)."""
    code, out, err = answer
    if code not in (0, PROBE_REFUSED):
        return f"probe exit {code}: {err.strip()}", ""
    why, name = expected_refusal(python, changes, word)
    if code == 0:
        if why:
            return f"Rust takes {name!r}, which it must refuse ({why}); {str(python)[:200]}", ""
        same = json.dumps(json.loads(out), sort_keys=True) == json.dumps(python, sort_keys=True)
        return ("", "read") if same else (f"python {python} rust {out.strip()}", "")
    if not why:
        return f"only Python takes it; {err.strip()[:200]}", ""
    file = os.fsencode(config).decode(errors="replace")
    in_file = name not in VARIABLES
    if out or name not in err or (file in err) != in_file:
        place = file if in_file else "the environment"
        return f"the refusal is not about {name!r} in {place}: {out}{err.strip()[:200]}", ""
    return "", why


def ask_probe(config, changes):
    return run_probe(["settings", "--config", config], env=probe_environment(changes))


def judged_checks():
    """[(name, problem, what happened)]: answers a wrong probe could give must be problems."""
    config = "/c/config.json"
    seconds = {"DOORBELL_POLL_SEC": b"two"}
    taken = with_environment({"TABC_HOME": b"/none"}, python_answer)
    other = json.dumps({**taken, "used": {**taken["used"], "port": 1}})
    about_file, about_variable = f"{config}: port is wrong", "DOORBELL_POLL_SEC is wrong"
    file_refused = f"ConfigError: {config}: port must be"
    variable = {**taken, "used": "ConfigError: DOORBELL_POLL_SEC='two' is not a number"}
    wrong = (
        ("the variable is named, the file is wrong", seconds, file_refused, (2, "",
                                                                             about_variable)),
        ("the file is named, the variable is wrong", seconds, variable, (2, "", about_file)),
        ("the key is not named", {}, file_refused, (2, "", f"{config}: wrong")),
        ("the file is not named", {}, file_refused, (2, "", "port is wrong")),
        ("a refusal that prints values", {}, file_refused, (2, "{}", about_file)),
        ("a crash", {}, file_refused, (101, "", about_file)),
        ("Rust takes it alone", {}, file_refused, (0, "{}", "")),
        ("Python takes it alone", {}, taken, (2, "", about_file)),
        ("another value", {}, taken, (0, other, "")),
    )
    return [
        (f"noticed: {name}", "" if settings_problem(config, *given)[0] else "not noticed", "judged")
        for name, changes, python, answer in wrong
        for given in [(changes, "port", python, answer)]
    ]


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
        results += judged_checks()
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
