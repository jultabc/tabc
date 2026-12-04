"""Keep at most one tabc notification per Codex thread in its pending input queue.

Each doorbell round computes, per thread, the wanted text from current unread state
and reconciles the one queued item tabc owns: add, update, delete, or nothing.
Every server call is preceded by a committed intent so a restart can recover it.
"""

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import ExitStack

from .codex_appserver import AppServerError, AppServerUnavailable
from .codex_diag import REASON_DELETED_FALSE, NullDiag, error_fields, error_summary
from .codex_queue import thread_id as canonical_thread

OWNER_DIR = os.path.join("~", ".local", "state", "tabc", "codex-thread-owners")
TAG_PREFIX = "[tabc "
CLIENT_ID_PREFIX = "tabc-"
REFUSAL_RETRY_S = 600
RESUME_HELD_S = 180
RESUME_SWITCH = "TABC_CODEX_RESUME"
RESUME_SWITCH_OFF = "0"
RESUME_TRY, RESUME_OK, RESUME_REFUSED, RESUME_ERROR = "RESUME_TRY", "RESUME_OK", "RESUME_REFUSED", "RESUME_ERROR"
ACTIVE_WRITER_CODE = -32600
ACTIVE_WRITER_TEXT = "active writer"
DELETE_REFUSAL_KEY = "delete"

NEW, IDLE, ADD_INTENT, HELD = "NEW", "IDLE", "ADD_INTENT", "HELD"
UPDATE_INTENT, DELETE_INTENT, GONE = "UPDATE_INTENT", "DELETE_INTENT", "GONE"
LEGACY, UNKNOWN = "LEGACY", "UNKNOWN"
INTENT_PHASES = (ADD_INTENT, UPDATE_INTENT, DELETE_INTENT)
FENCE_PHASES = (IDLE, HELD, GONE)

OUT_QUEUED, OUT_UPDATED, OUT_DELETED, OUT_UNKNOWN = "QUEUED", "UPDATED", "DELETED", "UNKNOWN"
NOTIFIED_OUTCOMES = (OUT_QUEUED, OUT_UPDATED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS codex_threads (
    thread_id TEXT PRIMARY KEY,
    phase TEXT NOT NULL,
    next_item_seq INTEGER NOT NULL DEFAULT 1,
    held_item_seq INTEGER,
    held_client_msg_id TEXT,
    held_added_at REAL,
    submission_id TEXT,
    body_hash TEXT,
    intent_item_seq INTEGER,
    intent_version INTEGER,
    intent_client_msg_id TEXT,
    intent_added_at REAL,
    intent_reason TEXT,
    server TEXT,
    noted TEXT,
    refused_hash TEXT,
    refused_at REAL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS codex_thread_nodes (
    thread_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0,
    prev_notified INTEGER NOT NULL DEFAULT 0,
    in_item INTEGER NOT NULL DEFAULT 0,
    eligible INTEGER NOT NULL DEFAULT 0,
    fence_item_seq INTEGER,
    fence_version INTEGER,
    gone_floor INTEGER,
    PRIMARY KEY (thread_id, node_id)
);
CREATE TABLE IF NOT EXISTS codex_item_versions (
    thread_id TEXT NOT NULL,
    item_seq INTEGER NOT NULL,
    version INTEGER NOT NULL,
    client_msg_id TEXT NOT NULL,
    submission_id TEXT,
    text TEXT NOT NULL,
    highs TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('intent','confirmed')),
    created_at REAL NOT NULL,
    PRIMARY KEY (thread_id, item_seq, version)
);
CREATE TABLE IF NOT EXISTS codex_thread_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT,
    at REAL NOT NULL
);
"""


def connect(receipt_db):
    """Takes the receipt database path; returns a connection with the coalesce tables created."""
    db = sqlite3.connect(receipt_db, timeout=5, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def body_hash(body):
    """Takes a notification body; returns its sha256 hex digest."""
    return hashlib.sha256(body.encode()).hexdigest()


def tag_line(item_seq, version):
    """Takes an item number and a version; returns the version tag line placed last in the text."""
    return f"{TAG_PREFIX}{item_seq}.{version}]"


def full_text(body, item_seq, version):
    """Takes a body, an item number and a version; returns the text queued for that version."""
    return f"{body}\n{tag_line(item_seq, version)}"


def parse_tag(text):
    """Takes queued or consumed text; returns (item_seq, version) from its last line, or None."""
    last = text.rsplit("\n", 1)[-1]
    if not (last.startswith(TAG_PREFIX) and last.endswith("]")):
        return None
    seq, dot, ver = last[len(TAG_PREFIX):-1].partition(".")
    if not (dot and seq.isdigit() and ver.isdigit()):
        return None
    return int(seq), int(ver)


# ---------------------------------------------------------------- owner records


def owner_dir(environ=None):
    """Takes an environment mapping; returns the per-user directory of thread owner records."""
    env = os.environ if environ is None else environ
    return os.path.expanduser(env.get("TABC_CODEX_OWNER_DIR") or OWNER_DIR)


def owner_path(thread, directory):
    """Takes a thread id and the owner directory; returns the owner record path for the canonical id.

    Raises ValueError for a thread id that is not a UUID.
    """
    return os.path.join(directory, canonical_thread(thread))


def owner_of(thread, directory):
    """Takes a thread id and the owner directory; returns the owning TABC home path or None."""
    try:
        with open(owner_path(thread, directory), encoding="utf-8") as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def _write_owner(path, home, replace):
    """Takes a record path and a home; writes the record whole (link when not replace, rename when replace)."""
    tmp = f"{path}.tmp-{os.getpid()}-{uuid.uuid4().hex}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(home)
    try:
        if replace:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def claim_owner(thread, home, directory):
    """Takes a thread id, this home and the owner directory; returns True when this home owns the thread."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        _write_owner(owner_path(thread, directory), home, replace=False)
    except FileExistsError:
        return owner_of(thread, directory) == home
    return True


# ---------------------------------------------------------------- snapshot


class Snapshot:
    """One round of read-only input: routes, eligibility, unread and wanted text per node."""

    def __init__(self, mode, routes, snoozed, removed, unread, senders, ring_text, last_rung):
        self.mode = mode
        self.routes = routes
        self.snoozed = snoozed
        self.removed = removed
        self.unread = unread
        self._senders = senders
        self._ring_text = ring_text
        self._last_rung = last_rung
        self._lines = {}

    def eligible(self, node, thread):
        """Takes a node and a thread; returns True when this node can be notified in that thread."""
        route = self.routes.get(node)
        return bool(route and route[0] == thread and route[1]
                    and node not in self.snoozed and node not in self.removed)

    def included(self, node, thread):
        """Takes a node and a thread; returns True when the node belongs in the thread's text now."""
        if not self.eligible(node, thread):
            return False
        count, _high, has_bc = self.unread.get(node, (0, 0, False))
        return count > 0 and (self.mode == "LIVE" or has_bc)

    def high(self, node):
        """Takes a node; returns the highest unread delivery id (0 when none)."""
        return self.unread.get(node, (0, 0, False))[1]

    def line(self, node):
        """Takes a node; returns its notification line, or None when the sender lookup failed."""
        if node not in self._lines:
            senders = self._senders(node)
            text = self._ring_text(senders) if senders else None
            self._lines[node] = f"{node}: {text}" if text else None
        return self._lines[node]

    def nodes_for(self, thread):
        """Takes a thread; returns the nodes whose live route targets it."""
        return sorted(n for n, r in self.routes.items() if r[0] == thread)

    def last_rung(self, node):
        """Takes a node; returns the last queued high from the 0.2.10 ring ledger."""
        return self._last_rung(node)


class Wanted:
    """The wanted state of one thread: body text (or None) and the high per included node."""

    def __init__(self, body, highs):
        self.body = body
        self.highs = highs


class Paused(Exception):
    """An input for this thread could not be read; the thread does nothing this round."""


class NotOwner(Exception):
    """The owner record no longer names this home; the thread does nothing this round."""


def wanted(snap, thread):
    """Takes a snapshot and a thread; returns Wanted, or raises Paused when a sender lookup failed."""
    nodes = [n for n in snap.nodes_for(thread) if snap.included(n, thread)]
    if not nodes:
        return Wanted(None, {})
    lines = []
    for n in nodes:
        line = snap.line(n)
        if line is None:
            raise Paused(f"sender lookup failed for {n}")
        lines.append(line)
    return Wanted("\n".join(lines), {n: snap.high(n) for n in nodes})


# ---------------------------------------------------------------- state helpers


class Thread:
    """Database access for one thread's row, node rows and item versions."""

    def __init__(self, db, thread, on_phase=None):
        self.db = db
        self.id = thread
        self.on_phase = on_phase

    def row(self):
        """Returns the thread row, or None for a thread never seen."""
        return self.db.execute("SELECT * FROM codex_threads WHERE thread_id=?", (self.id,)).fetchone()

    def set(self, **fields):
        """Takes column values; writes them with a fresh updated_at. With a phase and an on_phase watcher, calls
        on_phase.before() first and on_phase.after(before) after the write."""
        watch = self.on_phase is not None and "phase" in fields
        before = self.on_phase.before() if watch else None
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE codex_threads SET {cols} WHERE thread_id=?", (*fields.values(), self.id))
        if watch:
            self.on_phase.after(before)

    def nodes(self):
        """Returns {node_id: row} for every node row of this thread."""
        return {r["node_id"]: r for r in self.db.execute(
            "SELECT * FROM codex_thread_nodes WHERE thread_id=?", (self.id,))}

    def ensure_node(self, node, eligible):
        """Takes a node and its eligibility now; inserts a node row when missing."""
        self.db.execute(
            "INSERT OR IGNORE INTO codex_thread_nodes (thread_id, node_id, eligible) VALUES (?, ?, ?)",
            (self.id, node, int(eligible)))

    def set_node(self, node, **fields):
        """Takes a node and column values; updates that node row."""
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE codex_thread_nodes SET {cols} WHERE thread_id=? AND node_id=?",
                        (*fields.values(), self.id, node))

    def versions(self, item_seq):
        """Takes an item number; returns its version rows oldest first with highs decoded."""
        rows = self.db.execute(
            "SELECT * FROM codex_item_versions WHERE thread_id=? AND item_seq=? ORDER BY version",
            (self.id, item_seq)).fetchall()
        return [dict(r, highs=json.loads(r["highs"])) for r in rows]

    def add_version(self, item_seq, version, client_msg_id, text, highs, state="intent", submission_id=None):
        """Takes a version's fields; inserts the version row."""
        self.db.execute(
            "INSERT INTO codex_item_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.id, item_seq, version, client_msg_id, submission_id, text,
             json.dumps(highs, sort_keys=True), state, time.time()))

    def confirm_version(self, item_seq, version, submission_id=None):
        """Takes an item number and version; marks that version confirmed."""
        self.db.execute(
            "UPDATE codex_item_versions SET state='confirmed', submission_id=coalesce(?, submission_id)"
            " WHERE thread_id=? AND item_seq=? AND version=?", (submission_id, self.id, item_seq, version))

    def drop_versions(self, keep_item_seq=None):
        """Takes an item number to keep (or None); deletes every other item's versions."""
        self.db.execute(
            "DELETE FROM codex_item_versions WHERE thread_id=? AND item_seq IS NOT ?",
            (self.id, keep_item_seq))

    def event(self, kind, detail=""):
        """Takes an event kind and detail; appends one row to the thread event log."""
        self.db.execute("INSERT INTO codex_thread_events (thread_id, kind, detail, at) VALUES (?, ?, ?, ?)",
                        (self.id, kind, detail, time.time()))

    def has_event(self, kind, detail):
        """Takes an event kind and detail; returns True when this thread's event log holds that exact event."""
        return self.db.execute(
            "SELECT 1 FROM codex_thread_events WHERE thread_id=? AND kind=? AND detail=? LIMIT 1",
            (self.id, kind, detail)).fetchone() is not None

    def note_once(self, kind, detail=""):
        """Takes an event kind and detail; logs it unless the same kind was already noted for this phase."""
        row = self.row()
        if row["noted"] != kind:
            self.event(kind, detail)
            self.set(noted=kind)


def for_node(node_row, item_seq, version):
    """Takes a node row, an item number and a version; returns True when that version counts for the node (after its fence)."""
    fence_item, fence_ver = node_row["fence_item_seq"], node_row["fence_version"]
    return fence_item is None or fence_item != item_seq or version > fence_ver


def tx(db, on_end=None):
    """Takes a connection and an optional on_end(committed) callback; returns a context manager running one
    BEGIN IMMEDIATE transaction."""
    class _Tx:
        def __enter__(self):
            db.execute("BEGIN IMMEDIATE")

        def __exit__(self, exc_type, *_):
            db.execute("ROLLBACK" if exc_type else "COMMIT")
            if on_end:
                on_end(exc_type is None)
    return _Tx()


def _active_writer(exc):
    """Takes an AppServerError; returns True when it is the server's refusal for a thread another client writes."""
    return exc.code == ACTIVE_WRITER_CODE and ACTIVE_WRITER_TEXT in str(exc.message or "")


def _item_fields(row):
    """Takes a thread row (or None); returns the item correlation fields for a diagnostic record."""
    if row is None:
        return {}
    return {"item_seq": row["intent_item_seq"] or row["held_item_seq"], "version": row["intent_version"],
            "client_msg_id": row["intent_client_msg_id"] or row["held_client_msg_id"],
            "submission_id": row["submission_id"], "phase": row["phase"]}


class _Observed:
    """Wraps an app-server client; each queue or turns call adds one diagnostic call record to the reconciler."""

    def __init__(self, client, rec, th):
        self._client = client
        self._rec = rec
        self._th = th

    def _run(self, call, fn, *args):
        t0 = time.monotonic()
        try:
            result = fn(*args)
        except Exception as e:
            self._rec._call(self._th, call, t0, exc=e)
            raise
        deleted_false = call == "delete" and result is False
        self._rec._call(self._th, call, t0, result=REASON_DELETED_FALSE if deleted_false else "ok",
                        submission_id=result if call == "add" else None)
        return result

    def queue_list(self, thread):
        """Takes a thread; returns the client's queue_list result."""
        return self._run("list", self._client.queue_list, thread)

    def queue_add(self, thread, cid, text):
        """Takes a thread, client id and text; returns the client's queue_add result."""
        return self._run("add", self._client.queue_add, thread, cid, text)

    def queue_update(self, thread, sid, text):
        """Takes a thread, submission id and text; returns the client's queue_update result."""
        return self._run("update", self._client.queue_update, thread, sid, text)

    def queue_delete(self, thread, sid):
        """Takes a thread and submission id; returns the client's queue_delete result."""
        return self._run("delete", self._client.queue_delete, thread, sid)

    def thread_resume(self, thread):
        """Takes a thread; returns the client's thread_resume result."""
        return self._run("resume", self._client.thread_resume, thread)

    def turns_newest_first(self, thread):
        """Takes a thread; yields the client's turns, adding one call record when the reading stops."""
        t0 = time.monotonic()
        read = 0
        try:
            for turn in self._client.turns_newest_first(thread):
                read += 1
                yield turn
        except Exception as e:
            self._rec._call(self._th, "turns", t0, exc=e, turns_read=read)
            raise
        except GeneratorExit:
            self._rec._call(self._th, "turns", t0, turns_read=read)
            raise
        self._rec._call(self._th, "turns", t0, turns_read=read)


class _PhaseWatch:
    """Thread.set phase watcher: reads the phase before a write and stages a phase record after it, both under
    the reconciler's _guard."""

    def __init__(self, rec, th):
        self._rec = rec
        self._th = th

    def before(self):
        """Returns the phase before the write, or None when it could not be read."""
        return self._rec._guard(lambda: self._th.row()["phase"])

    def after(self, before):
        """Takes the phase before the write (None when it could not be read); stages one phase record when the
        phase changed, nothing when the phase before is unknown."""
        if before is None:
            return

        def record():
            row = self._th.row()
            if row["phase"] != before:
                self._rec._note("phase", self._th.id, phase_before=before, phase_after=row["phase"],
                                **{k: v for k, v in _item_fields(row).items() if k != "phase"})
        self._rec._guard(record)


# ---------------------------------------------------------------- the reconciler


class Reconciler:
    """Runs one round over every target thread; open_client returns a context-managed app-server client."""

    def __init__(self, db, snap, open_client, home, owner_directory, receipts, record=None, log=print,
                 diag=None, round_id=None):
        self.db = db
        self.diag = diag or NullDiag()
        self.round_id = round_id
        self._staged = []
        self._step_records = []
        self._suppress = None
        self.snap = snap
        self.open_client = open_client
        self.home = home
        self.owner_directory = owner_directory
        self.receipts = receipts
        self.record = record or (lambda node, high, unread, outcome: None)
        self.log = log

    def targets(self):
        """Returns route targets plus non-idle threads this home owns."""
        threads = {r[0] for r in self.snap.routes.values()}
        for (t,) in self.db.execute("SELECT thread_id FROM codex_threads WHERE phase != ?", (IDLE,)):
            if owner_of(t, self.owner_directory) == self.home:
                threads.add(t)
        return sorted(threads)

    def run(self):
        """Runs every target thread once; returns {thread: outcome word or "<word>: <reason_class> [code]"}."""
        out = {}
        for thread in self.targets():
            self._step_records, self._staged, self._suppress = [], [], None
            row = self.db.execute("SELECT phase FROM codex_threads WHERE thread_id=?", (thread,)).fetchone()
            before = row["phase"] if row else None
            err = None
            try:
                out[thread] = word = self.step(thread)
            except Paused as e:
                out[thread], word = f"paused: {e}", "paused"
                self._suppress = "paused"
            except NotOwner:
                out[thread] = word = "not-owner"
            except AppServerUnavailable as e:
                word, err = "unavailable", error_fields(e)
                out[thread] = f"{word}: {error_summary(err)}"
            except AppServerError as e:
                word, err = "refused", error_fields(e)
                out[thread] = f"{word}: {error_summary(err)}"
            self._end_step(thread, before, word, err)
        return out

    # -- diagnostic records

    def _rec(self, event, thread, **fields):
        """Takes an event, a thread and fields; returns one diagnostic record dict for this round."""
        return {"at": time.time(), "event": event, "round": self.round_id, "thread": thread, **fields}

    def _guard(self, fn):
        """Takes a diagnostic step; runs it and returns its value, or counts its exception in diag and returns
        None. Diagnostic steps never change a round's state or result."""
        try:
            return fn()
        except Exception as e:
            self.diag.failed(e)
            return None

    def _note(self, event, thread, **fields):
        """Stages a diagnostic record; it is kept only if the enclosing transaction commits."""
        self._guard(lambda: self._staged.append(self._rec(event, thread, **fields)))

    def _note_now(self, event, thread, **fields):
        """Adds a diagnostic record outside a transaction to this step's records."""
        self._guard(lambda: self._step_records.append(self._rec(event, thread, **fields)))

    def _tx(self):
        self._staged = []
        return tx(self.db, self._tx_end)

    def _tx_end(self, committed):
        if committed:
            self._step_records.extend(self._staged)
        self._staged = []

    def _call(self, th, call, t0, result=None, exc=None, **fields):
        """Adds one call record (duration from t0, item fields, error class and code) to this step's records."""
        ms = round((time.monotonic() - t0) * 1000, 1)

        def make():
            extra = error_fields(exc) if exc is not None else {}
            return self._rec("call", th.id, call=call, ms=ms, result=result or ("error" if exc is not None else "ok"),
                             **{**_item_fields(th.row()), **extra,
                                **{k: v for k, v in fields.items() if v is not None}})
        self._guard(lambda: self._step_records.append(make()))

    def _phase_changed(self, th):
        """Takes a thread; returns its phase watcher whose steps run under _guard."""
        return _PhaseWatch(self, th)

    def _end_step(self, thread, before, word, err):
        """Writes the step's records, or counts a steady, unreachable or suppressed round as one repeat."""
        try:
            records = self._step_records
            steady = word == "held" and all(r["event"] == "call" and r["call"] == "list"
                                             and r["result"] == "ok" for r in records)
            unreachable = (word == "unavailable" and len(records) == 1 and records[0].get("event") == "call"
                           and records[0].get("call") == "connect" and records[0].get("result") == "error")
            reason = (self._suppress or ("held_waiting" if steady else None)
                      or (f"unavailable_{err['reason_class']}" if unreachable else None))
            if reason:
                self.diag.suppress(thread, reason, self.round_id)
                return
            self.diag.release(thread, self.round_id, at=min((r["at"] for r in records), default=None))
            row = self.db.execute("SELECT phase FROM codex_threads WHERE thread_id=?", (thread,)).fetchone()
            for r in records:
                at = r.pop("at")
                self.diag.write(r.pop("event"), at=at, **r)
            self.diag.write("round", round=self.round_id, thread=thread, outcome=word,
                            phase_before=before, phase_after=row["phase"] if row else None, **(err or {}))
        except Exception as e:
            self.diag.failed(e)

    # -- one thread

    def step(self, thread):
        """Takes a thread; reconciles it once and returns a short outcome word."""
        th = Thread(self.db, thread)
        th.on_phase = self._phase_changed(th)
        if not claim_owner(thread, self.home, self.owner_directory):
            with self._tx():
                if th.row() is None:
                    self._insert(thread, IDLE)
                th.note_once("NOT_OWNER", owner_of(thread, self.owner_directory) or "")
            self._suppress = "not_owner"
            return "not-owner"
        want = wanted(self.snap, thread)
        if self._quiet(th, want):
            return "idle"
        with ExitStack() as stack:
            t0 = time.monotonic()
            try:
                client = stack.enter_context(self.open_client())
            except AppServerUnavailable as e:
                self._call(th, "connect", t0, exc=e)
                raise
            return self._step(th, want, _Observed(client, self, th))

    def _quiet(self, th, want):
        """Returns True for an IDLE thread with no new letter after the fence; that round needs no server call."""
        row = th.row()
        if row is None or row["phase"] != IDLE:
            return False
        with self._tx():
            for n in self.snap.nodes_for(th.id):
                th.ensure_node(n, self.snap.eligible(n, th.id))
        self._fence(th)
        if want.body is None:
            self._suppress = self._silent_reason(th.id) or "no_mail"
            return True
        if not self._new_letters(th, want):
            self._suppress = "already_notified"
            return True
        if self._held_back(th, self._refusal_key(want)):
            self._suppress = "refusal_hold"
            return True
        return False

    def _silent_reason(self, thread):
        """Takes a thread with nothing to show; returns why mail is not shown (shadow, snoozed) or None."""
        nodes = self.snap.nodes_for(thread)
        if self.snap.mode != "LIVE" and any(self.snap.unread.get(n, (0,))[0] for n in nodes):
            return "shadow"
        if any(n in self.snap.snoozed for n in nodes):
            return "snoozed"
        return None

    def _insert(self, thread, phase):
        self.db.execute(
            "INSERT INTO codex_threads (thread_id, phase, updated_at) VALUES (?, ?, ?)",
            (thread, phase, time.time()))
        self._note("phase", thread, phase_before=None, phase_after=phase)

    def _step(self, th, want, client):
        with self._tx():
            if th.row() is None:
                self._insert(th.id, NEW)
            for n in self.snap.nodes_for(th.id):
                th.ensure_node(n, self.snap.eligible(n, th.id))
        phase = th.row()["phase"]
        if phase in (NEW, LEGACY):
            result = self._adopt(th, client) if phase == NEW else self._legacy(th, client)
            if th.row()["phase"] != IDLE:
                return result
        if phase == UNKNOWN:
            with self._tx():
                th.note_once(UNKNOWN, "unconfirmed add; run the resolve command")
            self._suppress = "unknown_wait"
            return "unknown"
        if phase in INTENT_PHASES:
            result = self._recover(th, want, client)
            self._fence(th)
            return result
        self._fence(th)
        return self._act(th, want, client)

    def _owned(self, th):
        """Raises NotOwner unless the owner record still names this home; called inside each intent transaction."""
        if owner_of(th.id, self.owner_directory) != self.home:
            raise NotOwner(th.id)

    # -- re-enable fence

    def _fence(self, th):
        row = th.row()
        if row["phase"] not in FENCE_PHASES:
            return
        with self._tx():
            versions = th.versions(row["held_item_seq"]) if row["held_item_seq"] else []
            for node, nr in th.nodes().items():
                now = self.snap.eligible(node, th.id)
                if now == bool(nr["eligible"]):
                    continue
                if not now:
                    th.set_node(node, eligible=0)
                    continue
                if self._alive(node, versions):
                    th.set_node(node, eligible=1)
                    continue
                top = max((v["version"] for v in versions), default=None)
                th.set_node(node, eligible=1, notified=0,
                            gone_floor=0 if row["phase"] == GONE else nr["gone_floor"],
                            fence_item_seq=row["held_item_seq"] if versions else None,
                            fence_version=top)

    @staticmethod
    def _alive(node, versions):
        """Takes a node and an item's versions; returns True when its notice may still be queued."""
        confirmed = [v for v in versions if v["state"] == "confirmed"]
        last = confirmed[-1]["version"] if confirmed else 0
        if confirmed and node in confirmed[-1]["highs"]:
            return True
        return any(v["state"] == "intent" and v["version"] > last and node in v["highs"] for v in versions)

    # -- action table

    def _new_letters(self, th, want, floor_column="notified"):
        nodes = th.nodes()
        for node, high in want.highs.items():
            floor = nodes[node][floor_column] if node in nodes else 0
            if high > (floor or 0):
                return True
        return False

    def _act(self, th, want, client):
        phase = th.row()["phase"]
        if phase == IDLE:
            if want.body is not None and self._new_letters(th, want):
                if self._held_back(th, self._refusal_key(want)):
                    return self._hold()
                return self._add(th, want, client)
            return "idle"
        if phase == HELD:
            items = client.queue_list(th.id)
            row = th.row()
            if not any(i.get("id") == row["submission_id"] for i in items):
                return self._gone_check(th, want, client)
            if want.body is None:
                if self._held_back(th, self._refusal_key(want)):
                    return self._hold()
                return self._delete(th, client)
            if self._new_letters(th, want) or body_hash(want.body) != row["body_hash"]:
                if self._held_back(th, self._refusal_key(want)):
                    return self._hold()
                return self._update(th, want, client)
            self._resume_once(th, client)
            return "held"
        if phase == GONE:
            return self._gone_round(th, want, client)
        return phase.lower()

    def _resume_once(self, th, client):
        """Takes a HELD thread whose item this round's list still shows and the round's client; once per item,
        after RESUME_HELD_S of holding, logs and commits RESUME_TRY, calls thread/resume and logs the result."""
        if os.environ.get(RESUME_SWITCH) == RESUME_SWITCH_OFF:
            return
        row = th.row()
        seq, added = row["held_item_seq"], row["held_added_at"]
        if seq is None or added is None or time.time() - added < RESUME_HELD_S:
            return
        detail = f"item_seq={seq}"
        with self._tx():
            self._owned(th)
            if th.has_event(RESUME_TRY, detail):
                return
            th.event(RESUME_TRY, detail)
        try:
            client.thread_resume(th.id)
            kind, err = RESUME_OK, None
        except AppServerError as e:
            kind, err = (RESUME_REFUSED if _active_writer(e) else RESUME_ERROR), error_fields(e)
        except AppServerUnavailable as e:
            kind, err = RESUME_ERROR, error_fields(e)
        try:
            with self._tx():
                th.event(kind, detail if err is None else f"{detail} {error_summary(err)}")
        except sqlite3.Error as e:
            self.diag.failed(e)

    def _add(self, th, want, client):
        with self._tx():
            self._owned(th)
            row = th.row()
            seq = row["next_item_seq"]
            cid = f"{CLIENT_ID_PREFIX}{uuid.uuid4()}"
            text = full_text(want.body, seq, 1)
            th.add_version(seq, 1, cid, text, want.highs)
            th.set(phase=ADD_INTENT, next_item_seq=seq + 1, intent_item_seq=seq, intent_version=1,
                   intent_client_msg_id=cid, intent_added_at=time.time(), intent_reason="new",
                   noted=None)
        try:
            submission = client.queue_add(th.id, cid, text)
        except AppServerError as e:
            with self._tx():
                prev = GONE if th.row()["held_item_seq"] and self._has_floor(th) else IDLE
                self.db.execute("DELETE FROM codex_item_versions WHERE thread_id=? AND item_seq=?", (th.id, seq))
                th.set(phase=prev, intent_item_seq=None, intent_version=None, intent_client_msg_id=None,
                       intent_reason=None)
                self._mark_refused(th, self._refusal_key(want), "ADD_REFUSED", error_fields(e))
            return "refused"
        self._confirm_add(th, submission)
        return "queued"

    @staticmethod
    def _refusal_key(want):
        """Takes a want; returns the key a refusal is remembered by: the delete key when no body, else a hash of
        the body and the per-node highs (new mail with the same text gives a new key)."""
        if want.body is None:
            return DELETE_REFUSAL_KEY
        return body_hash(want.body + "\n" + json.dumps(want.highs, sort_keys=True))

    @staticmethod
    def _held_back(th, key):
        """Takes a thread and a refusal key; returns True while the key matches the last refusal and
        REFUSAL_RETRY_S has not passed."""
        row = th.row()
        return row["refused_hash"] == key and time.time() - (row["refused_at"] or 0) < REFUSAL_RETRY_S

    def _hold(self):
        """Marks this round as held back by a recorded refusal; returns the outcome word."""
        self._suppress = "refusal_hold"
        return "refused"

    def _mark_refused(self, th, key, kind, err, relist=None, item="our item"):
        """Takes a thread, a refusal key, an event kind, error fields, the re-read result and which item; records
        the refusal inside the caller's transaction. The event detail holds the error class and code only."""
        now = time.time()
        th.set(refused_hash=key, refused_at=now)
        th.note_once(kind, f"{item}: {error_summary(err)}")
        self._note("refusal", th.id, kind=kind, relist=relist, retry_at=now + REFUSAL_RETRY_S, **err)

    def _note_absent(self, th, kind, err):
        """Records a refused call whose item the re-read no longer lists (not inside a transaction)."""
        self._note_now("refusal", th.id, kind=kind, relist="absent", **err)

    def _has_floor(self, th):
        return any(r["gone_floor"] is not None for r in th.nodes().values())

    def _confirm_add(self, th, submission):
        with self._tx():
            row = th.row()
            seq, ver = row["intent_item_seq"], row["intent_version"]
            (version,) = [v for v in th.versions(seq) if v["version"] == ver]
            th.confirm_version(seq, ver, submission)
            th.drop_versions(keep_item_seq=seq)
            for node, nr in th.nodes().items():
                fields = {"prev_notified": nr["notified"], "gone_floor": None,
                          "in_item": int(node in version["highs"])}
                if node in version["highs"]:
                    fields["notified"] = version["highs"][node]
                th.set_node(node, **fields)
            body = version["text"].rsplit("\n", 1)[0]
            th.set(phase=HELD, held_item_seq=seq, held_client_msg_id=version["client_msg_id"],
                   held_added_at=row["intent_added_at"], submission_id=submission,
                   body_hash=body_hash(body), intent_item_seq=None, intent_version=None,
                   intent_client_msg_id=None, intent_reason=None, noted=None,
                   refused_hash=None, refused_at=None)
        self._record(version["highs"], OUT_QUEUED)

    def _update(self, th, want, client):
        with self._tx():
            self._owned(th)
            row = th.row()
            seq = row["held_item_seq"]
            ver = max(v["version"] for v in th.versions(seq)) + 1
            text = full_text(want.body, seq, ver)
            th.add_version(seq, ver, row["held_client_msg_id"], text, want.highs)
            th.set(phase=UPDATE_INTENT, intent_item_seq=seq, intent_version=ver, intent_reason="update")
        try:
            client.queue_update(th.id, row["submission_id"], text)
        except AppServerError as e:
            if not any(i["id"] == row["submission_id"] for i in client.queue_list(th.id)):
                self._note_absent(th, "UPDATE_REFUSED", error_fields(e))
                return self._gone_check(th, want, client)
            with self._tx():
                self.db.execute("DELETE FROM codex_item_versions WHERE thread_id=? AND item_seq=? AND version=?",
                                (th.id, seq, ver))
                th.set(phase=HELD, intent_item_seq=None, intent_version=None, intent_reason=None)
                self._mark_refused(th, self._refusal_key(want), "UPDATE_REFUSED", error_fields(e),
                                   relist="present")
            return "refused"
        self._confirm_update(th)
        return "updated"

    def _confirm_update(self, th):
        with self._tx():
            row = th.row()
            seq, ver = row["intent_item_seq"], row["intent_version"]
            (version,) = [v for v in th.versions(seq) if v["version"] == ver]
            th.confirm_version(seq, ver)
            for node in th.nodes():
                fields = {"in_item": int(node in version["highs"])}
                if node in version["highs"]:
                    fields["notified"] = version["highs"][node]
                th.set_node(node, **fields)
            body = version["text"].rsplit("\n", 1)[0]
            th.set(phase=HELD, body_hash=body_hash(body), intent_item_seq=None,
                   intent_version=None, intent_reason=None, noted=None, refused_hash=None, refused_at=None)
        self._record(version["highs"], OUT_UPDATED)

    def _delete(self, th, client):
        with self._tx():
            self._owned(th)
            th.set(phase=DELETE_INTENT, intent_reason="delete")
        row = th.row()
        none = Wanted(None, {})
        try:
            deleted = client.queue_delete(th.id, row["submission_id"])
            err = {"reason_class": REASON_DELETED_FALSE}
        except AppServerError as e:
            deleted, err = False, error_fields(e)
        if deleted:
            highs = {n: nr["notified"] for n, nr in th.nodes().items() if nr["in_item"]}
            self._retire(th, "deleted")
            self._record(highs, OUT_DELETED)
            return "deleted"
        if not any(i["id"] == row["submission_id"] for i in client.queue_list(th.id)):
            self._note_absent(th, "DELETE_REFUSED", err)
            return self._gone_check(th, none, client)
        with self._tx():
            th.set(phase=HELD, intent_reason=None)
            self._mark_refused(th, DELETE_REFUSAL_KEY, "DELETE_REFUSED", err, relist="present")
        return "refused"

    def _retire(self, th, reason):
        """Takes a thread and a reason; retires its item to IDLE in one transaction."""
        with self._tx():
            self._retire_rows(th, reason)

    def _retire_rows(self, th, reason):
        """Takes a thread and a reason; drops item versions and sets IDLE inside the caller's transaction."""
        th.drop_versions(keep_item_seq=None)
        for node in th.nodes():
            th.set_node(node, in_item=0, gone_floor=None)
        th.set(phase=IDLE, held_item_seq=None, held_client_msg_id=None, held_added_at=None,
               submission_id=None, body_hash=None, intent_item_seq=None, intent_version=None,
               intent_client_msg_id=None, intent_reason=None, noted=None,
               refused_hash=None, refused_at=None)
        th.event("RETIRED", reason)

    # -- recovery after an unanswered call

    def _recover(self, th, want, client):
        row = th.row()
        items = client.queue_list(th.id)
        if row["phase"] == ADD_INTENT:
            match = [i for i in items if i["client_id"] == row["intent_client_msg_id"]]
            if match:
                self._confirm_add(th, match[-1]["id"])
                return "queued"
            with self._tx():
                th.set(phase=UNKNOWN)
                th.note_once(UNKNOWN, "add intent not found in the queue")
            return "unknown"
        present = any(i.get("id") == row["submission_id"] for i in items)
        if not present:
            return self._gone_check(th, want, client)
        if row["phase"] == DELETE_INTENT or want.body is None:
            return self._delete(th, client)
        return self._update(th, want, client)

    # -- a held item is no longer queued

    def _find_turn(self, th, client):
        """Returns the consumed input text of our held item, "" for non-text input, or None when not found."""
        row = th.row()
        for turn in client.turns_newest_first(th.id):
            if turn["started_at"] < (row["held_added_at"] or 0) - 1:
                return None
            for message in turn["user_messages"]:
                if message["client_id"] == row["held_client_msg_id"]:
                    self._note_now("turn_started", th.id, client_msg_id=row["held_client_msg_id"],
                                   item_seq=row["held_item_seq"], server_started_at=turn["started_at"],
                                   first_seen_at=time.time())
                    return message["text"] if message["text"] is not None else ""
        return None

    def _gone_check(self, th, want, client):
        text = self._find_turn(th, client)
        if text is None:
            self._enter_gone(th)
            return "gone"
        self._consumed(th, text)
        self._fence(th)
        return self._act(th, want, client)

    def _consumed(self, th, text):
        with self._tx():
            row = th.row()
            seq = row["held_item_seq"]
            versions = th.versions(seq)
            tag = parse_tag(text) if text else None
            match = [v for v in versions if tag and tag == (seq, v["version"]) and v["text"] == text]
            nodes = th.nodes()
            for node, nr in nodes.items():
                mine = [v for v in versions if for_node(nr, seq, v["version"])]
                if not any(node in v["highs"] for v in versions):
                    continue
                if match:
                    v = match[0]
                    if not for_node(nr, seq, v["version"]):
                        continue
                    th.set_node(node, notified=v["highs"].get(node, nr["prev_notified"]))
                else:
                    top = max((v["highs"][node] for v in mine if node in v["highs"]), default=0)
                    th.set_node(node, notified=max(nr["notified"], top))
            if not match:
                th.event("EDITED_OUTSIDE", f"item {seq}")
            self._retire_rows(th, "consumed")

    def _enter_gone(self, th):
        with self._tx():
            row = th.row()
            seq = row["held_item_seq"]
            versions = th.versions(seq)
            floors = {}
            for node, nr in th.nodes().items():
                top = max((v["highs"][node] for v in versions
                           if node in v["highs"] and for_node(nr, seq, v["version"])), default=0)
                floors[node] = max(nr["notified"], top)
                th.set_node(node, gone_floor=floors[node])
            th.set(phase=GONE, intent_item_seq=None, intent_version=None, intent_reason=None)
            th.note_once(GONE, f"item {seq} left the queue without a matching turn")
        self._record({n: f for n, f in floors.items() if f}, OUT_UNKNOWN)

    def _gone_round(self, th, want, client):
        text = self._find_turn(th, client)
        if text is not None:
            self._consumed(th, text)
            self._fence(th)
            return self._act(th, want, client)
        if want.body is None:
            with self._tx():
                for node, nr in th.nodes().items():
                    if nr["gone_floor"] is not None:
                        th.set_node(node, notified=nr["gone_floor"])
                self._retire_rows(th, "gone-cleared")
            return "idle"
        if self._new_letters(th, want, floor_column="gone_floor"):
            if self._held_back(th, self._refusal_key(want)):
                return self._hold()
            ours = [i for i in client.queue_list(th.id)
                    if i["client_id"].startswith(CLIENT_ID_PREFIX)]
            if ours:
                return "gone"
            return self._add(th, want, client)
        return "gone"

    # -- 0.2.10 items and first contact

    def _adopt(self, th, client):
        items = client.queue_list(th.id)
        ours = [i for i in items if i.get("id") in self.receipts(th.id)]
        with self._tx():
            for node in th.nodes():
                th.set_node(node, notified=self.snap.last_rung(node))
            if not ours:
                th.set(phase=IDLE)
                return "idle"
            if len(ours) > 1:
                th.set(phase=LEGACY)
                return "legacy"
            self._hold_legacy(th, ours[0])
        return "held"

    def _hold_legacy(self, th, item):
        row = th.row()
        seq = row["next_item_seq"]
        highs = {n: r["notified"] for n, r in th.nodes().items() if r["notified"]}
        th.add_version(seq, 0, item["client_id"], item["text"], highs,
                       state="confirmed", submission_id=item["id"])
        th.set(phase=HELD, next_item_seq=seq + 1, held_item_seq=seq,
               held_client_msg_id=item["client_id"], held_added_at=time.time(),
               submission_id=item["id"], body_hash=None)

    def _legacy(self, th, client):
        items = client.queue_list(th.id)
        ours = [i for i in items if i.get("id") in self.receipts(th.id)]
        if len(ours) > 1:
            key = f"{DELETE_REFUSAL_KEY}:{ours[0]['id']}"
            if self._held_back(th, key):
                return self._hold()
            with self._tx():
                self._owned(th)
            try:
                deleted = client.queue_delete(th.id, ours[0]["id"])
                err = {"reason_class": REASON_DELETED_FALSE}
            except AppServerError as e:
                deleted, err = False, error_fields(e)
            if not deleted:
                with self._tx():
                    self._mark_refused(th, key, "DELETE_REFUSED", err, item="legacy item")
                return "refused"
            return "legacy"
        with self._tx():
            th.set(refused_hash=None, refused_at=None)
            if ours:
                self._hold_legacy(th, ours[0])
            else:
                th.set(phase=IDLE)
        return "held" if ours else "idle"

    def _record(self, highs, outcome):
        if self.snap is None:
            return
        for node, high in highs.items():
            self.record(node, high, self.snap.unread.get(node, (0, 0, False))[0], outcome)


# ---------------------------------------------------------------- operator commands


def resolve_unknown(db, thread, client, home, directory, confirm_idle=False):
    """Takes a thread in UNKNOWN, an open client, this home and the owner directory; re-reads the queue and returns HELD, IDLE or UNKNOWN.

    IDLE is returned only with confirm_idle, because an unconfirmed add may still be queued.
    Refuses (ValueError) a malformed thread id or a thread this home does not own.
    """
    thread = canonical_thread(thread)
    if owner_of(thread, directory) != home:
        raise ValueError("this home does not own the thread")
    th = Thread(db, thread)
    row = th.row()
    if row is None or row["phase"] != UNKNOWN:
        raise ValueError("thread is not UNKNOWN")
    items = client.queue_list(thread)
    match = [i for i in items if i["client_id"] == row["intent_client_msg_id"]]
    rec = Reconciler(db, None, None, None, None, None)
    with tx(db):
        if th.row()["phase"] != UNKNOWN:
            raise ValueError("thread changed while resolving")
        if match:
            th.set(phase=ADD_INTENT)
        elif not confirm_idle:
            return UNKNOWN
        else:
            if row["intent_item_seq"] != row["held_item_seq"]:
                db.execute("DELETE FROM codex_item_versions WHERE thread_id=? AND item_seq=?",
                           (thread, row["intent_item_seq"]))
            th.set(phase=GONE if row["held_item_seq"] else IDLE, intent_item_seq=None,
                   intent_version=None, intent_client_msg_id=None, intent_reason=None)
            th.event("RESOLVED", "operator confirmed no queued item")
    if match:
        rec._confirm_add(th, match[-1]["id"])
        return HELD
    return th.row()["phase"]


def clear_refusal(db, thread, directory, home):
    """Takes this home's receipt connection, a thread, the owner directory and this home; forgets the last refusal.

    The next round sends the wanted state again. Refuses (ValueError) a malformed id, a thread this home does not
    own, or a thread with no refusal recorded. Returns the refused_at time that was cleared.
    """
    thread = canonical_thread(thread)
    if owner_of(thread, directory) != home:
        raise ValueError("this home does not own the thread")
    with tx(db):
        row = Thread(db, thread).row()
        if row is None or row["refused_hash"] is None:
            raise ValueError("no refusal recorded for the thread")
        th = Thread(db, thread)
        th.set(refused_hash=None, refused_at=None, noted=None)
        th.event("REFUSAL_CLEARED", "operator")
    return row["refused_at"]


def release_owner(db, thread, directory, home):
    """Takes this home's receipt connection, a thread, the owner directory and this home; removes the owner record.

    Refuses (ValueError) unless this home owns the thread and the thread is IDLE, checked in one transaction.
    """
    thread = canonical_thread(thread)
    with tx(db):
        row = Thread(db, thread).row()
        if row is not None and row["phase"] != IDLE:
            raise ValueError(f"thread is {row['phase']}, not IDLE")
        owner = owner_of(thread, directory)
        if owner != home:
            raise ValueError(f"owner is {owner or 'nobody'}, not this home")
        os.unlink(owner_path(thread, directory))


def take_orphan(thread, directory, home, confirmed=False):
    """Takes a thread, the owner directory, this home and confirmation; makes this home the owner when the old owner home is gone.

    Refuses (ValueError) a malformed thread id, an old owner home that still exists, or missing confirmation; returns the old owner.
    """
    thread = canonical_thread(thread)
    owner = owner_of(thread, directory)
    if owner is None or owner == home:
        claim_owner(thread, home, directory)
        return owner
    if os.path.exists(owner):
        raise ValueError(f"owner home {owner} exists; release the thread from that home")
    if not confirmed:
        raise ValueError(f"owner home {owner} is gone; items it queued cannot be seen from here. Repeat with confirmation")
    _write_owner(owner_path(thread, directory), home, replace=True)
    return owner
