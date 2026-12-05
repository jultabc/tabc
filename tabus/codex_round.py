"""One reconcile round for codex-queue routes.

run_round(mode, senders, log) reads the bus and the ring ledger read-only, runs the
Reconciler over every target thread and returns (codex_nodes, {thread: outcome}).
"""

import itertools
import os
import sqlite3
import time
from contextlib import closing

from . import codex_coalesce as cc
from . import codex_diag, doorbell_poll, paths
from .bus import UNREAD_STATES
from .states import SETTLED_STATES
from .codex_appserver import AppServerClient
from .codex_queue import CODEX_QUEUE_ADAPTER, thread_id as canonical_thread
from .ring import ring_text

RECEIPT_DB_NAME = "codex_queue_receipts.db"
ID_BATCH = 500
_DIAGS = {}
_ROUNDS = itertools.count(1)
_LAST_UNREAD = {}


def diag_path():
    """Returns the diagnostic log path inside this home."""
    return os.path.join(paths.home(), codex_diag.DIAG_FILE)


def diag_for(path, log):
    """Takes a log path and a logger; returns this process's DiagLog for that path (one per path)."""
    if path not in _DIAGS:
        _DIAGS[path] = codex_diag.DiagLog(path, log)
    return _DIAGS[path]


def _unread_ids(bcn, nodes):
    """Takes a read-only bus connection and nodes; returns {node: set of unread delivery ids}."""
    if not nodes:
        return {}
    q = ",".join("?" * len(UNREAD_STATES))
    n = ",".join("?" * len(nodes))
    out = {node: set() for node in nodes}
    for did, node in bcn.execute(
            f"SELECT id, recipient_id FROM deliveries WHERE state IN ({q}) AND recipient_id IN ({n})",
            (*UNREAD_STATES, *sorted(nodes))):
        out[node].add(did)
    return out


def _states(bcn, ids):
    """Takes a read-only bus connection and delivery ids; returns {id: state}."""
    ids, out = sorted(ids), {}
    for i in range(0, len(ids), ID_BATCH):
        part = ids[i:i + ID_BATCH]
        out.update(bcn.execute(f"SELECT id, state FROM deliveries WHERE id IN ({','.join('?' * len(part))})",
                               part).fetchall())
    return out


def observe_unread(bcn, routes, diag, round_id, last=_LAST_UNREAD):
    """Takes a read-only bus connection, the codex routes, a DiagLog, a round id and the previous round's
    {node: (thread, unread ids)}; writes unread_snapshot_changed for each node whose unread set changed on the
    same thread and read for each delivery seen in a read state, then stores this round's ids in last. A node
    whose thread changed starts a new baseline with no records."""
    now_ids = _unread_ids(bcn, set(routes))
    gone = {}
    for node, ids in now_ids.items():
        thread, before = last.get(node, (None, None))
        if thread == routes[node][0] and before != ids:
            diag.write("unread_snapshot_changed", round=round_id, thread=routes[node][0], node=node,
                       unread_before=len(before), unread_after=len(ids),
                       high_before=max(before, default=0), high_after=max(ids, default=0))
            gone.update({d: node for d in before - ids})
    states = _states(bcn, gone) if gone else {}
    for did in sorted(gone):
        if states.get(did) in SETTLED_STATES:
            diag.write("read", round=round_id, thread=routes[gone[did]][0], node=gone[did], delivery_id=did,
                       state=states[did], observed_at=time.time())
    last.clear()
    last.update({node: (routes[node][0], ids) for node, ids in now_ids.items()})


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


def run_round(mode, senders, log=print, open_client=AppServerClient, receipt_db=None, diag=None):
    """Takes the doorbell mode, a node -> unread senders function, a logger and an optional DiagLog; returns
    (codex nodes, outcomes).

    Raises when the bus or the route table cannot be read; nothing is acted on then.
    """
    diag = diag or diag_for(diag_path(), log)
    round_id = next(_ROUNDS)
    with closing(doorbell_poll.tabus_ro()) as bcn:
        routes = codex_routes(bcn, log)
        try:
            observe_unread(bcn, routes, diag, round_id)
        except sqlite3.Error:
            diag.write("unread_snapshot_failed", round=round_id)
        except Exception as e:
            diag.failed(e)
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
                            legacy_receipts(db), record=record, log=log, diag=diag, round_id=round_id)
        outcomes = rec.run()
        codex_diag.save_health(db, diag)
        return set(routes), outcomes
