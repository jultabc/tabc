"""Running one command line with the Python and with the Rust `tabc`, and a server that gives
answers made beforehand and keeps the requests it got.

Both commands run under the clock of this machine.
"""

import dataclasses
import json
import os
import re
import socket
import subprocess
import sys
import threading
from dataclasses import dataclass

import harness
from rust_probe import ROOT, program

# Without the tables of file types of this machine (S3-D7).
PYTHON = (sys.executable, "-c", "import mimetypes, runpy; mimetypes.knownfiles.clear(); runpy.run_module('tabus.cli', run_name='__main__', alter_sys=True)")
RUST = (program("tabc"),)
KEY = bytes(range(32))
ACCEPT_LIMIT_SEC = harness.COMMAND_TIMEOUT_SEC
TRACEBACK = "Traceback (most recent call last):"
USAGE = re.compile(r"\Ausage: tabc")
RELEASE = re.compile(r"\Atabc \(tabus\) \S+")
UNREADABLE = re.compile(r"\A(thread failed: (?:JSON|Unicode)DecodeError: ).*")
NO_ANSWER = re.compile(r'\A(?:status failed: no answer|thread failed: |\{"status": "failed", "reason": "no answer)')
READ_BYTES = 65_536


@dataclass(frozen=True)
class Seen:
    """What one run gave. `request`: (method, target, node, body) as the server got it, or None."""

    code: int
    out: str
    err: str
    request: object = None


def environment(home, url, **more):
    """The environment of a command: no setting of this machine, a state directory and a tabd."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TABC_", "COMPARE_", "PYTHON"))}
    env = {k: v for k, v in env.items() if not k.lower().endswith("_proxy")}
    env.update(TABC_HOME=home, TABC_BUS_URL=url, TZ="UTC", LC_ALL="en_US.UTF-8")
    env.update(PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1", no_proxy="*")
    env.update(more)
    return {k: v for k, v in env.items() if v is not None}


def run(command, args, env, cwd=None):
    """(exit code, stdout, stderr) of one command; Unmeasured when it does not end in time."""
    try:
        done = subprocess.run([*command, *args], env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=harness.COMMAND_TIMEOUT_SEC)
    except subprocess.TimeoutExpired as e:
        raise harness.Unmeasured(f"no end within {harness.COMMAND_TIMEOUT_SEC}s: {args}") from e
    return done.returncode, done.stdout.decode("utf-8"), done.stderr.decode("utf-8")


def answered(status, body, head=""):
    """The bytes of an answer with this JSON, or with these bytes as they are."""
    raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n{head}Content-Length: {len(raw)}\r\n\r\n".encode() + raw


class Fixed:
    """A server that takes one request for each connection, keeps it, gives `raw`, and closes. `raw`
    is the bytes of the answer, or what makes them of (first line, headers, body)."""

    def __init__(self, raw):
        self.raw, self.got = raw, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        # A listener that is only closed leaves the thread in accept on macOS.
        self.listener.settimeout(0.01)
        try:
            socket.create_connection(self.listener.getsockname(), 1).close()
        except OSError:
            pass
        self.thread.join()
        self.listener.close()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(ACCEPT_LIMIT_SEC)
                request = self._read(connection)
                if not request:
                    return
                self.got.append(request)
                connection.sendall(self.raw(*request) if callable(self.raw) else self.raw)

    @staticmethod
    def _read(connection):
        data = b""
        while b"\r\n\r\n" not in data:
            more = connection.recv(READ_BYTES)
            if not more:
                return None
            data += more
        head, body = data.split(b"\r\n\r\n", 1)
        first, *lines = head.decode("latin-1").split("\r\n")
        headers = {name.lower(): value.strip() for name, value in (line.split(":", 1) for line in lines)}
        while len(body) < int(headers.get("content-length", 0)):
            body += connection.recv(READ_BYTES)
        return first, headers, body


def signature_is_good(home, first, headers, body):
    """Whether the request carries the signature its key gives for just this request and time."""
    method, target, _ = first.split(" ")
    want = harness.sign(home, headers["x-node"], method, target, body.decode("utf-8"), headers["x-node-ts"])
    return headers.get("x-node-sig") == want


def with_fixed_answer(command, args, home, raw, **more):
    """One run against a server that gives `raw`."""
    with Fixed(raw) as server:
        code, out, err = run(command, args, environment(home, server.url, **more))
    if len(server.got) > 1:
        raise harness.Unmeasured(f"{len(server.got)} requests for {args}")
    request = None
    if server.got:
        first, headers, body = server.got[0]
        if not signature_is_good(home, first, headers, body):
            raise harness.Unmeasured(f"a signature that is not the one of the request: {args}")
        method, target, _ = first.split(" ")
        request = (method, target, headers["x-node"], json.loads(body) if body else None)
    port = server.url.rsplit(":", 1)[1]
    return Seen(code, out.replace(port, "<port>"), err.replace(port, "<port>"), request)


def plain(seen):
    """The run without the release number and without the text of a reader of JSON."""
    out = RELEASE.sub("tabc (tabus) <release>", seen.out)
    return dataclasses.replace(seen, out=UNREADABLE.sub(r"\1<why>", out))


def problem_of(python, rust):
    """Why the Rust run is not what the contract allows beside the Python one, or "".

    Allowed: another text of a usage error and of help (S3-D2); one line where Python shows where
    it failed, and then nothing of what Python had printed before (S3-D3); another reason why an
    answer cannot be read, behind the same words (S3-D3)."""
    python, rust = plain(python), plain(rust)
    if (python.code, python.request) != (rust.code, rust.request):
        return f"python {python}\n      rust   {rust}"
    if TRACEBACK in python.err:
        one_line = (rust.err + rust.out).count("\n") == 1 and (rust.err.startswith("tabc ") or NO_ANSWER.match(rust.out))
        return "" if one_line else f"python failed; rust {rust}"
    if python.code == 0 and USAGE.match(python.out):
        return "" if USAGE.match(rust.out) and python.err == rust.err == "" else f"help; rust {rust}"
    if python.code == 2 and USAGE.match(python.err):
        return "" if USAGE.match(rust.err) and python.out == rust.out == "" else f"a usage error; rust {rust}"
    return "" if (python.out, python.err) == (rust.out, rust.err) else f"python {python}\n      rust   {rust}"
