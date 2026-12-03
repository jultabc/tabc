"""One reconcile round for codex-queue routes.

run_round(mode, senders, log) reads the bus and the ring ledger read-only, runs the
Reconciler over every target thread and returns (codex_nodes, {thread: outcome}).
"""

import sqlite3
from contextlib import closing

from . import codex_coalesce as cc
from . import doorbell_poll, paths
from .codex_appserver import AppServerClient
from .codex_queue import CODEX_QUEUE_ADAPTER, thread_id as canonical_thread
from .ring import ring_text

RECEIPT_DB_NAME = "codex_queue_receipts.db"


def codex_routes(bcn, log):
    """Takes a read-only bus connection; returns {node: (thread, auto_enter)} for live codex-queue routes."""
    enter = doorbell_poll.route_enter_select(bcn)
    out = {}
    for node, target, on in bcn.execute(
        f"SELECT node_id, target, {enter} FROM tab_routes WHERE adapter=? AND revoked_at IS NULL",
        (CODEX_QUEUE_ADAPTER,),
    ):
        try:
            out[node] = (canonical_thread(target), bool(on))
        except ValueError:
            log(f"codex-queue route for {node} has a malformed target; skipped")
    return out


def legacy_receipts(db):
    """Takes the receipt connection; returns a function thread -> set of 0.2.10 QUEUED submission ids."""
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_queue_receipts'"
    ).fetchone() is None:
        return lambda thread: set()

    def receipts(thread):
        return {r[0] for r in db.execute(
            "SELECT submission_id FROM codex_queue_receipts"
            " WHERE thread_id=? AND state='QUEUED' AND submission_id IS NOT NULL",
            (thread,))}
    return receipts


def run_round(mode, senders, log=print, open_client=AppServerClient, receipt_db=None):
    """Takes the doorbell mode, a node -> unread senders function and a logger; returns (codex nodes, outcomes).

    Raises when the bus or the route table cannot be read; nothing is acted on then.
    """
    with closing(doorbell_poll.tabus_ro()) as bcn:
        routes = codex_routes(bcn, log)
        snoozed = doorbell_poll.snoozed_nodes(bcn)
        removed = doorbell_poll.removed_nodes(bcn)
        unread = {r: (count, high, bc) for r, count, high, _mids, bc in doorbell_poll.scan_unread(bcn)
                  if r in routes}
    with closing(doorbell_poll.ledger()) as led, \
            closing(cc.connect(receipt_db or paths.state(RECEIPT_DB_NAME))) as db:
        snap = cc.Snapshot(mode, routes, snoozed, removed, unread, senders, ring_text,
                           lambda node: doorbell_poll.last_rung_high(led, node, mode))

        def record(node, high, count, outcome):
            doorbell_poll.record_ring(node, high, count, mode, outcome)

        rec = cc.Reconciler(db, snap, open_client, paths.home(), cc.owner_dir(),
                            legacy_receipts(db), record=record, log=log)
        return set(routes), rec.run()
