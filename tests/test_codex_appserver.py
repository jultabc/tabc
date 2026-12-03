#!/usr/bin/env python3
"""Verify the app-server client: handshake, paging, errors, pings and closed connections, against a local fake."""

import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tabus import codex_appserver as ca  # noqa: E402

fails = []


def check(name, condition):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}")
    if not condition:
        fails.append(name)


def server_frame(payload, opcode=ca.OP_TEXT, fin=True):
    head = bytearray([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        head.append(n)
    elif n < 1 << 16:
        head.append(126)
        head += struct.pack("!H", n)
    else:
        head.append(127)
        head += struct.pack("!Q", n)
    return bytes(head) + payload


class Fake:
    """One-connection fake app-server; handler(method, params) returns a reply dict or a list of raw frames."""

    def __init__(self, handler, refuse=False):
        self.dir = tempfile.mkdtemp(prefix="cas-")
        self.path = os.path.join(self.dir, "s.sock")
        self.handler = handler
        self.refuse = refuse
        self.seen = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(1)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        conn, _ = self.sock.accept()
        with conn:
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(4096)
            if self.refuse:
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
            while True:
                try:
                    _fin, op, payload = ca._recv_frame(conn)
                except ca.AppServerUnavailable:
                    return
                if op == ca.OP_CLOSE:
                    return
                if op != ca.OP_TEXT:
                    continue
                msg = json.loads(payload)
                self.seen.append(msg)
                if "id" not in msg:
                    continue
                reply = self.handler(msg["method"], msg.get("params"))
                if reply is None:
                    return
                frames = reply if isinstance(reply, list) else [
                    server_frame(json.dumps(dict(reply, id=msg["id"])).encode())]
                try:
                    for f in frames:
                        conn.sendall(f(msg["id"]) if callable(f) else f)
                except OSError:
                    return

    def client(self, timeout=5, session_timeout=30):
        return ca.AppServerClient(self.path, timeout=timeout, session_timeout=session_timeout)

    def close(self):
        self.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def basic(method, params):
    if method == "initialize":
        return {"result": {}}
    if method == "thread/queue/list":
        if params.get("cursor") == "p2":
            return {"result": {"data": [{"id": "b"}], "nextCursor": None}}
        return {"result": {"data": [{"id": "a"}], "nextCursor": "p2"}}
    if method == "thread/queue/add":
        return {"result": {"queuedSubmission": {"id": "new-1"}}}
    if method == "thread/queue/update":
        return {"error": {"code": -32600, "message": "queued submission not found"}}
    if method == "thread/queue/delete":
        return {"result": {"deleted": False}}
    if method == "thread/turns/list":
        if params.get("cursor"):
            return {"result": {"data": [{"startedAt": 1}], "nextCursor": None}}
        return {"result": {"data": [{"startedAt": 3}, {"startedAt": 2}], "nextCursor": "t2"}}
    return {"error": {"code": -32601, "message": "unknown"}}


def test_calls():
    print("\nhandshake, paging and replies")
    fake = Fake(basic)
    try:
        with fake.client() as c:
            check("list follows every page", [i["id"] for i in c.queue_list("T")] == ["a", "b"])
            check("add returns the submission id", c.queue_add("T", "tabc-1", "hi") == "new-1")
            try:
                c.queue_update("T", "gone", "x")
                code = None
            except ca.AppServerError as e:
                code = e.code
            check("server error raises AppServerError with its code", code == -32600)
            check("delete returns the deleted flag", c.queue_delete("T", "x") is False)
            check("turns page newest first", [t["started_at"] for t in c.turns_newest_first("T")] == [3, 2, 1])
        init = fake.seen[0]
        check("initialize asks for the experimental API",
              init["method"] == "initialize" and init["params"]["capabilities"]["experimentalApi"] is True)
        check("initialized notification follows", fake.seen[1].get("method") == "initialized")
    finally:
        fake.close()


def test_ping_and_fragments():
    print("\nping is answered; a fragmented reply is joined; other ids are skipped")

    def handler(method, params):
        if method == "initialize":
            return {"result": {}}
        body = json.dumps({"result": {"data": [{"id": "z"}], "nextCursor": None}})
        return [server_frame(b"p", ca.OP_PING),
                server_frame(json.dumps({"id": 999, "result": {}}).encode()),
                lambda rid: server_frame(json.dumps({"id": rid, **json.loads(body)}).encode()[:10], fin=False),
                lambda rid: server_frame(json.dumps({"id": rid, **json.loads(body)}).encode()[10:], ca.OP_CONT)]
    fake = Fake(handler)
    try:
        with fake.client() as c:
            check("list reply read across frames", [i["id"] for i in c.queue_list("T")] == ["z"])
    finally:
        fake.close()


def test_failures():
    print("\nrefused handshake, closed connection and missing socket raise AppServerUnavailable")
    fake = Fake(basic, refuse=True)
    try:
        client = fake.client()
        try:
            client.open()
            ok = False
        except ca.AppServerUnavailable:
            ok = True
        check("refused upgrade", ok and client.sock is None)
    finally:
        fake.close()

    fake = Fake(lambda m, p: None)
    try:
        client = fake.client()
        try:
            client.open()
            ok = False
        except ca.AppServerUnavailable:
            ok = True
        check("closed during initialize: socket released", ok and client.sock is None)
    finally:
        fake.close()

    fake = Fake(lambda m, p: {"result": {}} if m == "initialize" else None)
    try:
        with fake.client() as c:
            try:
                c.queue_list("T")
                ok = False
            except ca.AppServerUnavailable:
                ok = True
        check("connection closed before the reply", ok)
    finally:
        fake.close()

    try:
        ca.AppServerClient(os.path.join(tempfile.gettempdir(), "no-such-codex.sock")).open()
        ok = False
    except ca.AppServerUnavailable:
        ok = True
    check("missing socket", ok)
    check("socket override from the environment",
          ca.socket_path({"CODEX_APP_SERVER_SOCKET": "/x/y.sock"}) == "/x/y.sock")


def test_mapping():
    print("\nraw replies are mapped at the client boundary")
    item = ca.queued_item({"id": "q", "clientUserMessageId": "tabc-1",
                           "input": [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]})
    check("queued item keeps id, client id and joined text", item == {"id": "q", "client_id": "tabc-1", "text": "ab"})
    turn = ca.turn_view({"startedAt": 5, "items": [
        {"type": "agentMessage", "clientId": "x"},
        {"type": "userMessage", "clientId": "tabc-1", "content": [{"type": "text", "text": "hi"}]},
        {"type": "userMessage", "clientId": "tabc-2", "content": [{"type": "text", "text": "a"}, {"type": "image"}]}]})
    check("turn keeps user messages only", [m["client_id"] for m in turn["user_messages"]] == ["tabc-1", "tabc-2"])
    check("single text part is kept", turn["user_messages"][0]["text"] == "hi" and turn["started_at"] == 5)
    check("mixed input has no text", turn["user_messages"][1]["text"] is None)


def raises_unavailable(fn, text=""):
    try:
        fn()
    except ca.AppServerUnavailable as e:
        return text in str(e)
    return False


def test_deadline():
    print("\nnotifications without a reply: the call ends at its deadline")

    def notify(_rid):
        time.sleep(0.2)
        return server_frame(json.dumps({"method": "thread/status", "params": {}}).encode())

    def handler(method, params):
        if method == "initialize":
            return {"result": {}}
        return [notify] * 40

    fake = Fake(handler)
    try:
        with fake.client(timeout=1) as c:
            start = time.monotonic()
            ok = raises_unavailable(lambda: c.queue_list("T"))
            took = time.monotonic() - start
        check("call raises AppServerUnavailable", ok)
        check("call ends near its deadline", took < 2.5)
    finally:
        fake.close()

    fake = Fake(lambda m, p: {"result": {}} if m == "initialize" else {"result": {"data": [], "nextCursor": None}})
    try:
        with fake.client(timeout=5, session_timeout=0.5) as c:
            time.sleep(0.6)
            ok = raises_unavailable(lambda: c.queue_list("T"))
        check("session limit ends later calls", ok)
    finally:
        fake.close()

    def slow(_rid):
        time.sleep(2)
        return server_frame(json.dumps({"id": _rid, "result": {"data": [], "nextCursor": None}}).encode())

    fake = Fake(lambda m, p: {"result": {}} if m == "initialize" else [slow])
    try:
        with fake.client(timeout=5, session_timeout=1) as c:
            start = time.monotonic()
            ok = raises_unavailable(lambda: c.queue_list("T"), "deadline")
            took = time.monotonic() - start
        check("one receive stops at the session limit, not the call limit", ok and took < 1.5)
    finally:
        fake.close()


def test_paging_limits():
    print("\nrepeated cursor and too many pages raise AppServerUnavailable")
    calls = []

    def same(method, params):
        if method == "initialize":
            return {"result": {}}
        calls.append(method)
        return {"result": {"data": [{"id": "a"}], "nextCursor": "c1"}}

    fake = Fake(same)
    try:
        with fake.client() as c:
            check("queue list with a repeated cursor", raises_unavailable(lambda: c.queue_list("T")))
            check("turns with a repeated cursor", raises_unavailable(lambda: list(c.turns_newest_first("T"))))
        check("each list stops at the second page", len(calls) == 4)
    finally:
        fake.close()

    def endless(method, params):
        if method == "initialize":
            return {"result": {}}
        n = int((params.get("cursor") or "c0")[1:]) + 1
        return {"result": {"data": [], "nextCursor": f"c{n}"}}

    fake = Fake(endless)
    old = ca.MAX_PAGES
    ca.MAX_PAGES = 3
    try:
        with fake.client() as c:
            start = time.monotonic()
            ok = raises_unavailable(lambda: c.queue_list("T"), "exceeded")
            check("pages beyond MAX_PAGES", ok and time.monotonic() - start < 2)
    finally:
        ca.MAX_PAGES = old
        fake.close()


def test_reply_shapes():
    print("\nreplies of the wrong shape raise AppServerUnavailable")
    replies = {
        "thread/queue/add": {"result": {"queuedSubmission": None}},
        "thread/queue/delete": {"result": {}},
        "thread/queue/list": {"result": {"data": [["not", "an", "object"]], "nextCursor": None}},
        "thread/turns/list": {"result": {"data": "x", "nextCursor": None}},
    }
    fake = Fake(lambda m, p: {"result": {}} if m == "initialize" else replies[m])
    try:
        with fake.client() as c:
            check("add without a submission", raises_unavailable(lambda: c.queue_add("T", "tabc-1", "x")))
            check("delete without a deleted flag", raises_unavailable(lambda: c.queue_delete("T", "s")))
            check("list item that is not an object", raises_unavailable(lambda: c.queue_list("T")))
            check("turn data that is not a list", raises_unavailable(lambda: list(c.turns_newest_first("T"))))
    finally:
        fake.close()
    check("submission id that is not a string", raises_unavailable(lambda: ca.queued_item({"id": 5})))
    check("turn start that is not a number", raises_unavailable(lambda: ca.turn_view({"startedAt": "x"})))


def main():
    test_mapping()
    test_calls()
    test_ping_and_fragments()
    test_failures()
    test_deadline()
    test_paging_limits()
    test_reply_shapes()
    print(f"\n{'FAIL ' + str(len(fails)) if fails else 'PASS'} codex app-server client")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
