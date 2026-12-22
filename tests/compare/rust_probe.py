"""Where the tabc-probe binary (Rust) is, the exit codes it answers with, and running it."""

import os
import subprocess

from all import PROBE_VARIABLE
from harness import COMMAND_TIMEOUT_SEC, Unmeasured

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
# The program all.py has built; for a script run alone, the one in cargo's usual place.
PROBE = os.environ.get(PROBE_VARIABLE) or os.path.join(
    ROOT, "rust", "target", "debug", "tabc-probe"
)
PROBE_REFUSED, PROBE_TRY_AGAIN = 2, 75


def run_probe(args, env=None, cwd=None):
    """(exit code, stdout, stderr) of one probe run; Unmeasured when it does not end in time.
    `env` and `cwd` are those of the probe; None is this process's own."""
    try:
        r = subprocess.run(
            [PROBE] + args,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SEC,
            env=env,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as e:
        raise Unmeasured(f"no answer within {COMMAND_TIMEOUT_SEC}s: {args[0]}") from e
    return r.returncode, r.stdout, r.stderr
