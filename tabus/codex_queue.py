"""Codex thread identity for codex-queue routes: canonical thread ids and capture of the current thread.

Notification delivery to the thread is done by codex_coalesce through the app-server queue API.
"""

import os
from pathlib import Path
import subprocess
import uuid

from .terminal_frontend import NO_TTY, VERSION_PART

CODEX_QUEUE_ADAPTER = "codex-queue"


DESKTOP_ROOT = Path("/Applications/ChatGPT.app/Contents")
DESKTOP_CODEX = str(DESKTOP_ROOT / "Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
DESKTOP_HELPER_ROOT = (DESKTOP_ROOT / "Frameworks/Codex Framework.framework/Versions").parts
DESKTOP_HELPER_TAIL = ("Helpers", "Codex (Aperitif).app", "Contents", "MacOS", "Codex (Aperitif)")
DESKTOP_APP = str(DESKTOP_ROOT / "MacOS/ChatGPT")
MANAGED_DAEMON_ARGS = ["app-server", "--listen", "unix://",
                       "--analytics-default-enabled", "--managed-daemon"]
DAEMON_TTYS = (NO_TTY, "?")


def is_desktop_helper(executable):
    """A real executable path -> True only for the ChatGPT app's Codex (Aperitif) helper under one VERSION_PART version directory."""
    parts = Path(executable).parts
    head, tail = len(DESKTOP_HELPER_ROOT), len(DESKTOP_HELPER_TAIL)
    if len(parts) != head + 1 + tail:
        return False
    return (parts[:head] == DESKTOP_HELPER_ROOT and parts[head + 1:] == DESKTOP_HELPER_TAIL
            and VERSION_PART.fullmatch(parts[head]) is not None)


def is_desktop_app_server(args):
    """Argv -> True when it is codex, then zero or more "-c <value>" pairs, then "app-server"."""
    if not args or os.path.basename(args[0]) != "codex":
        return False
    i = 1
    while i < len(args) and args[i] == "-c":
        if i + 1 >= len(args) or not args[i + 1]:
            return False
        i += 2
    return i < len(args) and args[i] == "app-server"


def _desktop_chain(server_pid, server_info, inspect, executable_of):
    """Boundary pid and info -> [(pid, info, executable)] for server, helper and app, or None unless all match."""
    helper_pid = server_info[1]
    helper = inspect(helper_pid)
    if helper is None:
        return None
    app_pid = helper[1]
    app = inspect(app_pid)
    if app is None or app[1] != 1:
        return None
    chain = [(server_pid, server_info, DESKTOP_CODEX),
             (helper_pid, helper, executable_of(helper_pid)),
             (app_pid, app, executable_of(app_pid))]
    if not chain[1][2] or not is_desktop_helper(chain[1][2]) or chain[2][2] != DESKTOP_APP:
        return None
    if any(info[0] != server_info[0] or info[4] not in DAEMON_TTYS for _, info, _ in chain):
        return None
    return chain


def capture_current_thread():
    """The current CODEX_THREAD_ID, or None unless the first ancestor in another session is a recognized Codex app-server.

    Recognized: the standalone managed daemon, or the ChatGPT desktop app's bundled app-server under its
    Codex (Aperitif) helper and the app itself. This identifies the execution product, not thread ownership;
    same-OS-user environment forgery is outside this local routing check.
    """
    from .terminal_frontend import process_info, native_executable, executable_kind
    import pwd
    try:
        target = current_thread()
        uid = os.getuid()
        home = pwd.getpwuid(uid).pw_dir
        session = os.getsid(0)
        pid = os.getpid()
        seen = set()
        for _ in range(64):
            if pid <= 1 or pid in seen:
                return None
            seen.add(pid)
            info = process_info(pid)
            if info is None or info[0] != uid:
                return None
            if os.getsid(pid) != session:
                executable = native_executable(pid)
                if executable == DESKTOP_CODEX:
                    if not is_desktop_app_server(info[5]):
                        return None
                    chain = _desktop_chain(pid, info, process_info, native_executable)
                    if chain is None:
                        return None
                    for p, first, exe in chain:
                        if process_info(p) != first or native_executable(p) != exe:
                            return None
                    return target
                if not executable or executable_kind(executable, home) != "codex":
                    return None
                if info[2] != pid or info[4] not in DAEMON_TTYS:
                    return None
                args = info[5]
                if os.path.basename(args[0]) != "codex" or args[1:] != MANAGED_DAEMON_ARGS:
                    return None
                if process_info(pid) != info or native_executable(pid) != executable:
                    return None
                return target
            pid = info[1]
    except (OSError, ValueError, TypeError, IndexError, subprocess.SubprocessError):
        return None
    return None


def thread_id(value):
    """Require a canonical UUID; session names are not routing identities."""
    if not isinstance(value, str):
        raise ValueError("Codex thread must be a canonical UUID")
    try:
        valid = str(uuid.UUID(value)) == value
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Codex thread must be a canonical UUID")
    return value


def current_thread(environ=None):
    """Read the execution context, not the shared daemon's inherited tab ID.

    This is a candidate identity only, not proof of terminal ownership.
    Registration must separately validate the Codex execution context.
    """
    env = os.environ if environ is None else environ
    return thread_id(env.get("CODEX_THREAD_ID"))
