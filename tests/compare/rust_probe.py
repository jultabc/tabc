"""Where the tabc-probe binary (Rust) is, the exit codes it answers with, and running it."""

import os
import subprocess

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROBE = os.path.join(ROOT, "rust", "target", "debug", "tabc-probe")
PROBE_REFUSED, PROBE_TRY_AGAIN = 2, 75


def run_probe(args):
    """(exit code, stdout, stderr) of one probe run."""
    r = subprocess.run([PROBE] + args, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr
