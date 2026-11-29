"""Verify a foreground terminal owner without a product-name allowlist.

This is local routing evidence, not an isolation boundary against a malicious
process running as the same OS user. Missing terminal evidence fails closed.
"""

import ctypes
import functools
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys

from .process_argv import native_arguments


VERSION_PART = re.compile(r"[0-9][A-Za-z0-9.+_-]*")


@functools.lru_cache(maxsize=1)
def _libproc():
    """-> libproc with proc_pidpath and proc_pidinfo typed (macOS only)."""
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_pidpath.restype = ctypes.c_int
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                 ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    return lib


@functools.lru_cache(maxsize=1)
def _devname():
    """-> libc devname(dev, type) typed to return bytes or None (macOS only)."""
    fn = ctypes.CDLL(None).devname
    fn.argtypes = [ctypes.c_uint32, ctypes.c_uint16]
    fn.restype = ctypes.c_char_p
    return fn


def native_executable(pid):
    if sys.platform == "darwin":
        buf = ctypes.create_string_buffer(4096)
        if _libproc().proc_pidpath(int(pid), buf, len(buf)) <= 0:
            return None
        return os.path.realpath(os.fsdecode(buf.value))
    if sys.platform.startswith("linux"):
        return os.path.realpath(os.readlink(f"/proc/{int(pid)}/exe"))
    return None


def executable_kind(executable, user_home):
    """Match actual native distribution paths, not argv[0] or a process title."""
    path = Path(executable)
    roots = (
        (Path(user_home) / ".codex/packages/standalone/releases", "codex"),
        (Path(user_home) / ".local/share/claude/versions", "claude"),
        (Path("/opt/homebrew/Caskroom/claude-code"), "claude-brew"),
        (Path("/opt/homebrew/Caskroom/claude-code@latest"), "claude-brew"),
        (Path("/usr/local/Caskroom/claude-code"), "claude-brew"),
        (Path("/usr/local/Caskroom/claude-code@latest"), "claude-brew"),
    )
    for root, kind in roots:
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            continue
        if not parts or not VERSION_PART.fullmatch(parts[0]):
            continue
        if kind == "codex" and len(parts) == 3 and parts[1:] == ("bin", "codex"):
            return "codex"
        if kind == "claude" and len(parts) == 1:
            return "claude"
        if kind == "claude-brew" and len(parts) == 2 and parts[1] == "claude":
            return "claude"
    return None


def interactive_arguments(kind, argv):
    """Legacy argument classifier; not used by generic route registration."""
    if not argv or os.path.basename(argv[0]) != kind:
        return False
    flags = {
        "codex": {"--no-alt-screen", "--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--search"},
        "claude": {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--continue", "-c"},
    }[kind]
    values = {
        "codex": {"-m", "--model", "-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval", "-C", "--cd"},
        "claude": {"--model", "--permission-mode"},
    }[kind]
    args = list(argv[1:])
    if kind == "codex" and args and args[0] == "resume":
        args.pop(0)
        flags = flags | {"--last", "--all"}
        if args and not args[0].startswith("-"):
            reference = args.pop(0)
            if not _session_reference(reference):
                return False
    while args:
        arg = args.pop(0)
        option, equals, value = arg.partition("=")
        if equals and option.startswith("--"):
            if option in values and value:
                continue
            if kind == "claude" and option == "--resume" and _session_reference(value):
                continue
            return False
        if arg in flags:
            continue
        if kind == "claude" and arg in ("--resume", "-r"):
            if args and not args[0].startswith("-"):
                if not _session_reference(args.pop(0)):
                    return False
            continue
        if arg in values and args and args[0] and not args[0].startswith("-"):
            args.pop(0)
            continue
        return False
    return True


def _session_reference(value):
    # Existing interactive sessions can be resumed by name, not only UUID.
    return (re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None
            and value not in {"app-server", "mcp-server", "exec", "headless"})


class _BsdInfo(ctypes.Structure):
    """struct proc_bsdinfo from <sys/proc_info.h> (PROC_PIDTBSDINFO)."""

    _fields_ = [(name, ctypes.c_uint32) for name in (
        "pbi_flags", "pbi_status", "pbi_xstatus", "pbi_pid", "pbi_ppid", "pbi_uid",
        "pbi_gid", "pbi_ruid", "pbi_rgid", "pbi_svuid", "pbi_svgid", "rfu_1")] + [
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32)] + [
        (name, ctypes.c_uint32) for name in (
            "pbi_nfiles", "pbi_pgid", "pbi_pjobc", "e_tdev", "e_tpgid")] + [
        ("pbi_nice", ctypes.c_int32), ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64)]


PROC_PIDTBSDINFO = 3
NODEV = 0xFFFFFFFF
NO_TTY = "??"
UNREADABLE = object()


def _signed(value):
    """A uint32 field -> the signed pid_t value ps prints."""
    return value - (1 << 32) if value >= (1 << 31) else value


def _darwin_row(pid, proc_pidinfo=None, devname=None):
    """A pid -> (uid, ppid, pgid, tpgid, tty) from libproc; UNREADABLE when libproc returns nothing; None when what it returns is wrong."""
    proc_pidinfo = proc_pidinfo or _libproc().proc_pidinfo
    devname = devname or _devname()
    info = _BsdInfo()
    size = ctypes.sizeof(info)
    returned = proc_pidinfo(int(pid), PROC_PIDTBSDINFO, 0, ctypes.byref(info), size)
    if returned <= 0:
        return UNREADABLE
    if returned != size:
        return None
    if info.pbi_pid != int(pid):
        return None
    if info.e_tdev == NODEV:
        tty = NO_TTY
    else:
        name = devname(info.e_tdev, stat.S_IFCHR)
        if not name:
            return None
        tty = os.fsdecode(name)
    return (info.pbi_uid, _signed(info.pbi_ppid), _signed(info.pbi_pgid),
            _signed(info.e_tpgid), tty)


def _ps_row(pid):
    """A pid -> (uid, ppid, pgid, tpgid, tty) from ps, or None."""
    row = subprocess.run(
        ["ps", "-p", str(pid), "-o", "uid=,ppid=,pgid=,tpgid=,tty="],
        capture_output=True, text=True, timeout=1, check=False,
    )
    fields = row.stdout.split()
    if row.returncode or len(fields) != 5:
        return None
    return (int(fields[0]), int(fields[1]), int(fields[2]), int(fields[3]), fields[4])


def process_row(pid):
    """A pid -> (uid, ppid, pgid, tpgid, tty), or None; on macOS libproc, and ps only when libproc returns nothing."""
    if sys.platform == "darwin":
        row = _darwin_row(pid)
        if row is not UNREADABLE:
            return row
        try:
            return _ps_row(pid)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    return _ps_row(pid)


def process_info(pid):
    """A pid -> process_row(pid) plus (args,), or None when either is unproved."""
    row = process_row(pid)
    if row is None:
        return None
    args = native_arguments(pid)
    if not args:
        return None
    return row + (args,)


def input_terminal(pid):
    """Resolve fd 0, not inherited environment variables or a process name."""
    if sys.platform.startswith("linux"):
        return os.path.realpath(os.readlink(f"/proc/{int(pid)}/fd/0"))
    if sys.platform == "darwin":
        result = subprocess.run(
            ["/usr/sbin/lsof", "-a", "-p", str(int(pid)), "-d", "0", "-Fn"],
            capture_output=True, text=True, timeout=1, check=False,
        )
        names = [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]
        if result.returncode == 0 and len(names) == 1:
            return names[0]
    return None


def foreground_frontend_tty(pid, expected_tty, inspect=None, executable=None,
                            uid=None, user_home=None, stdin_terminal=None):
    """Only the boundary parent itself may qualify; never walk past a server."""
    inspect = inspect or process_info
    executable = executable or native_executable
    stdin_terminal = stdin_terminal or input_terminal
    uid = os.getuid() if uid is None else uid
    try:
        user_home = pwd.getpwuid(uid).pw_dir if user_home is None else user_home
        before = inspect(pid)
        if before is None:
            return None
        owner, _parent, group, foreground, tty, argv = before
        if owner != uid or not (pid == group == foreground) or tty != expected_tty:
            return None
        path = executable(pid)
        # Generic terminal routing is independent of kind and installation path.
        # The immediate boundary parent must own the foreground group AND read
        # from that terminal. A pipe-backed server is not a terminal recipient.
        input_path = "/dev/" + expected_tty.removeprefix("/dev/")
        if not path or stdin_terminal(pid) != input_path:
            return None
        # Recheck mutable process state around executable and command inspection.
        if (inspect(pid) != before or executable(pid) != path
                or stdin_terminal(pid) != input_path):
            return None
        return tty
    except (OSError, ValueError, TypeError, KeyError, ctypes.ArgumentError,
            subprocess.SubprocessError):
        return None
