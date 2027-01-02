#!/usr/bin/env python3
"""Builds tabd and tabc for release and prints where the programs are that this build made, as one
NAME=PATH a line.

Neither program holds any of five paths: the home directory, the compiler, the home of cargo, rust/
of this checkout and the build directory. No other path is looked for.
With --with-probe also tabc-probe, which only the comparisons use: it is not looked at.
Exit codes: 0 built, 1 a build failed, named no single program, or one of the five is in a program
(then no path is printed), 2 wrong usage.
"""
import argparse
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "compare"))

from all import PROGRAMS, built_program  # noqa: E402

RUST = os.path.join(ROOT, "rust")
SEPARATOR = "\x1f"  # between the flags in CARGO_ENCODED_RUSTFLAGS
PROBE = "tabc-probe"
RELEASED = tuple(name for name in PROGRAMS if name != PROBE)


class Failed(Exception):
    """There is no program to hand out; the argument says what is wrong."""


def output(*command):
    return subprocess.run(command, cwd=RUST, check=True, stdout=subprocess.PIPE, text=True).stdout


def built(names, flags):
    """Builds these programs with one call of cargo; {name: the path cargo says it made or found fresh}."""
    packages = [word for name in names for word in ("--package", name)]
    command = ["cargo", "build", "--release", "--locked", *packages, "--message-format=json-render-diagnostics"]
    done = subprocess.run(command, cwd=RUST, env={**os.environ, **flags}, stdout=subprocess.PIPE, text=True)
    if done.returncode != 0:
        raise Failed(f"cargo ended with {done.returncode}")
    found = {name: built_program(done.stdout.splitlines(), name) for name in names}
    for name, path in found.items():
        if path is None:
            raise Failed(f"cargo named no single {name}")
    return found


def look_at(program, paths):
    """Failed when one of the paths is in the program."""
    with open(program, "rb") as fh:
        content = fh.read()
    left = [path for path in paths if os.fsencode(path) in content]
    if left:
        raise Failed(f"{program} holds {', '.join(left)}")


def programs(is_with_probe):
    """{name: path} of what was built, the programs to hand out looked at."""
    home = os.path.expanduser("~")
    cargo_home = os.path.realpath(os.environ.get("CARGO_HOME") or os.path.join(home, ".cargo"))
    target = json.loads(output("cargo", "metadata", "--no-deps", "--offline", "--format-version", "1"))["target_directory"]
    # Of two that fit a path the later one counts, so the widest comes first.
    names = {
        home: "/home",
        output("rustc", "--print", "sysroot").strip(): "/rust",
        cargo_home: "/cargo",
        RUST: "/tabc",
        target: "/build",
    }
    flags = {
        "CARGO_ENCODED_RUSTFLAGS": SEPARATOR.join(f"--remap-path-prefix={path}={name}" for path, name in names.items()),
        "CFLAGS": " ".join(f"-ffile-prefix-map={path}={name}" for path, name in names.items()),
    }
    found = built(RELEASED, flags)
    for program in found.values():
        look_at(program, names)
    # The probe is built by a call of its own, with the same flags.
    return {**found, **built((PROBE,), flags)} if is_with_probe else found


def main():
    parser = argparse.ArgumentParser(description="Build tabd and tabc for release.")
    parser.add_argument("--with-probe", action="store_true", help="also build tabc-probe, for the comparisons")
    try:
        found = programs(parser.parse_args().with_probe)
    except Failed as e:
        print(f"failed: {e}", file=sys.stderr)
        return 1
    print("\n".join(f"{name}={path}" for name, path in found.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
