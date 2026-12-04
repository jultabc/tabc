"""JSON-RPC client for the Codex app-server queue API over its local unix websocket.

Standard library only. One connection per round: connect, initialize, call, close.
"""

import base64
import json
import os
import socket
import struct
import time

DEFAULT_SOCKET = os.path.join("~", ".codex", "app-server-control", "app-server-control.sock")
CLIENT_NAME = "tabc-doorbell"
CONNECT_TIMEOUT_S = 5.0
CALL_TIMEOUT_S = 15.0
SESSION_TIMEOUT_S = 30.0
MAX_FRAME_BYTES = 16 * 1024 * 1024
TURN_PAGE_SIZE = 20
MAX_PAGES = 50

OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class AppServerError(Exception):
    """The server answered a call with a JSON-RPC error; carries code and message."""

    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class AppServerUnavailable(Exception):
    """The connection, handshake or a reply failed; whether a call took effect is unknown. reason = fixed class."""

    reason = "unknown"


class AppServerTimeout(AppServerUnavailable):
    """A reply or the handshake did not arrive before its deadline."""

    reason = "timeout"


class AppServerConnectFailed(AppServerUnavailable):
    """The socket could not be opened, kept or used, or the handshake was refused."""

    reason = "connect_failed"


class AppServerBadShape(AppServerUnavailable):
    """A reply or frame did not have the expected shape."""

    reason = "bad_shape"


class AppServerPageLimit(AppServerUnavailable):
    """A paged list repeated a cursor or ran past MAX_PAGES."""

    reason = "page_limit"


def socket_path(environ=None):
    """Takes an environment mapping; returns the app-server socket path (CODEX_APP_SERVER_SOCKET or the default)."""
    env = os.environ if environ is None else environ
    return os.path.expanduser(env.get("CODEX_APP_SERVER_SOCKET") or DEFAULT_SOCKET)


def _read_exact(sock, n, deadline=None):
    """Takes a socket, a byte count and an optional monotonic deadline; returns exactly that many bytes.

    Raises AppServerUnavailable when the connection closes or the deadline passes.
    """
    out = bytearray()
    while len(out) < n:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AppServerTimeout("reply deadline passed")
            sock.settimeout(left)
        try:
            chunk = sock.recv(n - len(out))
        except socket.timeout as e:
            raise AppServerTimeout("reply deadline passed") from e
        if not chunk:
            raise AppServerConnectFailed("connection closed")
        out += chunk
    return bytes(out)


def _send_frame(sock, opcode, payload):
    """Takes a socket, an opcode and payload bytes; sends one masked final frame."""
    head = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head.append(0x80 | n)
    elif n < 1 << 16:
        head.append(0x80 | 126)
        head += struct.pack("!H", n)
    else:
        head.append(0x80 | 127)
        head += struct.pack("!Q", n)
    mask = os.urandom(4)
    head += mask
    sock.sendall(bytes(head) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def _recv_frame(sock, deadline=None):
    """Takes a socket and an optional monotonic deadline; returns (fin, opcode, payload) of one server frame."""
    b0, b1 = _read_exact(sock, 2, deadline)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", _read_exact(sock, 2, deadline))[0]
    elif n == 127:
        n = struct.unpack("!Q", _read_exact(sock, 8, deadline))[0]
    if n > MAX_FRAME_BYTES:
        raise AppServerBadShape("frame too large")
    mask = _read_exact(sock, 4, deadline) if b1 & 0x80 else None
    payload = _read_exact(sock, n, deadline)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bool(b0 & 0x80), b0 & 0x0F, payload


def _obj(value, what):
    """Takes a reply value and its name; returns it when it is a JSON object, else raises AppServerUnavailable."""
    if not isinstance(value, dict):
        raise AppServerBadShape(f"{what} is not an object")
    return value


def _objs(value, what):
    """Takes a reply value and its name; returns a list of objects (None is empty), else raises AppServerUnavailable."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise AppServerBadShape(f"{what} is not a list")
    return [_obj(v, what) for v in value]


def _str(value, what, empty=""):
    """Takes a reply value and its name; returns it when it is a string (None becomes empty), else raises."""
    if value is None:
        return empty
    if not isinstance(value, str):
        raise AppServerBadShape(f"{what} is not a string")
    return value


def queued_item(raw):
    """Takes one raw queued submission; returns {"id", "client_id", "text"} with its text parts joined.

    Raises AppServerUnavailable when the submission does not have the expected shape.
    """
    raw = _obj(raw, "queued submission")
    sid = _str(raw.get("id"), "queued submission id")
    if not sid:
        raise AppServerBadShape("queued submission without id")
    parts = _objs(raw.get("input"), "queued input")
    return {"id": sid, "client_id": _str(raw.get("clientUserMessageId"), "client message id"),
            "text": "".join(_str(p.get("text"), "input text") for p in parts if p.get("type") == "text")}


def turn_view(raw):
    """Takes one raw turn; returns {"started_at", "user_messages": [{"client_id", "text"}]}.

    A message's text is None unless its input is exactly one text part.
    Raises AppServerUnavailable when the turn does not have the expected shape.
    """
    raw = _obj(raw, "turn")
    messages = []
    for item in _objs(raw.get("items"), "turn items"):
        if item.get("type") != "userMessage":
            continue
        content = _objs(item.get("content"), "message content")
        single = len(content) == 1 and content[0].get("type") == "text"
        messages.append({"client_id": _str(item.get("clientId"), "message client id"),
                         "text": _str(content[0].get("text"), "message text") if single else None})
    started = raw.get("startedAt") or 0
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        raise AppServerBadShape("turn startedAt is not a number")
    return {"started_at": started, "user_messages": messages}


class AppServerClient:
    """One websocket session with the app-server, limited to session_timeout seconds from open().

    call() sends a request and returns its result.
    """

    def __init__(self, path=None, timeout=CALL_TIMEOUT_S, session_timeout=SESSION_TIMEOUT_S):
        self.path = path or socket_path()
        self.timeout = timeout
        self.session_timeout = session_timeout
        self.session_deadline = None
        self.sock = None
        self.next_id = 0

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self):
        """Connects, upgrades to websocket and sends initialize with experimentalApi; raises AppServerUnavailable."""
        self.session_deadline = time.monotonic() + self.session_timeout
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(CONNECT_TIMEOUT_S)
            sock.connect(self.path)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            head = b""
            deadline = time.monotonic() + CONNECT_TIMEOUT_S
            while b"\r\n\r\n" not in head:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AppServerTimeout("handshake deadline passed")
                sock.settimeout(left)
                chunk = sock.recv(4096)
                if not chunk:
                    raise AppServerConnectFailed("handshake closed")
                head += chunk
                if len(head) > 65536:
                    raise AppServerBadShape("handshake too long")
            if not head.split(b"\r\n", 1)[0].startswith(b"HTTP/1.1 101"):
                raise AppServerConnectFailed("handshake refused")
            sock.settimeout(self.timeout)
            self.sock = sock
        except OSError as e:
            sock.close()
            raise AppServerConnectFailed(f"connect failed: {e}") from e
        except AppServerUnavailable:
            sock.close()
            raise
        try:
            self.call("initialize", {"clientInfo": {"name": CLIENT_NAME, "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
            self._send({"jsonrpc": "2.0", "method": "initialized"})
        except BaseException:
            self.close()
            raise

    def close(self):
        """Closes the socket; never raises."""
        if self.sock is not None:
            try:
                _send_frame(self.sock, OP_CLOSE, b"")
            except OSError:
                pass
            self.sock.close()
            self.sock = None

    def _send(self, obj):
        try:
            _send_frame(self.sock, OP_TEXT, json.dumps(obj).encode())
        except OSError as e:
            raise AppServerConnectFailed(f"send failed: {e}") from e

    def _recv_message(self, deadline):
        """Takes a monotonic deadline; returns the next complete text message as a decoded JSON value; answers pings."""
        parts = []
        while True:
            try:
                fin, op, payload = _recv_frame(self.sock, deadline)
            except OSError as e:
                raise AppServerConnectFailed(f"receive failed: {e}") from e
            if op == OP_PING:
                try:
                    _send_frame(self.sock, OP_PONG, payload)
                except OSError as e:
                    raise AppServerConnectFailed(f"pong failed: {e}") from e
                continue
            if op == OP_PONG:
                continue
            if op == OP_CLOSE:
                raise AppServerConnectFailed("server closed")
            if op not in (OP_TEXT, OP_CONT, OP_BINARY):
                raise AppServerBadShape(f"unknown opcode {op}")
            parts.append(payload)
            if fin:
                try:
                    return json.loads(b"".join(parts))
                except ValueError as e:
                    raise AppServerBadShape("reply is not JSON") from e

    def call(self, method, params):
        """Takes a method and params; returns the result object within self.timeout seconds and the session limit.

        Raises AppServerError for a JSON-RPC error and AppServerUnavailable for no reply in time or a malformed one.
        """
        self.next_id += 1
        rid = self.next_id
        deadline = min(time.monotonic() + self.timeout, self.session_deadline)
        try:
            self.sock.settimeout(self.timeout)
        except OSError as e:
            raise AppServerConnectFailed(f"socket unusable: {e}") from e
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._recv_message(deadline)
            if not isinstance(msg, dict) or msg.get("id") != rid:
                continue
            if "error" in msg:
                err = msg["error"] if isinstance(msg["error"], dict) else {}
                raise AppServerError(err.get("code"), err.get("message"))
            if "result" not in msg:
                raise AppServerBadShape("reply without result")
            return msg["result"]

    def _pages(self, method, params):
        """Takes a paged list method and its params; yields each page's data objects in order.

        Raises AppServerUnavailable when a cursor repeats or the pages exceed MAX_PAGES.
        """
        seen, cursor = set(), None
        for _ in range(MAX_PAGES):
            page = dict(params, cursor=cursor) if cursor else params
            result = _obj(self.call(method, page), f"{method} result")
            yield from _objs(result.get("data"), f"{method} data")
            cursor = _str(result.get("nextCursor"), f"{method} cursor", empty=None)
            if not cursor:
                return
            if cursor in seen:
                raise AppServerPageLimit(f"{method} repeated a cursor")
            seen.add(cursor)
        raise AppServerPageLimit(f"{method} exceeded {MAX_PAGES} pages")

    def queue_list(self, thread_id):
        """Takes a thread id; returns every queued submission (all pages) as queued_item dicts."""
        return [queued_item(r) for r in self._pages("thread/queue/list", {"threadId": thread_id})]

    def queue_add(self, thread_id, client_msg_id, text):
        """Takes a thread id, a client message id and text; returns the new submission id."""
        result = _obj(self.call("thread/queue/add", {
            "threadId": thread_id, "clientUserMessageId": client_msg_id,
            "input": [{"type": "text", "text": text}]}), "queue add result")
        return queued_item(result.get("queuedSubmission"))["id"]

    def queue_update(self, thread_id, submission_id, text):
        """Takes a thread id, a submission id and text; replaces the queued input."""
        self.call("thread/queue/update", {
            "threadId": thread_id, "queuedSubmissionId": submission_id,
            "input": [{"type": "text", "text": text}]})

    def thread_resume(self, thread_id):
        """Takes a thread id; asks the server to load that thread without its past turns (excludeTurns)."""
        _obj(self.call("thread/resume", {"threadId": thread_id, "excludeTurns": True}), "thread resume result")

    def queue_delete(self, thread_id, submission_id):
        """Takes a thread id and a submission id; returns the server's deleted flag."""
        result = _obj(self.call("thread/queue/delete", {
            "threadId": thread_id, "queuedSubmissionId": submission_id}), "queue delete result")
        deleted = result.get("deleted")
        if not isinstance(deleted, bool):
            raise AppServerBadShape("queue delete result without deleted flag")
        return deleted

    def turns_newest_first(self, thread_id):
        """Takes a thread id; yields turn_view dicts from newest to oldest, one page at a time."""
        params = {"threadId": thread_id, "limit": TURN_PAGE_SIZE, "sortDirection": "desc"}
        yield from (turn_view(t) for t in self._pages("thread/turns/list", params))
