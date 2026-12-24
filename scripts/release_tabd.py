#!/usr/bin/env python3
"""Builds tabd for release and prints where the program is that this build made.

The program holds none of five paths: the home directory, the compiler, the home of cargo, rust/ of
this checkout and the build directory. No other path is looked for.
Exit codes: 0 built, 1 the build failed, named no program, or one of the five is in it.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "compare"))

from all import built_program  # noqa: E402

RUST = os.path.join(ROOT, "rust")
SEPARATOR = "\x1f"  # between the flags in CARGO_ENCODED_RUSTFLAGS


def output(*command):
    return subprocess.run(command, cwd=RUST, check=True, stdout=subprocess.PIPE, text=True).stdout


def built(flags):
    """Builds tabd; the program cargo says it made or found fresh, or None."""
    command = ["cargo", "build", "--release", "--locked", "--package", "tabd", "--message-format=json-render-diagnostics"]
    done = subprocess.run(command, cwd=RUST, env={**os.environ, **flags}, stdout=subprocess.PIPE, text=True)
    return built_program(done.stdout.splitlines(), "tabd") if done.returncode == 0 else None


def main():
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
    program = built(flags)
    if not program:
        print("failed: cargo built no tabd", file=sys.stderr)
        return 1
    with open(program, "rb") as fh:
        content = fh.read()
    left = [path for path in names if os.fsencode(path) in content]
    if left:
        print(f"failed: {program} holds {', '.join(left)}", file=sys.stderr)
        return 1
    print(program)
    return 0


if __name__ == "__main__":
    sys.exit(main())
