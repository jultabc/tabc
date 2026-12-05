"""tabm: management command names, reusing the existing signed request handlers.

This command split is not an authorization boundary. Key recovery alone is
local-only; disable/enable/purge retain the daemon's existing authorization.
"""

from argparse import Namespace

from . import cli

CODEX_STATUS_EVENTS = 5
CODEX_DIAG_LIMIT = 50


def change_node(a):
    args = Namespace(node=a.target, actor=a.node, by=a.by,
                     purge=a.cmd == "purge", yes=getattr(a, "yes", False))
    if a.cmd == "enable":
        cli.fn_restore(args)
    else:
        cli.fn_rm(args)


def rotate_key(a):
    # Local key recovery deliberately has no HTTP equivalent.
    from .bus import cmd_rotate_key

    cmd_rotate_key(a)


def _codex_db():
    from . import codex_coalesce, codex_round, paths

    return codex_coalesce.connect(paths.state(codex_round.RECEIPT_DB_NAME))


def _utc(epoch):
    """Takes epoch seconds; returns them as a UTC ISO 8601 string."""
    from .codex_diag import utc_iso

    return utc_iso(epoch)


def _diag_operator(command, thread, **fields):
    """Takes an operator command name, a thread and fields; writes one operator record to the diagnostic log."""
    from . import codex_diag, codex_round

    codex_diag.DiagLog(codex_round.diag_path()).write("operator", command=command, thread=thread, **fields)


def codex_retry(a):
    """Forgets the last refusal of a thread this home owns, so the next round sends again."""
    from . import codex_coalesce as cc, paths

    db = _codex_db()
    try:
        at = cc.clear_refusal(db, a.thread, cc.owner_dir(), paths.home())
    except ValueError as e:
        raise SystemExit(f"refused: {e}")
    finally:
        db.close()
    _diag_operator("codex-retry", a.thread)
    print(f"{a.thread}: refusal from {_utc(at)} cleared; the next round sends again")


def _count(text):
    """Takes command-line text; returns it as an int of 0 or more, or raises argparse.ArgumentTypeError."""
    import argparse

    try:
        n = int(text)
    except ValueError:
        n = -1
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be a whole number 0 or more, got {text!r}")
    return n


def codex_status(a):
    """Prints the diagnostic log health, then every codex-queue thread this home tracks: phase, owner, last note,
    refusal time and latest events."""
    from . import codex_coalesce as cc, codex_diag, codex_round

    db = _codex_db()
    try:
        failures, last = codex_diag.load_health(db)
        print(f"diag={codex_round.diag_path()}  failures={'?' if failures is None else failures}"
              f"  last_failure={_utc(last) if last else '-'}")
        rows = db.execute("SELECT thread_id, phase, held_item_seq, noted, refused_at FROM codex_threads"
                          " ORDER BY thread_id").fetchall()
        if not rows:
            print("no codex-queue threads")
        for r in rows:
            refused = _utc(r["refused_at"]) if r["refused_at"] is not None else "-"
            print(f"{r['thread_id']}  {r['phase']:<13} item={r['held_item_seq'] or '-'}"
                  f"  owner={cc.owner_of(r['thread_id'], cc.owner_dir()) or '-'}  note={r['noted'] or '-'}"
                  f"  refused={refused}")
            events = db.execute("SELECT kind, detail, at FROM codex_thread_events WHERE thread_id=?"
                                " ORDER BY id DESC LIMIT ?", (r["thread_id"], a.events)).fetchall()
            for e in events:
                print(f"    {_utc(e['at'])}  {e['kind']}  {e['detail'] or ''}".rstrip())
    finally:
        db.close()


def codex_diag_show(a):
    """Prints diagnostic log records, oldest first: all, or one thread's, from an optional UTC start."""
    from . import codex_diag, codex_round
    from .codex_queue import thread_id as canonical_thread

    try:
        thread = canonical_thread(a.thread) if a.thread else None
        records = codex_diag.read_records(codex_round.diag_path(), thread, a.since)
    except ValueError as e:
        raise SystemExit(f"refused: {e}")
    for r in records[-a.limit:] if a.limit > 0 else records:
        rest = "  ".join(f"{k}={r[k]}" for k in sorted(r) if k not in ("at", "event", "thread"))
        print(f"{r.get('at')}  {r.get('event')}  {r.get('thread', '-')}  {rest}".rstrip())


def codex_resolve(a):
    """Re-reads the queue for a thread in UNKNOWN; holds the add when found, IDLE only with --confirm-idle."""
    from . import codex_coalesce as cc, paths
    from .codex_appserver import AppServerClient

    db = _codex_db()
    try:
        with AppServerClient() as client:
            phase = cc.resolve_unknown(db, a.thread, client, paths.home(), cc.owner_dir(),
                                       confirm_idle=a.confirm_idle)
    except ValueError as e:
        raise SystemExit(f"refused: {e}")
    finally:
        db.close()
    _diag_operator("codex-resolve", a.thread, phase_after=phase, confirm_idle=bool(a.confirm_idle))
    if phase == cc.UNKNOWN:
        print("the add was not found in the queue. Resolving to IDLE may notify the same mail twice;"
              " repeat with --confirm-idle to accept that")
    else:
        print(f"{a.thread} -> {phase}")


def codex_release(a):
    """Removes this home's owner record for an IDLE thread so another home can take it."""
    from . import codex_coalesce as cc, paths

    db = _codex_db()
    try:
        cc.release_owner(db, a.thread, cc.owner_dir(), paths.home())
    except ValueError as e:
        raise SystemExit(f"refused: {e}")
    finally:
        db.close()
    _diag_operator("codex-release", a.thread)
    print(f"{a.thread} released")


def codex_take(a):
    """Makes this home the owner of a thread whose owner home no longer exists (--yes after the warning)."""
    from . import codex_coalesce as cc, paths

    try:
        old = cc.take_orphan(a.thread, cc.owner_dir(), paths.home(), confirmed=a.yes)
    except ValueError as e:
        raise SystemExit(f"refused: {e}")
    _diag_operator("codex-take", a.thread)
    print(f"{a.thread} owner: {old or '-'} -> {paths.home()}")


def commands():
    specs = {
        "config": (cli.fn_config, "read or set the local owner email", [
            (("--email",), dict(default=None)),
        ]),
        "list": (cli.fn_who, "list active nodes and pending counts", [
            (("--node",), dict(required=True, help="acting node")),
        ]),
        "rotate-key": (rotate_key, "local-only public key recovery; not a remote request", [
            (("node",), dict(help="target node")),
            (("pubkey",), dict(help="replacement public key")),
            (("--by",), dict(required=True, help="operator recorded in the audit")),
        ]),
    }
    thread = (("thread",), dict(help="Codex thread id"))
    specs["codex-status"] = (codex_status, "list codex-queue threads tracked by this home", [
        (("--events",), dict(type=_count, default=CODEX_STATUS_EVENTS, help="latest events shown per thread"))])
    specs["codex-diag"] = (codex_diag_show, "print the codex-queue diagnostic log, oldest first", [
        (("--thread",), dict(default=None, help="only this Codex thread id")),
        (("--since",), dict(default=None, help="UTC start such as 2026-12-03T01:00 or 2026-12-03T01:00:05.250Z")),
        (("--limit",), dict(type=_count, default=CODEX_DIAG_LIMIT, help="last N records; 0 prints all"))])
    specs["codex-resolve"] = (codex_resolve, "re-read the queue for a thread in UNKNOWN", [
        thread, (("--confirm-idle",), dict(action="store_true", help="accept IDLE when the add is not found"))])
    specs["codex-retry"] = (codex_retry, "forget a refused add, update or delete so the next round sends again",
                            [thread])
    specs["codex-release"] = (codex_release, "release this home's ownership of an IDLE thread", [thread])
    specs["codex-take"] = (codex_take, "take a thread whose owner home no longer exists", [
        thread, (("--yes",), dict(action="store_true", help="confirm after the warning"))])
    for action, description in (
        ("disable", "disable a node, retaining its history"),
        ("enable", "enable a previously disabled node"),
        ("purge", "permanently delete a node only if it has no history"),
    ):
        args = [
            (("--node",), dict(required=True, help="acting node signing this request")),
            (("--target",), dict(required=True, help="node being changed")),
            (("--by",), dict(default=None, help="audit label, not authentication")),
        ]
        if action != "enable":
            args.append((("--yes",), dict(action="store_true", help="confirm the operation")))
        specs[action] = (change_node, description, args)
    return specs


def build_parser():
    return cli.build_parser(prog="tabm", commands=commands())


def main():
    args = build_parser().parse_args()
    commands()[args.cmd][0](args)


if __name__ == "__main__":
    main()
