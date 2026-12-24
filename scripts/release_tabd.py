#!/usr/bin/env python3
"""Builds tabd for release, without the paths of this machine in it, and prints where it is.

Exit codes: 0 built, 1 the build failed or a path of this machine is still in the program.
"""
import json
import os
import subprocess
import sys

RUST = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "rust")
SEPARATOR = "\x1f"  # between the flags in CARGO_ENCODED_RUSTFLAGS


def output(*command):
    return subprocess.run(command, cwd=RUST, check=True, stdout=subprocess.PIPE, text=True).stdout


def main():
    cargo_home = os.path.realpath(os.environ.get("CARGO_HOME") or os.path.expanduser("~/.cargo"))
    target = json.loads(output("cargo", "metadata", "--no-deps", "--offline", "--format-version", "1"))["target_directory"]
    # Of two that fit a path the later one counts, so the widest comes first.
    names = {
        os.path.expanduser("~"): "/home",
        output("rustc", "--print", "sysroot").strip(): "/rust",
        cargo_home: "/cargo",
        RUST: "/tabc",
        target: "/build",
    }
    flags = {
        "CARGO_ENCODED_RUSTFLAGS": SEPARATOR.join(f"--remap-path-prefix={path}={name}" for path, name in names.items()),
        "CFLAGS": " ".join(f"-ffile-prefix-map={path}={name}" for path, name in names.items()),
    }
    if subprocess.run(["cargo", "build", "--release", "--locked", "--package", "tabd"], cwd=RUST, env={**os.environ, **flags}).returncode:
        return 1
    program = os.path.join(target, "release", "tabd")
    with open(program, "rb") as fh:
        built = fh.read()
    left = [path for path in names if os.fsencode(path) in built]
    if left:
        print(f"failed: {program} holds {', '.join(left)}", file=sys.stderr)
        return 1
    print(program)
    return 0


if __name__ == "__main__":
    sys.exit(main())
