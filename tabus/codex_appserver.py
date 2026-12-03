"""JSON-RPC client for the Codex app-server queue API over its local unix websocket.

Standard library only. One connection per round: connect, initialize, call, close.
"""

import base64
import json
import os
import socket
import struct

DEFAULT_SOCKET = os.path.join("~", ".codex", "app-server-control", "app-server-control.sock")
CLIENT_NAME = "tabc-doorbell"
CONNECT_TIMEOUT_S = 5.0
CALL_TIMEOUT_S = 15.0
MAX_FRAME_BYTES = 16 * 1024 * 1024
TURN_PAGE_SIZE = 20

OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class AppServerError(Exception):
    """The server answered a call with a JSON-RPC error; carries code and message."""

    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class AppServerUnavailable(Exception):
    """The connection, handshake or a reply failed; whether a call took effect is unknown."""


def socket_path(environ=None):
    """Takes an environment mapping; returns the app-server socket path (CODEX_APP_SERVER_SOCKET or the default)."""
    env = os.environ if environ is None else environ
    return os.path.expanduser(env.get("CODEX_APP_SERVER_SOCKET") or DEFAULT_SOCKET)


def _read_exact(sock, n):
    """Takes a socket and a byte count; returns exactly that many bytes or raises AppServerUnavailable."""
    out = bytearray()
    while len(out) < n:
        chunk = sock.recv(n - len(out))
        if not chunk:
            raise AppServerUnavailable("connection closed")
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


def _recv_frame(sock):
    """Takes a socket; returns (fin, opcode, payload) of one server frame."""
    b0, b1 = _read_exact(sock, 2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", _read_exact(sock, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", _read_exact(sock, 8))[0]
    if n > MAX_FRAME_BYTES:
        raise AppServerUnavailable("frame too large")
    mask = _read_exact(sock, 4) if b1 & 0x80 else None
    payload = _read_exact(sock, n)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bool(b0 & 0x80), b0 & 0x0F, payload


def queued_item(raw):
    """Takes one raw queued submission; returns {"id", "client_id", "text"} with its text parts joined."""
    parts = raw.get("input") or []
    return {"id": raw.get("id"), "client_id": raw.get("clientUserMessageId") or "",
            "text": "".join(p.get("text") or "" for p in parts if p.get("type") == "text")}


def turn_view(raw):
    """Takes one raw turn; returns {"started_at", "user_messages": [{"client_id", "text"}]}.

    A message's text is None unless its input is exactly one text part.
    """
    messages = []
    for item in raw.get("items") or []:
        if item.get("type") != "userMessage":
            continue
        content = item.get("content") or []
        single = len(content) == 1 and content[0].get("type") == "text"
        messages.append({"client_id": item.get("clientId") or "",
                         "text": (content[0].get("text") or "") if single else None})
    return {"started_at": raw.get("startedAt") or 0, "user_messages": messages}


class AppServerClient:
    """One websocket session with the app-server; call() sends a request and returns its result."""

    def __init__(self, path=None, timeout=CALL_TIMEOUT_S):
        self.path = path or socket_path()
        self.timeout = timeout
        self.sock = None
        self.next_id = 0

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self):
        """Connects, upgrades to websocket and sends initialize with experimentalApi; raises AppServerUnavailable."""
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
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(4096)
                if not chunk:
                    raise AppServerUnavailable("handshake closed")
                head += chunk
                if len(head) > 65536:
                    raise AppServerUnavailable("handshake too long")
            if not head.split(b"\r\n", 1)[0].startswith(b"HTTP/1.1 101"):
                raise AppServerUnavailable("handshake refused")
            sock.settimeout(self.timeout)
            self.sock = sock
        except OSError as e:
            sock.close()
            raise AppServerUnavailable(f"connect failed: {e}") from e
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
            raise AppServerUnavailable(f"send failed: {e}") from e

    def _recv_message(self):
        """Returns the next complete text message as a decoded JSON value; answers pings."""
        parts = []
        while True:
            try:
                fin, op, payload = _recv_frame(self.sock)
            except OSError as e:
                raise AppServerUnavailable(f"receive failed: {e}") from e
            if op == OP_PING:
                try:
                    _send_frame(self.sock, OP_PONG, payload)
                except OSError as e:
                    raise AppServerUnavailable(f"pong failed: {e}") from e
                continue
            if op == OP_PONG:
                continue
            if op == OP_CLOSE:
                raise AppServerUnavailable("server closed")
            if op not in (OP_TEXT, OP_CONT, OP_BINARY):
                raise AppServerUnavailable(f"unknown opcode {op}")
            parts.append(payload)
            if fin:
                try:
                    return json.loads(b"".join(parts))
                except ValueError as e:
                    raise AppServerUnavailable("reply is not JSON") from e

    def call(self, method, params):
        """Takes a method and params; returns the result object, raises AppServerError or AppServerUnavailable."""
        self.next_id += 1
        rid = self.next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._recv_message()
            if not isinstance(msg, dict) or msg.get("id") != rid:
                continue
            if "error" in msg:
                err = msg["error"] if isinstance(msg["error"], dict) else {}
                raise AppServerError(err.get("code"), err.get("message"))
            if "result" not in msg:
                raise AppServerUnavailable("reply without result")
            return msg["result"]

    def queue_list(self, thread_id):
        """Takes a thread id; returns every queued submission (all pages) as queued_item dicts."""
        items, cursor = [], None
        while True:
            params = {"threadId": thread_id}
            if cursor:
                params["cursor"] = cursor
            result = self.call("thread/queue/list", params)
            items += [queued_item(r) for r in result.get("data") or []]
            cursor = result.get("nextCursor")
            if not cursor:
                return items

    def queue_add(self, thread_id, client_msg_id, text):
        """Takes a thread id, a client message id and text; returns the new submission id."""
        result = self.call("thread/queue/add", {
            "threadId": thread_id, "clientUserMessageId": client_msg_id,
            "input": [{"type": "text", "text": text}]})
        return result["queuedSubmission"]["id"]

    def queue_update(self, thread_id, submission_id, text):
        """Takes a thread id, a submission id and text; replaces the queued input."""
        self.call("thread/queue/update", {
            "threadId": thread_id, "queuedSubmissionId": submission_id,
            "input": [{"type": "text", "text": text}]})

    def queue_delete(self, thread_id, submission_id):
        """Takes a thread id and a submission id; returns the server's deleted flag."""
        return bool(self.call("thread/queue/delete", {
            "threadId": thread_id, "queuedSubmissionId": submission_id}).get("deleted"))

    def turns_newest_first(self, thread_id):
        """Takes a thread id; yields turn_view dicts from newest to oldest, one page at a time."""
        cursor = None
        while True:
            params = {"threadId": thread_id, "limit": TURN_PAGE_SIZE, "sortDirection": "desc"}
            if cursor:
                params["cursor"] = cursor
            result = self.call("thread/turns/list", params)
            yield from (turn_view(t) for t in result.get("data") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return
