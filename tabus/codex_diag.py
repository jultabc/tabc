"""Diagnostic log for the Codex queue notifier: one JSON object per line in its own rotated file.

DiagLog(path, log).write(event, **fields) appends {"at", "event", ...fields}; it never raises.
"""

import json
import os
import re
import time
from datetime import datetime, timezone

from .codex_appserver import AppServerError, AppServerUnavailable

DIAG_FILE = os.path.join("logs", "codex-diag.jsonl")
DIAG_MAX_BYTES = 5 * 1024 * 1024
DIAG_KEEP = 3
REASON_REFUSED = "refused"
REASON_DELETED_FALSE = "deleted_false"
REASON_UNKNOWN = "unknown"
ISO_FIELDS = ("first_seen_at", "retry_at", "since", "observed_at")
SINCE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:T(\d{2})(?::(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?)?)?Z?")


def utc_iso(epoch):
    """Takes epoch seconds; returns a UTC ISO 8601 string with milliseconds."""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_since(text):
    """Takes a UTC ISO 8601 date or date-time (to any precision, optional Z); returns it in the record "at"
    form (YYYY-MM-DDTHH:MM:SS.mmmZ) with missing parts as zero. Raises ValueError for any other text."""
    m = SINCE_RE.fullmatch(text or "")
    if m is None:
        raise ValueError(f"--since must look like 2026-12-03T01:00 or 2026-12-03T01:00:05.250Z, got {text!r}")
    day, hh, mm, ss, frac = m.groups()
    stamp = f"{day}T{hh or '00'}:{mm or '00'}:{ss or '00'}.{(frac or '').ljust(3, '0')[:3]}"
    datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%f")
    return stamp + "Z"


def error_fields(exc):
    """Takes an exception; returns {"reason_class", "error_code"} without any message text."""
    if isinstance(exc, AppServerError):
        code = exc.code if isinstance(exc.code, int) and not isinstance(exc.code, bool) else None
        return {"reason_class": REASON_REFUSED, "error_code": code}
    if isinstance(exc, AppServerUnavailable):
        return {"reason_class": exc.reason}
    return {"reason_class": REASON_UNKNOWN, "error_type": type(exc).__name__}


def error_summary(err):
    """Takes error_fields output; returns "<reason_class>" or "<reason_class> <error_code>" with no message text."""
    code = err.get("error_code")
    return err["reason_class"] + (f" {code}" if code is not None else "")


class DiagLog:
    """Appends records to path, rotating at DIAG_MAX_BYTES and keeping DIAG_KEEP old files.

    A failed write is counted (failures, last_failure_at); log(line) is called on the first failure of a
    streak and on recovery. write() never raises.
    """

    def __init__(self, path, log=lambda line: None):
        self.path = path
        self.log = log
        self.failures = 0
        self.last_failure_at = None
        self.failing = False
        self.suppressed = {}

    def suppress(self, thread, reason, round_id=None):
        """Takes a thread and a suppression reason; writes the first round of a run, counts the rest."""
        current = self.suppressed.get(thread)
        if current and current["reason"] == reason:
            current["count"] += 1
            return
        self.release(thread, round_id)
        self.suppressed[thread] = {"reason": reason, "count": 1, "since": time.time()}
        self.write("suppressed", thread=thread, round=round_id, reason=reason)

    def release(self, thread, round_id=None, at=None):
        """Takes a thread and an optional end time; ends its suppression run with one line giving the reason,
        count and start."""
        current = self.suppressed.pop(thread, None)
        if current:
            self.write("suppressed_end", at=at, thread=thread, round=round_id, reason=current["reason"],
                       count=current["count"], since=current["since"])

    def write(self, event, at=None, **fields):
        """Takes an event name, an optional epoch time and fields; appends one line (None fields left out).
        Returns True when written."""
        record = {"at": utc_iso(time.time() if at is None else at), "event": event}
        for k, v in fields.items():
            if v is None:
                continue
            record[k] = utc_iso(v) if k in ISO_FIELDS and isinstance(v, (int, float)) else v
        try:
            line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._rotate(len(line.encode()))
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception as e:
            self.failed(e)
            return False
        if self.failing:
            self.failing = False
            self.log(f"codex diag log writing again after {self.failures} failed writes")
        return True

    def failed(self, exc):
        """Takes the exception of a failed diagnostic step; counts it and logs the first of a streak."""
        self.failures += 1
        self.last_failure_at = time.time()
        if not self.failing:
            self.failing = True
            self.log(f"codex diag log write failed: {type(exc).__name__}")

    def _rotate(self, incoming):
        try:
            size = os.path.getsize(self.path)
        except FileNotFoundError:
            return
        if size + incoming <= DIAG_MAX_BYTES:
            return
        for n in range(DIAG_KEEP - 1, 0, -1):
            older = f"{self.path}.{n}"
            if os.path.exists(older):
                os.replace(older, f"{self.path}.{n + 1}")
        os.replace(self.path, f"{self.path}.1")


class NullDiag:
    """A DiagLog stand-in that writes nothing."""

    failures = 0
    last_failure_at = None

    def write(self, event, at=None, **fields):
        """Takes an event name and fields; does nothing and returns False."""
        return False

    def failed(self, exc):
        """Does nothing."""

    def suppress(self, thread, reason, round_id=None):
        """Does nothing."""

    def release(self, thread, round_id=None, at=None):
        """Does nothing."""


HEALTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS codex_diag_health (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    failures INTEGER NOT NULL,
    last_failure_at REAL
);
"""


def save_health(db, diag):
    """Takes the receipt connection and a DiagLog; stores its failure count and last failure time when they
    changed. A failed store is counted in the DiagLog."""
    if getattr(diag, "_saved_failures", 0) == diag.failures:
        return
    try:
        db.executescript(HEALTH_SCHEMA)
        db.execute("INSERT OR REPLACE INTO codex_diag_health (id, failures, last_failure_at) VALUES (1, ?, ?)",
                   (diag.failures, diag.last_failure_at))
        diag._saved_failures = diag.failures
    except Exception as e:
        diag.failed(e)


def load_health(db):
    """Takes the receipt connection; returns (failures, last_failure_at), (0, None) when nothing was stored, or
    (None, None) when the stored values could not be read."""
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_diag_health'").fetchone() is None:
            return 0, None
        row = db.execute("SELECT failures, last_failure_at FROM codex_diag_health WHERE id = 1").fetchone()
    except Exception:
        return None, None
    return (row[0], row[1]) if row else (0, None)


def read_records(path, thread=None, since=None):
    """Takes the log path, an optional thread id and an optional UTC ISO start (any form parse_since takes);
    returns matching records oldest first from the rotated files and the current file. Unreadable lines are
    skipped."""
    since = parse_since(since) if since is not None else None
    out = []
    for name in [f"{path}.{n}" for n in range(DIAG_KEEP, 0, -1)] + [path]:
        try:
            with open(name, encoding="utf-8") as f:
                lines = f.readlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if thread is not None and r.get("thread") != thread:
                continue
            if since is not None and r.get("at", "") < since:
                continue
            out.append(r)
    return out
