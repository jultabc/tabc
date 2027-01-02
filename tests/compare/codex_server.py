"""A made-up app-server of Codex on a local socket: threads with a queue and turns, and faults.

A fault is told for the next call of a method: `refuse` answers with an error, `close` ends the
connection before it is done, `done` after it is done, `shape` answers with something else and
`writer` that another program writes to the thread. An answer in place of a word is given after
the call is done.
"""

import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import time

TEXT, CLOSE = 1, 8
PAGE = 2  # so that lists come in several pages
REFUSED = {
    "refuse": {"code": -32600, "message": "refused in words that belong in no record"},
    "writer": {"code": -32600, "message": "it has an active writer, in words that belong in no record"},
}


def _exactly(conn, n):
    data = b""
    while len(data) < n:
        more = conn.recv(n - len(data))
        if not more:
            raise ConnectionError
        data += more
    return data


def _message(conn):
    """The text of the next frame, or None when the client closes."""
    first, second = _exactly(conn, 2)
    size = second & 0x7F
    if size >= 126:
        size = int.from_bytes(_exactly(conn, 2 if size == 126 else 8), "big")
    mask = _exactly(conn, 4)
    data = bytes(b ^ mask[n % 4] for n, b in enumerate(_exactly(conn, size)))
    return None if first & 0x0F == CLOSE else data


def _frame(data):
    size = len(data)
    head = bytes([size]) if size < 126 else b"\x7e" + struct.pack("!H", size) if size < 1 << 16 else b"\x7f" + struct.pack("!Q", size)
    return bytes([0x80 | TEXT]) + head + data


class Codex:
    def __init__(self):
        # The path of a local socket has about 100 bytes at most.
        self.dir = tempfile.mkdtemp(prefix="cx", dir="/tmp")
        self.path = os.path.join(self.dir, "s")
        self.lock = threading.RLock()
        self.queues, self.turns = {}, {}
        self.faults, self.asked, self.items = {}, [], 0
        self.wait = {}
        # The threads that another program writes to, until it lets them go.
        self.written_elsewhere = set()
        # What happens when a call of a method comes, before it is answered.
        self.meanwhile = {}
        self.is_closed = False
        self.up()

    def up(self):
        self.listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listening.bind(self.path)
        self.listening.listen(8)
        threading.Thread(target=self._accept, args=(self.listening,), daemon=True).start()

    def down(self):
        self.listening.close()
        os.unlink(self.path)

    def close(self):
        self.listening.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _accept(self, listening):
        while True:
            try:
                conn, _ = listening.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            with conn:
                head = b""
                while b"\r\n\r\n" not in head:
                    head += _exactly(conn, 1)
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
                while (data := _message(conn)) is not None:
                    asked = json.loads(data)
                    if "id" not in asked:
                        continue
                    answer = self._answer(asked["method"], asked["params"])
                    if answer is None:
                        return
                    conn.sendall(_frame(json.dumps({"id": asked["id"], **answer}).encode()))
        except OSError:
            pass

    def _answer(self, method, params):
        if method == "initialize":
            return {"result": {}}
        name = method.removeprefix("thread/")
        with self.lock:
            text = params["input"][0]["text"] if "input" in params else None
            self.asked.append((name, params["threadId"], params.get("queuedSubmissionId"), params.get("clientUserMessageId"), text))
            self.meanwhile.pop(name, lambda: None)()
            fault = self.faults.pop(name, None)
            is_answer = isinstance(fault, dict)
            if not is_answer and fault in REFUSED:
                return {"error": REFUSED[fault]}
            if name == "resume" and params["threadId"] in self.written_elsewhere:
                return {"error": REFUSED["writer"]}
            if fault == "close":
                return None
            result = self._do(name, params, text)
            if result is None:
                return {"error": {"code": -32600, "message": "not found"}}
        time.sleep(self.wait.get(name, 0))
        if is_answer:
            return fault
        if fault == "done":
            return None
        return {"result": "not what was asked for" if fault == "shape" else result}

    def _do(self, name, params, text):
        thread, item = params["threadId"], params.get("queuedSubmissionId")
        queue = self.queues.setdefault(thread, [])
        turns = self.turns.setdefault(thread, [])
        if name == "queue/list":
            return self._page(queue, params)
        if name == "turns/list":
            return self._page(turns[::-1], params)
        if name == "queue/add":
            return {"queuedSubmission": self.put(thread, params["clientUserMessageId"], text)}
        found = [one for one in queue if one["id"] == item]
        if name == "queue/update":
            for one in found:
                one["before"] = one["input"]
                one["input"] = [{"type": "text", "text": text}]
            return {"queuedSubmission": found[0]} if found else None
        if name == "queue/delete":
            self.queues[thread] = [one for one in queue if one["id"] != item]
            return {"deleted": bool(found)}
        return {}

    @staticmethod
    def _page(entries, params):
        start = int(params.get("cursor") or 0)
        more = str(start + PAGE) if start + PAGE < len(entries) else None
        return {"data": entries[start:start + PAGE], "nextCursor": more}

    def put(self, thread, client_id, text):
        with self.lock:
            self.items += 1
            item = {"id": f"item{self.items}", "clientUserMessageId": client_id, "input": [{"type": "text", "text": text}]}
            self.queues.setdefault(thread, []).append(item)
            return item

    def take(self, thread, is_text=True, is_before=False):
        """Codex takes what waits first into a turn, as it is or as it was before the last update."""
        with self.lock:
            queue = self.queues.get(thread) or []
            if not queue:
                return
            item = queue.pop(0)
            content = item.get("before", item["input"]) if is_before else item["input"]
            content = content if is_text else [{"type": "image"}]
            items = [{"type": "agentMessage"}, {"type": "userMessage", "clientId": item["clientUserMessageId"], "content": content}]
            self.turns.setdefault(thread, []).append({"startedAt": time.time(), "items": items})

    def turn(self, thread):
        """A turn of something else."""
        with self.lock:
            self.turns.setdefault(thread, []).append({"startedAt": time.time(), "items": [{"type": "userMessage", "clientId": None, "content": [{"type": "text", "text": "hello"}]}]})

    def lose(self, thread):
        """What waits is gone, without a turn."""
        with self.lock:
            self.queues[thread] = []

    def edit(self, thread, text):
        with self.lock:
            for one in self.queues.get(thread) or []:
                one["input"] = [{"type": "text", "text": text}]
