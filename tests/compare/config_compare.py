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
from rust_probe import PROBE, PROBE_REFUSED, ROOT, run_probe

sys.path.insert(0, ROOT)
from tabus import paths  # noqa: E402

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
PROBES_AT_ONCE = 8
VARIABLES = ("TABC_HOME", "TABC_DB", "TABC_BUS_URL", "DOORBELL_POLL_SEC", "HOME")

# The bus_url Rust takes from a config file; is_ipv6() checks the address in brackets.
ORIGIN = re.compile(r"(?i:https?)://(?:[A-Za-z0-9._-]+|\[(?P<six>[0-9A-Fa-f:.]+)\])(?::[0-9]{1,5})?/?")
SURROGATE = re.compile("[\ud800-\udfff]")


def python_answer():
    """{"file", "used"} as Python reads them now, or the refusal as text."""
    try:
        read = paths.config()
        return {
            "file": {key: read.get(key) for key in paths.CONFIG_KEYS},
            "used": {
                "port": paths.bus_port(),
                "bus_url": paths.bus_url(),
                "doorbell_poll_sec": paths.doorbell_poll_sec(),
                "attach_dirs": paths.attach_dirs(),
            },
        }
    except (paths.ConfigError, RecursionError) as e:
        return f"{type(e).__name__}: {e}"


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


def known_difference(python, changes):
    """The number of the known difference that lets Rust refuse what Python takes, or ""."""
    url, dirs = python["file"]["bus_url"], python["file"]["attach_dirs"]
    if SURROGATE.search("".join([url or "", *(dirs or []), python["used"]["bus_url"]])):
        return "D4"
    if url is not None:
        shape = ORIGIN.fullmatch(url)
        if not shape or (shape["six"] and not is_ipv6(shape["six"])):
            return "D3"
    seconds = changes.get("DOORBELL_POLL_SEC", b"").decode().strip()
    if "_" in seconds or not seconds.isascii():
        return "D5"
    return ""


def is_ipv6(text):
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False


def settings_problem(config, changes, word, python):
    """(problem, "") or ("", what happened) for one config file and environment, and Python's
    answer."""
    code, out, err = run_probe(["settings", "--config", config], env=probe_environment(changes))
    if code not in (0, PROBE_REFUSED):
        return f"probe exit {code}: {err.strip()}", ""
    known = "" if isinstance(python, str) else known_difference(python, changes)
    if code == 0:
        if isinstance(python, str):
            return f"only Rust takes it; {python[:200]}", ""
        if known:
            return f"Rust takes what {known} says it refuses", ""
        same = json.dumps(json.loads(out), sort_keys=True) == json.dumps(python, sort_keys=True)
        return ("", "read") if same else (f"python {python} rust {out.strip()}", "")
    if not isinstance(python, str) and not known:
        return f"only Python takes it; {err.strip()[:200]}", ""
    from_environment = any(name in err for name in changes)
    if not from_environment and (config not in err or word not in err):
        return f"the refusal does not name {config} and {word!r}: {err.strip()[:200]}", ""
    return "", known or "refused"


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
    return jobs


def environment_jobs(texts, work):
    """[(name, config, environment, word)] for values from environment variables."""
    jobs = []
    files = {"plain": "{}", "port": '{"port": 9}',
             "url": '{"bus_url": "http://file/", "doorbell_poll_sec": 7}',
             "broken": '{"port": 0}'}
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
            jobs.append((f"{file}, TABC_BUS_URL={url!r}", config, {"TABC_BUS_URL": url}, "port"))
        for text in ("", " ", "5", "0", "two"):
            jobs.append((f"{file}, DOORBELL_POLL_SEC={text!r}", config,
                         {"DOORBELL_POLL_SEC": text.encode()}, "port"))
    for text in texts:
        jobs.append((f"DOORBELL_POLL_SEC={text!r}", configs["plain"],
                     {"DOORBELL_POLL_SEC": text.encode()}, ""))
    jobs.append(("DOORBELL_POLL_SEC not UTF-8", configs["plain"], {"DOORBELL_POLL_SEC": b"\xff5"},
                 ""))
    return jobs


def python_config_path(changes, work):
    """The bytes of the config path Python uses in the directory `work`."""
    before = os.getcwd()
    os.chdir(work)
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


def path_problem(which, changes, work, python):
    """"" when the probe finds the file `which` at the bytes `python`."""
    code, out, err = run_probe(["state-paths"], env=probe_environment(changes), cwd=work)
    if code != 0:
        return f"probe exit {code}: {err.strip()}"
    found = bytes(json.loads(out)[which])
    return "" if found == python else f"python {python!r} rust {found!r}"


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
        places = [("config", c, python_config_path(c, work)) for c in path_environments(rng,
                                                                                        args.cases,
                                                                                        work)]
        with concurrent.futures.ThreadPoolExecutor(PROBES_AT_ONCE) as pool:
            ledgers = ledger_environments(work)
            asked = pool.map(lambda c: python_ledger_path(c, work), ledgers)
            places += [("ledger", c, python) for c, python in zip(ledgers, asked)]
            results = [
                (job[0], *found)
                for job, found in zip(
                    jobs, pool.map(lambda j, a: settings_problem(j[1], j[2], j[3], a), jobs,
                                   answers)
                )
            ]
            problems = pool.map(lambda p: path_problem(p[0], p[1], work, p[2]), places)
            results += [
                (f"{which} path, {changes}", problem, "path")
                for (which, changes, _), problem in zip(places, problems)
            ]
    counts = collections.Counter(what for _, problem, what in results if not problem)
    failures = [f"{name}: {problem}" for name, problem, _ in results if problem]
    failures += [f"no case shows the known difference {n}" for n in ("D3", "D4",
                                                                     "D5") if not counts[n]]
    for failure in failures:
        print(f"[FAIL] {failure}")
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
