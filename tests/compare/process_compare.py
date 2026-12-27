#!/usr/bin/env python3
"""Compare what Python and Rust see of every process of this machine: its row in the process table,
its arguments, its file, and whether a command started by it would count as one in a terminal or in
Codex.

A process that is not the same before and after is left out. Arguments are compared and never shown.

Exit 0 = the same, 1 = something differs, 2 = nothing could be measured.
"""

import json
import os
import subprocess
import sys
from unittest import mock

from python_side import codex_queue, process_argv, route_capture, terminal_frontend
from rust_probe import run_probe

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
AT_ONCE = 60
THREAD = "0fc9e5d4-1a2b-4c3d-8e9f-a0b1c2d3e4f5"
NO_SESSION = 0
NO_TERMINAL = ("??", "?", "", "-")


def quiet(ask, *given):
    """What is asked, or None where Python raises an error of the system."""
    try:
        return ask(*given)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def in_codex(pid, session):
    """Whether a command at this process and in this session would be one of Codex."""
    with mock.patch.object(codex_queue.os, "getpid", return_value=pid), mock.patch.object(codex_queue.os, "getsid", side_effect=lambda one, real=os.getsid: real(one) if one else session):
        return codex_queue.capture_current_thread() == THREAD


def seen(pid):
    """What Python says of one process, in the shape of the probe."""
    row, arguments, executable, session = quiet(terminal_frontend.process_row, pid), quiet(process_argv.native_arguments, pid), quiet(terminal_frontend.native_executable, pid), quiet(os.getsid, pid)
    terminal = route_capture.terminal_tty(start_pid=pid, streams=(), session_id=session) if session is not None else None
    return {
        "pid": pid,
        "row": row and [row[0] % 2**32, *row[1:4], None if row[4] in NO_TERMINAL else row[4]],
        "arguments": [list(os.fsencode(one)) for one in arguments] if arguments else None,
        "executable": executable and list(os.fsencode(executable)),
        "session": session,
        # Without a session there is nothing to walk; the terminal of the process itself counts.
        "terminal": terminal if session is not None else (row[4] if row and row[4] not in NO_TERMINAL else None),
        "in_codex": session is not None and in_codex(pid, session),
        "a_command_in_codex": in_codex(pid, NO_SESSION),
    }


def main():
    os.environ["CODEX_THREAD_ID"] = THREAD
    listed = subprocess.run(["ps", "-axo", "pid="], capture_output=True, text=True, check=True).stdout.split()
    pids = [int(pid) for pid in listed] + [0, 2**22 + 12345]
    compared, wrong, counts = 0, [], {"terminal": 0, "a_command_in_codex": 0, "arguments": 0, "executable": 0}
    for first in range(0, len(pids), AT_ONCE):
        some = pids[first : first + AT_ONCE]
        before = [seen(pid) for pid in some]
        code, out, err = run_probe(["processes", "--pids", ",".join(map(str, some))])
        if code != EXIT_OK:
            print(f"could not be measured: {err[-300:]}")
            return EXIT_UNMEASURED
        after = [seen(pid) for pid in some]
        for python, rust, again in zip(before, json.loads(out), after):
            if python != again:
                continue
            compared += 1
            for name in counts:
                counts[name] += bool(python[name])
            for name in python:
                if python[name] != rust[name]:
                    shown = "" if name == "arguments" else f": python {python[name]} rust {rust[name]}"
                    wrong.append(f"  process {python['pid']}, {name}{shown}")
    print("\n".join(wrong[:20]))
    print(f"{compared} of {len(pids)} processes stood still: {counts['terminal']} in a terminal, {counts['a_command_in_codex']} of Codex, {counts['arguments']} with arguments, {counts['executable']} with a file")
    if not compared:
        return EXIT_UNMEASURED
    print(f"RESULT: {len(wrong)} differences" if wrong else f"RESULT: all {compared} hold")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
