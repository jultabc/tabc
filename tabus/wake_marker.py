"""Wake marker files: the tabd writer and the names, formats and constants `tabc wait` shares with the shell wait.

marker_path(home, port, node) -> the marker file path for one node on one tabd port
marker_line(boot, seq, unread, ring) -> one marker line "v4 <boot> <seq> <unread> <ring>\\n"
parse_marker(text) -> (boot, seq, unread, ring), or None unless the text is exactly one v4 line
lean_fields(answer) -> (boot, seq, unread) from a /status answer's "lean" field, or None unless it is well formed
stale_elapsed(wall_delta, checks) -> seconds since the marker last moved: the larger of the wall-clock delta and checks * LEAN_CHECK_SEC
port_of_url(url) -> the port of an http(s) URL, or None
shell_available() -> True when the packaged shell wait can be started on this machine
LeanMarkers(home, port, sample) -> the tabd side: registered nodes, the writer thread, and the fresh /status sample
"""

import hashlib
import os
import secrets
import stat
import sys
import threading
import time
import urllib.parse

MARKER_VERSION = "v4"
MARKER_DIRNAME = "wake"
MARKER_NAME_HEX = 32
LEAN_QUERY = "lean=1"
LEAN_CHECK_SEC = 2
STALE_CHECKS = 5
RECHECK_SEC = 300
LEAN_REGISTRATION_SEC = 2 * RECHECK_SEC
LEAN_EXIT_DEADLINE_SEC = 60
SHELL_PATH = "/bin/sh"
SHELL_SCRIPT = "wait_lean.sh"
MARKER_FILE_MODE = 0o600
MARKER_DIR_MODE = 0o700
DEFAULT_PORTS = {"http": 80, "https": 443}


def marker_path(home, port, node):
    """Takes the state home, the tabd port and a node id; returns <home>/wake/<port>/<first MARKER_NAME_HEX hex of sha256(node)>."""
    name = hashlib.sha256(node.encode("utf-8", "surrogatepass")).hexdigest()[:MARKER_NAME_HEX]
    return os.path.join(home, MARKER_DIRNAME, str(port), name)


def marker_line(boot, seq, unread, ring):
    """Takes the boot value, sequence number, unopened count and wake line; returns the marker line with its newline."""
    return f"{MARKER_VERSION} {boot} {seq} {unread} {ring}\n"


def _is_number(text):
    return text.isascii() and text.isdigit()


def parse_marker(text):
    """Takes marker file text; returns (boot, seq, unread, ring) or None unless it is exactly one line of the current version."""
    if not isinstance(text, str) or not text.endswith("\n") or "\n" in text[:-1]:
        return None
    parts = text[:-1].split(" ", 4)
    if len(parts) != 5 or parts[0] != MARKER_VERSION:
        return None
    _, boot, seq, unread, ring = parts
    if not boot or not _is_number(seq) or not _is_number(unread) or not ring:
        return None
    return boot, int(seq), int(unread), ring


def lean_fields(answer):
    """Takes a /status answer; returns (boot, seq, unread) from its "lean" field, or None unless boot is non-empty text and seq and unread are non-negative integers."""
    lean = answer.get("lean") if isinstance(answer, dict) else None
    if not isinstance(lean, dict):
        return None
    boot, seq, unread = lean.get("boot"), lean.get("seq"), lean.get("unread")
    if not isinstance(boot, str) or not boot or any(c.isspace() for c in boot):
        return None
    for value in (seq, unread):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
    return boot, seq, unread


def stale_elapsed(wall_delta, checks):
    """Takes the wall-clock seconds and the number of checks since the marker last moved; returns the larger of the wall delta and checks * LEAN_CHECK_SEC."""
    return max(wall_delta, checks * LEAN_CHECK_SEC)


def port_of_url(url):
    """Takes a URL; returns its port (the scheme default when absent), or None when it is not an http(s) URL with a valid port."""
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.port or DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return None


def script_path():
    """Returns the path of the packaged shell wait script."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), SHELL_SCRIPT)


def shell_available():
    """Returns True on a POSIX machine with SHELL_PATH, the packaged script and a Python interpreter path."""
    return os.name == "posix" and os.path.exists(SHELL_PATH) and os.path.isfile(script_path()) and bool(sys.executable)


def _own_real_dir(path):
    """Takes a directory path; creates it (0700) when absent and returns True only when it is a real directory owned by this user."""
    try:
        try:
            os.mkdir(path, MARKER_DIR_MODE)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            return False
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return False
        if info.st_mode & 0o077:
            os.chmod(path, MARKER_DIR_MODE)
    except OSError:
        return False
    return True


def _write_atomic(path, text):
    """Takes the target path and text; writes a new 0600 file beside the target and renames it over the target."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, flags, MARKER_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class LeanMarkers:
    """The tabd side of the lean wait.

    sample(node) -> (unopened count, wake line, status answer) is the same count /status gives.
    One lock covers each count, its file write and the update of the last value.
    Takes the state home, the tabd port, sample, and optionally log(line) and clock() for tests.
    """

    def __init__(self, home, port, sample, log=None, clock=time.monotonic):
        self.home = home
        self.port = port
        self.sample = sample
        self.log = log or (lambda line: print(line, flush=True))
        self.clock = clock
        self.boot = secrets.token_hex(8)
        self._lock = threading.Lock()
        self._registered = {}
        self._seq = {}
        self._last = {}

    def _record(self, node):
        """Counts, then writes the marker file; returns ({"boot", "seq", "unread"} or None, the status answer of that count, the reason the file was not written or None). Holds self._lock."""
        unread, ring, status = self.sample(node)
        seq = self._seq.get(node, 0) + 1
        self._seq[node] = seq
        wake_dir = os.path.join(self.home, MARKER_DIRNAME)
        path = marker_path(self.home, self.port, node)
        if not (_own_real_dir(wake_dir) and _own_real_dir(os.path.dirname(path))):
            return None, status, f"{MARKER_DIRNAME}/{self.port} is not a plain directory of this user"
        try:
            _write_atomic(path, marker_line(self.boot, seq, unread, ring))
        except OSError as e:
            return None, status, f"write failed ({type(e).__name__})"
        self._last[node] = (seq, unread)
        return {"boot": self.boot, "seq": seq, "unread": unread}, status, None

    def answer_status(self, node):
        """Registers the node, counts now and writes the file; returns (the /status "lean" value or None when the file could not be written, the status answer of the same count). A file not written is logged in one line."""
        with self._lock:
            self._registered[node] = self.clock() + LEAN_REGISTRATION_SEC
            lean, status, problem = self._record(node)
        if problem:
            self.log(f"[tabd] wake marker skipped: {problem}")
        return lean, status

    def answer(self, node):
        """Registers the node, counts now, writes the file and returns the /status "lean" value, or None when the file could not be written."""
        return self.answer_status(node)[0]

    def last(self, node):
        """Returns (seq, unread) of the last value written for the node, or None."""
        with self._lock:
            return self._last.get(node)

    def registered(self):
        """Returns the nodes whose registration has not expired."""
        with self._lock:
            return self._live_locked()

    def _live_locked(self):
        now = self.clock()
        for node in [n for n, until in self._registered.items() if until <= now]:
            del self._registered[node]
        return list(self._registered)

    def round(self):
        """One writer round: every live node is counted and written under the lock. Nodes not written are logged together in one line at the end of the round; the rest go on."""
        problems = {}
        for node in self.registered():
            with self._lock:
                if node not in self._registered:
                    continue
                try:
                    problem = self._record(node)[2]
                except Exception as e:
                    problem = f"count failed ({type(e).__name__})"
            if problem:
                problems[problem] = problems.get(problem, 0) + 1
        if problems:
            parts = ", ".join(f"{reason}: {count} node(s)" for reason, count in sorted(problems.items()))
            self.log(f"[tabd] wake marker round skipped {sum(problems.values())} node(s) — {parts}")

    def run(self, stop):
        """Takes a threading.Event; runs a round every LEAN_CHECK_SEC until the event is set."""
        while not stop.is_set():
            self.round()
            stop.wait(LEAN_CHECK_SEC)

    def start(self):
        """Starts the writer as a daemon thread; returns (thread, stop event)."""
        stop = threading.Event()
        thread = threading.Thread(target=self.run, args=(stop,), name="wake-markers", daemon=True)
        thread.start()
        return thread, stop

