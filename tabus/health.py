"""Liveness answer for tabd: the loopback test and the read-only ledger check."""

import ipaddress
import os
import sqlite3

from . import bus

HEALTH_PATH = "/health"
LEDGER_PROBE_SQL = "SELECT 1 FROM messages LIMIT 1"


def is_loopback_address(address) -> bool:
    """Takes a bound socket address string; returns True only for a numeric loopback address."""
    try:
        return ipaddress.ip_address(address).is_loopback
    except (ValueError, TypeError):
        return False


def ledger_readable(path=None) -> bool:
    """Takes a ledger path (default bus.DB_PATH); returns True when it opens read-only and answers the probe query."""
    target = os.path.abspath(bus.DB_PATH if path is None else path)
    try:
        con = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            con.execute(LEDGER_PROBE_SQL).fetchall()
        finally:
            con.close()
    except Exception:
        return False
    return True


def health_answer(path=None):
    """Takes a ledger path (default bus.DB_PATH); returns (status code, JSON body) for GET /health."""
    if ledger_readable(path):
        return 200, {"ok": True, "db": "ok", "version": bus.__version__}
    return 503, {"ok": False, "db": "error"}
