#!/usr/bin/env python3
"""tabc — the client for the tabus bus. Standard library only, a single file.

tabus is the bus; tabc is what you type. The trailing d in tabd follows
ssh/sshd: tabc is the client you run, tabd is the daemon that stays up.
The older name bcn survives as a compatibility alias for now.

🔴 This is a pull design. There is no code here that puts anything into someone
else\'s terminal.

Commands, help text, and arguments are all generated from one table, so they
cannot drift apart.

Arrival and reading are different layers:
  pull, title   show subjects only. Nothing changes state.
  open          opening a body records arrival
  ack READ      a person marks this after actually seeing it in a turn

The register command registers a node without changing the terminal title.
Process identity comes only from an explicit --node or
--sender, or from TABC_NODE; no shared on-disk default is trusted.

Exit codes (each command follows this table):
  0   done
  1   the request failed or was refused (connection, server error, a refused send or ack)
  2   refused to start: missing or invalid input or node identity, a usage error (argparse),
      a daemon older than the command needs, or HTTP 400 / 401 / 403; repeating gives the same
  3   send --check: the send would be refused
  send: a refused --letter-file, --file or --plain letter, or a clash of those options, exits 1
  file get: 0 copied, 1 not copied (reason on one line), 2 no usable folder setting or output folder
  130  wait: interrupted (Ctrl-C) while waiting
"""

import argparse
import datetime
import json
import os
import stat

from . import letter, letter_file, letter_send, letter_view
from . import paths, reply_link, route_capture, wake, wake_marker
from .states import INJECTED, OPENED_STATES, READ, SETTLED_STATES
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# 🔴 nodekey is imported lazily so local-only commands such as --help do not load
#    cryptography. Every HTTP request is still signed inside call().

# Where tabd is: TABC_BUS_URL, then config.json, then the default (paths.bus_url).
# 🔴 A broken config.json does not stop --help or local-only commands; it stops the
#    first command that needs tabd, with the file and key named.
try:
    BASE, _CONFIG_ERROR = paths.bus_url(), None
except paths.ConfigError as _e:
    BASE, _CONFIG_ERROR = None, str(_e)

# 🔴 How much of a message id the listings print. One name, because the two
#    listings must agree: a reader who learns the shape from one and pastes into
#    the other should not find a different length. Any prefix resolves, so this
#    is a readability choice, not a correctness one.
ID_PREFIX_LEN = 18
# Seconds one socket operation of an HTTP request may wait (not a limit on the whole request).
HTTP_TIMEOUT_SEC = 40
FILE_GET_TAC_LETTERS = 200  # newest letters of a tac that `file get --tac` searches for the id

def _my_node():
    """Return only the process-scoped node identity.

    A shared file cannot identify several concurrent agents on one installation.
    Commands with --node or --sender bypass this helper; commands without an
    acting-node option require TABC_NODE."""
    n = os.environ.get("TABC_NODE")
    return n.strip() if n else ""


def _require_acting_node(node=None):
    """Resolve one request identity without consulting shared on-disk state."""
    if node is not None:
        acting = str(node).strip()
        if not acting:
            print("node identity required — explicit --node/--sender was empty")
            sys.exit(2)
    else:
        acting = _my_node()
    if not acting:
        print(
            "node identity required — set TABC_NODE, or use an acting-node "
            "option on commands that provide one"
        )
        sys.exit(2)
    return acting


# ── server endpoints paired with client commands, verified by path ──
MAPPING = {
    # cmd      server_path   note
    "register": "/register",
    "beat": "/beat",
    "send": "/send",
    "send_check": "/send_check",
    "status": "/status",
    "thread": "/thread",
    "who": "/who",
    "snooze": "/snooze",
    "pull": "/pull",
    "mailbox": "/mailbox",
    "open": "/reopen",
    "ack": "/ack",
    "rm": "/remove",
    "restore": "/restore",
    "attach": "/pull",
    "tacs": "/tacs",
    "tac_messages": "/tac_messages",
    "tac_create": "/tac_create",
    "tac_add": "/tac_add",
    "tac_remove": "/tac_remove",
    "tac_close": "/tac_close",
    "tac_link": "/tac_link",
    "tac_rename": "/tac_rename",
    "tac_check": "/tac_check",
    "tac_lookup": "/tac_lookup",
    # name uses only the register endpoint; setting the session title is local
}


def call(method: str, path: str, payload=None, node=None):
    if BASE is None:
        print(f"config error: {_CONFIG_ERROR}", file=sys.stderr)
        sys.exit(1)
    req = urllib.request.Request(BASE + path, method=method)
    # 🔴 Authenticate every request — read and write — by node-key signature. There
    #    is no shared bus token any more: a secret everyone holds proves only that
    #    you are one of us, never which node you are, and a leak hands it to anyone.
    #    A signature proves the acting node and transmits no secret. The acting node
    #    is the one the caller names, else this client's configured node.
    body = ""
    data = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False)
        data = body.encode("utf-8")
        req.add_header("Content-Type", "application/json; charset=utf-8")
    acting = _require_acting_node(node)
    nk = _nodekey()
    # 🔴 ts binds the request to a moment, so a captured signed request cannot be
    #    replayed later — the server rejects a ts outside its window.
    ts = str(int(time.time()))
    sig = nk.b58encode(
        nk.sign(
            nk.canonical_request(acting, method, path, body, ts),
            _node_key_path(nk, acting),
        )
    )
    req.add_header("X-Node", acting)
    req.add_header("X-Node-Ts", ts)
    req.add_header("X-Node-Sig", sig)
    try:
        with urllib.request.urlopen(req, data=data, timeout=HTTP_TIMEOUT_SEC) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")
        except ValueError:
            return e.code, {}


# ── command implementations ─────────────────────────────────


def _capture_route():
    """Accept only a target matching this process chain's controlling terminal."""
    return route_capture.inspect_route()


def _host_id():
    """A stable identifier for this installation. A routing key, not hardware identity.

    A UUID generated once into a local file, atomically. Independent of the OS, with
    no second spelling and nothing affected by MAC randomization.

    🔴 This proves nothing about identity. A shared token was already shown not to
       protect the sender field, and treating this as authentication would add a
       second field that looks like identity and is not.
       Its only job: the doorbell answers NOT_MINE for a route belonging to another
       installation, instead of trying to reach it and reporting it dead.

    Deleting the file or reinstalling changes the id, which makes old routes
    NOT_MINE — they stop ringing until re-registered. The failure direction is safe.
    """
    path = paths.state("host_id")
    try:
        with open(path, encoding="utf-8") as f:
            hid = f.read().strip()
        if hid:
            return hid
    except OSError:
        pass
    hid = str(uuid.uuid4())
    try:  # Atomic create. Under a concurrent register, one wins and the other
        # reads the winner's value.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(hid)
        return hid
    except FileExistsError:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()


def _user_email():
    """The human owner's email, in the style of git's user.email, from a local file.

    🔴 An identifier, not authentication. Absent, it is None and simply not sent
    with the registration."""
    path = paths.state("user_email")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _audit_actor(by, node, email):
    """Who to record as the actor of an audited mutation — self-reported.

    🔴 Explicit --by wins; else the acting session's node (--node); else the
    owner email; else "unknown". Recording the node keeps the device/session
    identity (layer 1/2) in the audit trace instead of laundering it into the
    owner email (layer 3) — those answer different questions (who acted vs who
    owns the node). Still self-reported: a signature or token would make it
    verifiable, this only stops the acting node from being lost."""
    return by or node or email or "unknown"


def _nodekey():
    """Load nodekey lazily so local-only CLI actions can run without crypto.

    Every HTTP request calls this because every request is signed. Package installs
    include cryptography; this message mainly helps direct source execution."""
    try:
        from . import nodekey

        return nodekey
    except ImportError:
        print("tabc HTTP commands need 'cryptography': pip install cryptography")
        sys.exit(1)


def _node_key_path(nk, node):
    """Return a safe per-node key path as a clean CLI usage boundary."""
    try:
        return nk.key_path(node)
    except ValueError as exc:
        print(f"invalid node identity — {exc}")
        sys.exit(2)


def fn_config(a):
    """Read or set the owner email, in the style of git's user.email.

    With --email it sets; without, it shows the current value.
    🔴 Registering an identifier, not authenticating one."""
    path = paths.state("user_email")
    if a.email:
        e = a.email.strip()
        if "@" not in e or "." not in e.rsplit("@", 1)[-1]:
            print(f"not an email address: {e}")
            sys.exit(1)
        with open(path, "w", encoding="utf-8") as f:
            f.write(e)
        print(f"email set: {e}")
    else:
        cur = _user_email()
        print(
            f"email: {cur}"
            if cur
            else "no email set — use: tabm config --email you@example.com"
        )


# What register prints when this command captured no terminal route; {node} is the
# registered node id, which the server accepts only as letters, digits, "-" and "_".
# It is joined to --node with "=" so that a name starting with "-" stays a value.
NO_ROUTE_GUIDANCE = (
    "  this command captured no terminal route. In a desktop app that is expected:\n"
    "  `tabc wait --node={node}` waits for new mail, `tabc read --node={node}` opens it,\n"
    "  or use the Claude Code plugin. In iTerm or tmux, check this node's route before\n"
    "  relying on notifications."
)


def fn_register(a):
    node = _require_acting_node(a.node)
    a.kind = a.kind.casefold()
    payload = {"node": node, "kind": a.kind}
    take_route = bool(getattr(a, "take_route", False))
    setting = getattr(a, "auto_enter", None)
    auto_enter = setting == "on"
    if getattr(a, "codex_queue", False) and take_route:
        print("--codex-queue does not support --take-route")
        sys.exit(2)
    if getattr(a, "codex_queue", False) and getattr(a, "program", None) is not None:
        print("--codex-queue and --program cannot be used together")
        sys.exit(2)
    if setting is not None:
        payload["auto_enter"] = auto_enter
    if getattr(a, "program", None) is not None and take_route:
        print("--program and --take-route cannot be used together")
        sys.exit(2)
    if getattr(a, "program", None) is not None and auto_enter:
        print("--program and --auto-enter on cannot be used together")
        sys.exit(2)
    release = bool(getattr(a, "release_terminal_route", False))
    if release and (
        setting is not None
        or take_route
        or getattr(a, "codex_queue", False)
        or getattr(a, "program", None) is not None
    ):
        print(
            "--release-terminal-route cannot be combined with --auto-enter, --take-route, "
            "--codex-queue, or --program; registration not sent"
        )
        sys.exit(2)
    email = _user_email()
    if email:
        payload["email"] = email
    # 🔴 Register this node's public key, generating one at 0600 if absent.
    #    First set wins — the server never quietly replaces an existing key.
    #    One key file per node keeps signatures distinct. The local OS account
    #    still owns every key under the same TABC_HOME.
    nk = _nodekey()
    payload["pubkey"] = nk.public_key_b58(_node_key_path(nk, node))
    # 🔴 A program node claims no terminal route, structurally. Typing the command
    #    in a terminal does not bind it to that tab — the flag guarantees it, rather
    #    than a procedure telling people where to type.
    #    Program nodes are send-only event sources. An address-based receiver is
    #    not implemented, and incoming envelopes are refused by the server.
    prog = getattr(a, "program", None)
    if prog is not None:
        if prog:
            print(
                "  ⚠ the address form of --program is not implemented yet; registering as send-only."
            )
        # 🔴 Tell the server this is a program node: no route, and reclaim any tab
        #    route it still holds.
        payload["program"] = True
        adapter, target = None, None
    else:
        captured = _capture_route()
        adapter, target = captured
        # Codex shared-daemon commands have a thread identity, not a TTY owner.
        # Automatic queue selection still requires explicit submission consent.
        force_queue = getattr(a, "codex_queue", False)
        if force_queue or (a.kind == "codex" and auto_enter):
            if a.kind != "codex" or setting != "on":
                print("--codex-queue requires --kind codex --auto-enter on")
                sys.exit(2)
            from .codex_queue import CODEX_QUEUE_ADAPTER, capture_current_thread
            queue_target = capture_current_thread()
            if queue_target is None and force_queue:
                print("cannot verify the current Codex managed-daemon thread; registration not sent")
                sys.exit(2)
            if queue_target is not None:
                if take_route:
                    print("Codex queue delivery does not support --take-route; registration not sent")
                    sys.exit(2)
                adapter, target = CODEX_QUEUE_ADAPTER, queue_target
        # A failed local capture cannot invalidate a previously stored route.
        # Do not send legacy auto-revocation fields, even to an older daemon.
        if not getattr(captured, "rejected", False) and take_route:
            payload["take_route"] = True
    if release and adapter:
        print(
            "--release-terminal-route refused: this process has its own route "
            f"({adapter}). Register without the flag here; registration not sent."
        )
        sys.exit(2)
    if release:
        payload["release_terminal_route"] = True
        payload["release_host_id"] = _host_id()
    if adapter:
        payload["adapter"] = adapter
        payload["target"] = target
        payload["route_verified"] = True
        payload["host_id"] = (
            _host_id()
        )  # which installation owns this route, so others answer NOT_MINE
    elif auto_enter:
        print("--auto-enter on refused: this command could not verify its connection "
              "to the iTerm tab or tmux pane. Registration was not sent; existing routes are unchanged.")
        sys.exit(2)
    # Registration must be signed by the node being registered. TABC_NODE may name
    # another active agent, so the explicit bootstrap identity always wins here.
    code, r = call("POST", MAPPING["register"], payload, node=node)
    msg = r.get("msg") or r.get("error") or r
    # 🔴 Check both axes before printing route/receive guidance. Otherwise a rejected
    #    registration reads like partial success followed by usable receive advice.
    if code != 200 or not r.get("ok"):
        print(msg)
        sys.exit(1)
    if release and not isinstance(r.get("released_routes"), list):
        print(msg)
        print(
            "tabd did not confirm the terminal route release; it may be older than this client. "
            "Whether the route was released is unknown; inspect it before relying on notifications."
        )
        sys.exit(1)
    if setting is None and r.get("auto_enter_policy") != "preserve-same-route":
        print("tabd did not confirm setting preservation; inspect the route before relying on automatic Enter")
        sys.exit(1)
    if (
        "auto_enter" in payload
        and r.get("auto_enter") is not auto_enter
    ):
        expected_auto_enter = "on" if auto_enter else "off"
        print(
            f"  ⚠ tabd did not confirm auto_enter={expected_auto_enter}. Restart tabd and "
            "register again; the automatic Enter setting is unknown."
        )
        sys.exit(1)
    print(msg)
    if prog is None and getattr(captured, "rejected", False) and take_route:
        print("  takeover was not attempted — this process could not prove the terminal route.")
    if not adapter and prog is not None:
        print(
            "  program node — send-only event source. Incoming mail is refused."
        )
    elif not adapter and r.get("route_active") is True:
        proof = "verified" if r.get("route_provenance_verified") is True else "unverified"
        print(f"  existing {proof} tab route remains active; this process did not replace it.")
    elif not adapter:
        print(NO_ROUTE_GUIDANCE.format(node=node))
    elif "route=" not in str(msg):
        # 🔴 An adapter was sent and the response carries no route: the server
        #    refused to create one, and the reason is in the message above.
        #    A local check on the adapter cannot see this. Only the response reveals
        #    a server-side refusal, and missing it means a silent non-delivery.
        print(
            "  ⚠ no route created — the server refused it; see the message above."
        )


def fn_beat(a):
    code, r = call("POST", MAPPING["beat"], {"node": a.node}, node=a.node)
    print(r.get("msg") or r)
    if code != 200 or not r.get(
        "ok"
    ):  # 🔴 both axes, so 200-with-ok-false cannot read as success
        sys.exit(1)


def _recipients(to_values):
    """Flatten the recipient values and deduplicate them, preserving order.

    --to accepts both repetition and a comma-separated list. A repeated flag once
    kept only the last value, silently: 75% of one day's messages reached a single
    recipient. Both forms are normalized here, in one place."""
    out = []
    for chunk in to_values or []:
        for one in chunk.split(","):
            one = one.strip()
            if one and one not in out:
                out.append(one)
    return out


def _delivery_report(info, requested):
    """Turn the server's send response into confirmation lines. A pure function.

    🔴 A missing or unexpected shape produces an explicit "cannot confirm" marker
       rather than passing quietly. This echo is a safety device: if the server
       changes its response and the field disappears, that disappearance has to be
       visible.

    - a mapping with recipients: what was stored, plus a warning for anything
      requested that was not
    - a string: a server message, such as an idempotent resend
    - anything else: the cannot-confirm marker"""
    if isinstance(info, dict) and "recipients" in info:
        delivered = info["recipients"]
        lines = [f"stored for: {', '.join(delivered)} ({len(delivered)})"]
        dropped = [x for x in requested if x not in delivered]
        if dropped:
            lines.append(
                f"⚠ not delivered, unregistered: {', '.join(dropped)} — check registration and resend"
            )
        return lines
    if isinstance(info, str):
        return [f"({info})"]
    return ["⚠ cannot confirm delivery — the response carried no recipients"]


def _refusal_line(r):
    """One line for a coded send refusal: the code, then the size against the limit
    when the refusal carries one. A pure function."""
    details = r.get("details") if isinstance(r.get("details"), dict) else {}
    if "bytes" in details and "limit" in details:
        return f"code {r['code']} · {details.get('field', 'request')} {details['bytes']}/{details['limit']} bytes"
    return f"code {r['code']}"


def _candidate_lines(r):
    """The ids an ambiguous --re prefix matched, so the next try can be exact."""
    details = r.get("details") if isinstance(r.get("details"), dict) else {}
    if r.get("code") != "REPLY_TARGET_AMBIGUOUS":
        return []
    lines = [f"candidate {c}" for c in details.get("candidates") or []]
    if details.get("more"):
        lines.append(f"and {details['more']} more")
    return lines


def _reply_line(parent):
    """One header line above a reply: the parent's short id and subject, or the
    short id alone when this node cannot see the parent."""
    if not isinstance(parent, dict) or not parent.get("id"):
        return None
    short = parent["id"][:ID_PREFIX_LEN]
    return f"re      {short} {parent['subject']}" if parent.get("subject") else f"re      {short}"


def fn_send(a):
    # 🔴 --id lets a caller retry without storing twice. The daemon treats the same id
    #    with the same envelope as a resend and the same id with a changed envelope as
    #    a conflict, so the caller keeps the id and the whole envelope from before the
    #    first attempt. The daemon does not compare the sending mode itself (tac or
    #    broadcast), only the resolved recipients, so the caller keeps that fixed too.
    #    Full UUIDs only, written in canonical form, so that one id typed two ways
    #    cannot become two messages. Checked first, before the tac lookup or any
    #    other request.
    mid = str(uuid.uuid4())
    if getattr(a, "id", None) is not None:
        try:
            mid = str(uuid.UUID(a.id))
        except ValueError:
            print("failed: --id must be a full message UUID")
            sys.exit(1)
    body = a.body
    if a.body_file:
        body = open(a.body_file, encoding="utf-8").read()
    try:
        body = letter_send.choose_body(
            body,
            getattr(a, "file", None) or (),
            getattr(a, "letter_file", None),
            getattr(a, "plain", False),
        )
    except letter_send.SendBodyError as e:
        print(f"failed: {letter_view.line(e)}")
        sys.exit(1)
    if getattr(a, "check", False):
        return _send_check(a, mid, body)
    group = getattr(a, "tac", None)
    if group:
        group = _designate_tac(group, a.sender)
    bcast = getattr(a, "broadcast", False)
    requested = _recipients(a.to)
    # 🔴 Recipients come from --to, --tac, or --broadcast. With none of the three
    #    this refuses, rather than quietly sending to nobody.
    if not requested and not group and not bcast:
        print("a recipient is required — --to <node>, --tac <tac>, or --broadcast")
        sys.exit(1)
    # 🔴 The client chooses the message_id so it stays stable across a fan-out. The
    #    send is authenticated by the request signature (call() signs every request),
    #    and the daemon requires `from` to equal the acting node, so no message-level
    #    signature is sent — a forged sender cannot get past the request auth.
    payload = {
        "from": a.sender,
        "to": requested,
        "subject": a.subject,
        "body": body,
        "priority": a.priority,
        "message_id": mid,
    }
    if getattr(a, "re", None) is not None:
        payload["reply_to"] = a.re
    if group:
        payload["tac"] = group
    if bcast:
        payload["broadcast"] = (
            True  # an announcement to every non-program, non-removed node other than the sender; rings through SHADOW, but a snoozed node stays silent
        )
    code, r = call("POST", MAPPING["send"], payload, node=a.sender)
    if code != 200:
        # 🔴 The first line stays `failed: <sentence>`; scripts match on it. The code,
        #    when the daemon sends one, goes on its own line below.
        print("failed:", r.get("error"))
        if r.get("code"):
            print(f"  {_refusal_line(r)}")
        for line in _candidate_lines(r):
            print(f"  {line}")
        sys.exit(1)
    print(f"stored id={r['id']}")
    # 🔴 Print what the server actually stored, read back from its response, not
    #    what was requested. Showing the request would let "asked for" pass as
    #    "delivered to".
    for line in _delivery_report(r.get("info"), requested):
        print(f"  {line}")
    for rid, n in (r.get("pending") or {}).items():
        print(f"  {rid}: {n} pending")


def _send_check_lines(r):
    """Lines for a /send_check answer. A pure function."""
    if r.get("would_send"):
        return [
            "not blocked as of " + str(r.get("checked_at", "now"))
            + " — recipients: " + ", ".join(r.get("recipients") or []),
            "  checked at that moment only; the send itself can still be refused",
        ]
    lines = ["would be refused: " + str(r.get("error"))]
    if r.get("code"):
        lines.append(f"  {_refusal_line(r)}")
    details = r.get("details") if isinstance(r.get("details"), dict) else {}
    for m in details.get("messages") or []:
        lines.append(
            f"  {str(m.get('id', ''))[:ID_PREFIX_LEN]}  from {m.get('from')}  {m.get('subject')}"
        )
    if details.get("more"):
        lines.append(f"  … {details['more']} more")
    if details.get("messages"):
        lines.append("  open them with: tabc open --node <you> --id <id>, then send")
    return lines


def _send_check(a, mid, body):
    """--check: ask the daemon whether this exact send would go through. Sends nothing.

    Exit codes (the meanings in the module docstring; 3 is this command's own):
      0  not blocked at the moment of the check
      1  the check failed while running (connection, server error, tac lookup); retry may work
      2  refused: this daemon has no /send_check, no such tac, or HTTP 400 / 401 / 403; retrying gives the same
      3  the send would be refused (UNREAD_BLOCKED or another refusal)
    🔴 A failed check is never reported as "not blocked". A daemon without
       /send_check answers 404 and has stored nothing, because the check never
       travels on /send, where an older daemon would drop the flag and send.
    """
    try:
        group = getattr(a, "tac", None)
        if group:
            group = _designate_tac(group, a.sender)
        requested = _recipients(a.to)
        if not requested and not group and not getattr(a, "broadcast", False):
            print("check failed: a recipient is required — --to <node>, --tac <tac>, or --broadcast")
            sys.exit(2)
        payload = {
            "from": a.sender,
            "to": requested,
            "subject": a.subject,
            "body": body,
            "priority": a.priority,
            "message_id": mid,
        }
        if getattr(a, "re", None) is not None:
            payload["reply_to"] = a.re
        if group:
            payload["tac"] = group
        if getattr(a, "broadcast", False):
            payload["broadcast"] = True
        code, r = call("POST", MAPPING["send_check"], payload, node=a.sender)
    except (urllib.error.URLError, OSError, ValueError) as e:
        # _designate_tac exits by itself: 2 for no such tac, 1 for a failed lookup,
        # which are already the meanings above.
        print(f"check failed: {type(e).__name__}: {e}")
        sys.exit(1)
    if code == 404 and r.get("error") == "not found":
        print("check failed: this tabd has no /send_check (older than 0.2.5); nothing was sent")
        sys.exit(2)
    if code in (400, 401, 403):
        # A refused request repeats the same way: wrong node, bad signature, bad input.
        print(f"check failed: HTTP {code}: {r.get('error') or r}")
        sys.exit(2)
    if code != 200 or "would_send" not in r:
        print(f"check failed: HTTP {code}: {r.get('error') or r}")
        sys.exit(1)
    for line in _send_check_lines(r):
        print(line)
    sys.exit(0 if r["would_send"] else 3)


def _status_lines(r):
    """Lines for a /status answer. A pure function."""
    bs = r.get("by_state") or {}
    bk = r.get("by_kind") or {}
    unopened = wake.unopened(bs)
    opened = bs.get(INJECTED, 0)
    lines = [
        f"inbox {r.get('node')} as of {r.get('checked_at')}",
        f"  unread {r.get('unread', 0)}: not opened {unopened} · opened, not marked READ {opened}",
        f"  by kind: dm {bk.get('dm', 0)} · tac {bk.get('tac', 0)} · broadcast {bk.get('broadcast', 0)}",
    ]
    old = r.get("oldest") or {}
    for key, label in (("unopened", "oldest not opened"), ("opened_not_read", "oldest opened, not READ")):
        m = old.get(key)
        if m:
            where = f"  tac {m.get('tac_name') or m.get('tac')}" if m.get("tac") else ""
            lines.append(
                f"  {label}: {m.get('accepted_at')}  from {m.get('from')}  {m.get('subject')}"
                f"  id={str(m.get('id', ''))[:ID_PREFIX_LEN]}{where}"
            )
    blk = r.get("blocking") or {}
    targets = [f"dm to {d['node']} ({d['unread']})" for d in blk.get("dm") or []]
    open_tacs = [t for t in blk.get("tac") or [] if not t.get("closed")]
    closed_tacs = [t for t in blk.get("tac") or [] if t.get("closed")]
    targets += [f"tac {t.get('name') or t['tac']} ({t['unread']})" for t in open_tacs]
    if targets:
        lines.append("  a send is refused until these are opened: " + " · ".join(targets))
    else:
        lines.append("  no send is blocked by unread mail")
    if closed_tacs:
        lines.append(
            "  unread in closed tacs (a closed tac refuses sends anyway): "
            + " · ".join(f"{t.get('name') or t['tac']} ({t['unread']})" for t in closed_tacs)
        )
    if bk.get("broadcast"):
        lines.append("  broadcasts never block a send")
    if r.get("program"):
        lines.append("  program node: DMs never block its sends")
    if old.get("unopened"):
        lines.append("  open with: tabc open --node <you> --id <id>")
    lines.append("  as of that moment only; mail can arrive or be opened right after")
    return lines


def _status_query(node, lean=False):
    """Node -> ("ok", answer, unopened) | ("refused", reason, None) | ("failed", reason, None) for one /status query (tabc status and tabc wait).
    With lean=True the query asks tabd for the wake marker value too.
    Reasons are fixed words and the HTTP code: nothing from the answer body is passed on."""
    try:
        code, r = call("GET", f"{MAPPING['status']}?node={node}" + (f"&{wake_marker.LEAN_QUERY}" if lean else ""), node=node)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return "failed", f"no answer ({type(e).__name__})", None
    if not isinstance(r, dict):
        r = None
    if code == 404 and r is not None and r.get("error") == "not found":
        return "refused", "this tabd has no /status (older than 0.2.5)", None
    if code in (400, 401, 403):
        return "refused", f"HTTP {code}", None
    if code != 200:
        return "failed", f"HTTP {code}", None
    u = wake.unopened_count(r)
    if u is None:
        return "failed", "malformed /status answer", None
    return "ok", r, u


def _status_lean_json(node):
    """Takes a node; prints one JSON line {status, marker, boot, seq, unread} (or {status, reason}) from a signed /status?lean=1 query and returns the exit code (0 ok, 1 failed, 2 refused or no lean field)."""
    kind, r, _ = _status_query(node, lean=True)
    if kind != "ok":
        print(json.dumps({"status": kind, "reason": r}))
        return 2 if kind == "refused" else 1
    fields = wake_marker.lean_fields(r)
    port = wake_marker.port_of_url(BASE)
    if fields is None or port is None:
        print(json.dumps({"status": "refused", "reason": "no lean field" if fields is None else "no port in the daemon URL"}))
        return 2
    boot, seq, unread = fields
    print(json.dumps({"status": "ok", "marker": wake_marker.marker_path(paths.home(), port, node), "boot": boot, "seq": seq, "unread": unread}))
    return 0


def fn_status(a):
    """Read-only view of this node's mailbox. Opens nothing, marks nothing.

    Exit codes (the meanings in the module docstring):
      0  read the status (whatever the unread count)
      1  the query failed while running (connection, server error, malformed answer); retry may work
      2  refused: this daemon has no /status (older than 0.2.5), or HTTP 400 / 401 / 403
    🔴 A failed query is never shown as zero unread.
    """
    node = _require_acting_node(getattr(a, "node", None))
    if getattr(a, "lean", False):
        sys.exit(_status_lean_json(node))
    kind, r, _ = _status_query(node)
    if kind == "refused":
        print(f"status failed: {r} — do not assume the inbox is clear")
        sys.exit(2)
    if kind == "failed":
        print(f"status failed: {r} — do not assume the inbox is clear")
        sys.exit(1)
    for line in _status_lines(r):
        print(line)


THREAD_CLI_LIMIT = reply_link.THREAD_PAGE_DEFAULT  # the server page size and limits live in reply_link



def _stopped_line(detail):
    """A reason -> the line printed when wait stops with exit 1."""
    return f"wait stopped: {detail} — do not assume the inbox is clear"


def _deadline_line():
    """Returns the line printed when the stale hand-back gets no full answer within LEAN_EXIT_DEADLINE_SEC."""
    return _stopped_line(f"tabd gave no full answer within {wake_marker.LEAN_EXIT_DEADLINE_SEC} s")


def _lean_wait_allowed(a):
    """Parsed wait options -> True when the default options are in use and the shell wait can start here."""
    return (
        not a.follow
        and a.every == wake.EVERY_DEFAULT
        and a.max_failures == wake.FAILURES_DEFAULT
        and wake_marker.shell_available()
    )


def _marker_ready(marker, boot, seq):
    """Marker path, boot and seq from /status -> True when the file is a plain file holding a current line of that boot at that seq or later."""
    try:
        if not stat.S_ISREG(os.lstat(marker).st_mode):
            return False
        with open(marker, encoding="utf-8") as fh:
            parsed = wake_marker.parse_marker(fh.read())
    except (OSError, ValueError):
        return False
    return parsed is not None and parsed[0] == boot and parsed[1] >= seq


def _exec_lean_wait(node, boot, seq, base):
    """Node, boot, seq and base from one /status answer -> replaces this process with the shell wait (same PID); returns only when the shell wait cannot start."""
    port = wake_marker.port_of_url(BASE)
    if port is None:
        return
    marker = wake_marker.marker_path(paths.home(), port, node)
    if not _marker_ready(marker, boot, seq):
        return
    recheck_checks = -(-wake_marker.RECHECK_SEC // wake_marker.LEAN_CHECK_SEC)
    argv = [
        wake_marker.SHELL_PATH, wake_marker.script_path(), marker, boot, str(seq), str(base),
        str(wake_marker.LEAN_CHECK_SEC), str(wake_marker.STALE_CHECKS), str(int(recheck_checks)), wake_marker.MARKER_VERSION,
        "--", sys.executable, "-m", "tabus.cli", "wait", "--node", node,
    ]
    try:
        os.execv(wake_marker.SHELL_PATH, argv)
    except OSError:
        return


def _status_query_within(node, seconds):
    """Node and a time limit -> the _status_query answer when the whole request, body and parse finish within the limit, else None.
    The request runs in a daemon thread, so an unfinished request does not hold the process."""
    box = []

    def work():
        try:
            box.append(_status_query(node, lean=True))
        except BaseException as e:
            box.append(("failed", f"no answer ({type(e).__name__})", None))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(max(seconds, 0))
    return box[0] if box else None


def _status_before_deadline(node, every, seconds):
    """Node, retry gap and seconds left -> the first full "ok" answer within the time; exits 1 when the time runs out and 2 when refused."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        result = _status_query_within(node, left) if left > 0 else None
        if result is None:
            print(_deadline_line())
            sys.exit(1)
        kind, r, _ = result
        if kind == "refused":
            print(f"wait refused: {r}")
            sys.exit(2)
        if kind == "ok":
            return result
        left = end - time.monotonic()
        if left <= 0:
            print(_deadline_line())
            sys.exit(1)
        time.sleep(min(every, left))


def fn_wait(a):
    """Wait for new unopened mail of one node -> exit 0 with one line (or one line per rise with --follow).

    Reads only /status: opens nothing, marks nothing, records no mailbox open.
    With default options and a tabd that offers the wake marker, the process becomes the shell wait (same PID)
    and comes back to this function every RECHECK_SEC, or when the marker stops moving.
    Exit codes: 0 new mail · 1 the query failed --max-failures times in a row, or the marker stalled and tabd did not answer in time · 2 refused (usage, node identity, key, HTTP 400/401/403, a tabd without /status)."""
    node = _require_acting_node(getattr(a, "node", None))
    if not (wake.EVERY_MIN <= a.every <= wake.EVERY_MAX):
        print(f"--every must be {wake.EVERY_MIN:g} to {wake.EVERY_MAX:g} seconds")
        sys.exit(2)
    if not (wake.FAILURES_MIN <= a.max_failures <= wake.FAILURES_MAX):
        print(f"--max-failures must be {wake.FAILURES_MIN} to {wake.FAILURES_MAX}")
        sys.exit(2)
    nk = _nodekey()
    if not os.path.exists(_node_key_path(nk, node)):
        print(f"wait refused: no signing key for {node} on this installation")
        sys.exit(2)
    want_lean = _lean_wait_allowed(a)
    base, failures, reason, first = getattr(a, "resume_base", None), 0, "", None
    stale_wall = getattr(a, "stale_wall", None)
    if stale_wall is not None:
        elapsed = wake_marker.stale_elapsed(stale_wall, getattr(a, "stale_checks", 0))
        if getattr(a, "clock_unreliable", False):
            print(_stopped_line("the clock moved backwards while waiting"))
            sys.exit(1)
        if elapsed >= wake_marker.LEAN_EXIT_DEADLINE_SEC:
            print(_deadline_line())
            sys.exit(1)
    try:
        if stale_wall is not None:
            first = _status_before_deadline(node, a.every, wake_marker.LEAN_EXIT_DEADLINE_SEC - elapsed)
        while True:
            if first is not None:
                kind, r, u = first
                first = None
            elif want_lean:
                kind, r, u = _status_query(node, lean=True)
            else:
                kind, r, u = _status_query(node)
            if kind == "refused":
                print(f"wait refused: {r}")
                sys.exit(2)
            if kind == "failed":
                failures, reason = failures + 1, r
                if failures >= a.max_failures:
                    print(_stopped_line(f"/status failed {failures} times in a row ({reason})"))
                    sys.exit(1)
            else:
                failures = 0
                lean = wake_marker.lean_fields(r) if want_lean else None
                want_lean = want_lean and lean is not None
                count = lean[2] if lean else u
                if base is None:
                    woke, base = (count > 0 if a.wake_on_existing else False), count
                else:
                    woke, base = wake.decide(base, count)
                if woke:
                    print(wake.wake_line(count, r), flush=True)
                    if not a.follow:
                        sys.exit(0)
                elif lean:
                    _exec_lean_wait(node, lean[0], lean[1], base)
                    want_lean = False
            time.sleep(a.every)
    except KeyboardInterrupt:
        sys.exit(130)

def fn_thread(a):
    """One thread as this node sees it: indentation is reply depth. Read only.

    Exit codes (the meanings in the module docstring):
      0  shown
      1  the query failed while running (connection, server error); retry may work
      2  refused: this daemon has no /thread (older than 0.2.5), no such message for
         this node, an ambiguous or short id, or HTTP 400 / 401 / 403
    """
    node = _require_acting_node(getattr(a, "node", None))
    try:
        # 🔴 Quoted: an id with & or # would otherwise become another parameter.
        q = {"node": node, "id": a.id, "limit": str(getattr(a, "limit", THREAD_CLI_LIMIT))}
        if getattr(a, "after", None):
            q["after"] = a.after
        qs = urllib.parse.urlencode(q)
        code, r = call("GET", f"{MAPPING['thread']}?{qs}", node=node)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"thread failed: {type(e).__name__}: {e}")
        sys.exit(1)
    if code == 404 and r.get("error") == "not found":
        print("thread failed: this tabd has no /thread (older than 0.2.5)")
        sys.exit(2)
    if code in (400, 401, 403, 404):
        print(f"thread failed: {r.get('error') or r}")
        if r.get("code"):
            print(f"  {_refusal_line(r)}")
        for line in _candidate_lines(r):
            print(f"  {line}")
        sys.exit(2)
    if code != 200 or "messages" not in r:
        print(f"thread failed: HTTP {code}: {r.get('error') or r}")
        sys.exit(1)
    for line in _thread_lines(r["messages"]):
        print(line)
    tail = _thread_tail(r, node, a.id)
    if tail:
        print(tail)


def _thread_tail(r, node, target):
    """The line under a page that has more after it, else None. A tabd from the
    first round sends no `more`; its page is the whole thread."""
    if not r.get("more") or not r.get("next_after"):
        return None
    return (f"… more after this page ({r.get('returned')} shown here, {r.get('total')} in the thread). "
            f"next: tabc thread --node {node} --after {r['next_after']} {target}")


def _local_minute(ts, tz=None):
    """An accepted_at value (UTC, ISO 8601) as minutes in the local zone with
    its abbreviation, e.g. "2026-11-16 15:36 KST". `tz` is for tests; None
    means the zone of this machine. A value that does not parse is shown as
    its first 16 characters, as before."""
    try:
        dt = datetime.datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return (ts or "")[:16]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    dt = dt.astimezone(tz)
    return f"{dt:%Y-%m-%d %H:%M} {dt.tzname()}"


def _thread_lines(messages, tz=None):
    """A pure function: rows from /thread to printed lines. Times are shown
    in the local zone (`tz` for tests)."""
    lines = []
    for m in messages:
        pad = "  " * m.get("depth", 0)
        dest = m.get("to") or {}
        if dest.get("tac"):
            to = f"tac {dest['tac']}"
        elif dest.get("broadcast"):
            to = "broadcast"
        else:
            to = ",".join(dest.get("nodes") or []) or "-"
        if m.get("parent_hidden"):
            mark = "(re: not visible) "
        elif m.get("parent_elsewhere"):
            mark = f"(re: {m['reply_to'][:ID_PREFIX_LEN]} on another page) "
        else:
            mark = ""
        lines.append(
            f"{pad}{_local_minute(m['accepted_at'], tz)} {m['sender_id']} → {to} · "
            f"{mark}{m['subject']} · {m['id'][:ID_PREFIX_LEN]}"
        )
    return lines


def fn_who(_a):
    # 🔴 Check the code before indexing the body. This discarded the status and
    #    read r["nodes"] straight away, so a refused request — for example an
    #    unregistered node or bad signature — surfaced as KeyError: 'nodes'.
    #    Every neighbouring command prints the error and exits 1; this one alone
    #    printed a stack trace, and it is the last line of the quick start.
    code, r = call("GET", MAPPING["who"], node=getattr(_a, "node", None))
    if code != 200 or "nodes" not in r:
        print(f"failed: {r.get('error') or r}")
        sys.exit(1)
    for nd in r["nodes"]:
        line = f"{nd['node_id']:<10} {nd.get('pending', 0)} pending"
        if nd.get("mailbox_opened_at"):
            line += f" · mailbox {nd['mailbox_opened_at'][:16]}"
        print(line)


def _print_titles(msgs):
    if not msgs:
        print("nothing new")
        return 0
    print(f"[{len(msgs)}] (ids shortened — a prefix is enough for --id)")
    for i, m in enumerate(msgs, 1):
        tag = "↺" if m.get("state") == INJECTED else "●"
        print(
            f"  {i}. [{m['priority']}] {m['subject']} "
            f"(from {m['from']}, {tag}) id={m['id'][:ID_PREFIX_LEN]}"
        )
    return len(msgs)


def fn_pull(a):
    code, r = call(
        "GET",
        f"{MAPPING['pull']}?node={a.node}&limit={a.limit}&mode={a.mode}",
        node=a.node,
    )
    if code != 200:
        print("failed:", r)
        sys.exit(1)
    msgs = r["messages"]
    if not msgs:
        print("nothing new")
        return
    _print_titles(msgs)
    if a.mode == "full":
        # 🔴 The arrival layer: record INJECTED after the body actually printed.
        #    A failure to record is surfaced, not swallowed.
        failed = []
        for m in msgs:
            print(
                f"\n{'='*60}\nid      {m['id']}\nfrom    {m['from']}\n"
                f"subject {m['subject']}\n{'-'*60}\n{m['body']}\n{'-'*60}\n"
                f"{letter_view.TRAILER}\n"
            )
            c_i, r_i = call(
                "POST",
                "/ack",
                {"node": a.node, "message_id": m["id"], "state": INJECTED},
                node=a.node,
            )
            if c_i != 200 or not r_i.get("ok"):
                failed.append(m["id"])
                print(
                    f"  ⚠ could not record arrival: {str(m['id'])[:18]}… "
                    "— it may be redelivered after the lease expires"
                )
        if failed:
            print(f"[{len(failed)} arrivals could not be recorded]")


def fn_mailbox(a):
    code, r = call(
        "GET",
        f"{MAPPING['mailbox']}?node={a.node}&limit={a.limit}",
        node=a.node,
    )
    if code != 200:
        print("failed:", r)
        sys.exit(1)
    unread = r["unread"]
    if not unread:
        print("dm is empty")
        return
    # 🔴 The id is shortened, and what is printed has to work when pasted back.
    #    It used to carry a trailing "…", which made the copied text match nothing:
    #    resolve_recipient_message_id() takes a prefix, and "…" is not one. The
    #    ellipsis is gone and the shortening is stated once in the header instead,
    #    so every line stays a usable argument.
    print(f"{len(unread)} unread (ids shortened — a prefix is enough for --id):")
    for i, t in enumerate(unread, 1):
        print(
            f"  {i}. [{t['state']}] {t['subject']} "
            f"(from {t['from']}, id={t['message_id'][:ID_PREFIX_LEN]})"
        )


def fn_sent(a):
    path = f"/sent?node={a.node}&limit={a.limit}"
    if a.id:
        # Full UUIDs only: no query delimiters or ambiguous prefix resolution.
        import uuid

        try:
            message_id = str(uuid.UUID(a.id))
        except ValueError:
            print("failed: --id must be a full message UUID")
            sys.exit(1)
        path += f"&id={message_id}"
    code, r = call("GET", path, node=a.node)
    if code != 200:
        print("failed:", r)
        sys.exit(1)
    messages = r["messages"]
    if not messages:
        print("no sent messages")
    for m in messages:
        destination = f"tac {m['tac_id']}" if m.get("tac_id") else "dm"
        print(f"{m['id']} [{destination}] {m['accepted_at']} {m['subject']}")
        for d in m["deliveries"]:
            print(f"  {d['recipient_id']}: {d['state']}")
        if a.id:
            print(m["body"])
            print(letter_view.TRAILER)


def _print_body(r):
    """Prints a message body as `read` and `open` show it (a letter in its view, plain
    text unchanged, "(no body)" when empty) and returns the letter.KIND_ shown."""
    body = r.get("body")
    if not body:
        print("(no body)")
        return letter.KIND_PLAIN
    text, kind = letter_view.render(body, r.get("id", ""))
    print(text)
    return kind


def _print_close(kind, out=None):
    """Prints the divider under a body to `out` (standard output when None), and the
    trailer when the body was a letter or was written raw (kind None)."""
    print("=" * 60, file=out)
    if kind != letter.KIND_PLAIN:
        print(letter_view.TRAILER, file=out)


def _write_raw_body(body):
    """Writes the body's UTF-8 bytes to standard output exactly, with nothing added."""
    data = letter.body_bytes(body or "")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(body or "")
        return
    sys.stdout.flush()
    buffer.write(data)
    buffer.flush()


def fn_open(a):
    code, r = call(
        "POST",
        MAPPING["open"],
        {"node": a.node, "message_id": a.id},
        node=a.node,
    )
    if code != 200:
        # 409 names the state (quarantined, DEAD, opened by another reader);
        # 404 means the id matched nothing in this mailbox.
        print("failed:", r.get("error") or r)
        sys.exit(1)
    raw = getattr(a, "raw", False)
    out = sys.stderr if raw else None
    print(
        f"\n{'='*60}\nid      {r['id']}\nfrom    {r.get('sender_id') or r.get('from')}",
        file=out,
    )
    if _reply_line(r.get("reply_to")):
        print(_reply_line(r.get("reply_to")), file=out)
    print("-" * 60, file=out)
    if raw:
        _write_raw_body(r.get("body"))
        _print_close(None, out)
    else:
        _print_close(_print_body(r))
    if r.get("state") == INJECTED:
        print("(reopened — not marked read)", file=out)
    if r.get("state") in SETTLED_STATES:
        # Already read: shown again, state unchanged. Nothing to acknowledge.
        print(f"(already {r['state'].lower()} — state unchanged)", file=out)
        return
    # Record arrival: the body was opened, so this advances to INJECTED.
    # 🔴 Acknowledge with the full id the server resolved, not the prefix that was
    #    typed. If another message sharing that prefix arrives in between, resolving
    #    it again becomes ambiguous and this acknowledgement fails silently — the
    #    body having been read while the delivery stays CLAIMED.
    opened_id = r.get("id", a.id)
    call(
        "POST",
        "/ack",
        {"node": a.node, "message_id": opened_id, "state": INJECTED},
        node=a.node,
    )


def fn_ack(a):
    code, r = call(
        "POST",
        MAPPING["ack"],
        {"node": a.node, "message_id": a.id, "state": a.state},
        node=a.node,
    )
    if code == 200 and r.get(
        "ok"
    ):  # 🔴 both axes must succeed, consistently across all three functions
        print("recorded")
    else:
        # 🔴 Report a rejected transition through the exit code. A caller that
        #    discards output and trusts exit 0 would otherwise read failure as success.
        print(f"failed: {r.get('msg')}")
        sys.exit(1)


def fn_read(a):
    """Read unread mail safely: open each message, print its body, and mark READ
    only that one — then report what is still unread from a fresh query.

    🔴 The whole point is what it does NOT do. The tempting shortcut is to list the
    unread, then blanket-ack every id from that snapshot as READ. Anything that
    arrives between the snapshot and the ack is then marked read while its body was
    never printed — read-state claimed for mail nobody saw. Here a message reaches
    READ only after its body was printed, one at a time, so the read mark can never
    run ahead of the reading.

    🔴 The closing count is a fresh query, never an assumption of zero. It catches
    mail that arrived during the run and anything past --limit, so the tool reports
    'N still unread' instead of a false 'inbox clear'."""
    code, r = call(
        "GET",
        f"{MAPPING['mailbox']}?node={a.node}&limit={a.limit}",
        node=a.node,
    )
    if code != 200:
        print("failed:", r)
        sys.exit(1)
    unread = r.get("unread", [])
    if not unread:
        print("no unread")
        return
    read_n = 0
    for t in unread:
        mid = t["message_id"]
        oc, orr = call(
            "POST",
            MAPPING["open"],
            {"node": a.node, "message_id": mid},
            node=a.node,
        )
        if oc != 200:
            # A quarantined message answers 409 with its reason; it is not opened.
            print(f"  ⚠ {mid[:18]}… could not open ({orr.get('error') or orr})")
            continue
        if orr.get("state") in SETTLED_STATES:
            # Marked read elsewhere after the listing above. Already read: skip it.
            print(f"  {mid[:18]}… already marked read elsewhere — skipped")
            continue
        opened_id = orr.get("id", mid)
        print(
            f"\n{'='*60}\nid      {opened_id}"
            f"\nfrom    {orr.get('sender_id') or orr.get('from')}"
        )
        if _reply_line(orr.get("reply_to")):
            print(_reply_line(orr.get("reply_to")))
        print("-" * 60)
        _print_close(_print_body(orr))
        # 🔴 Now, and only now, advance this one id to READ. READ follows INJECTED,
        #    which follows CLAIMED. reopen returns CLAIMED for a message opened here
        #    (fresh, or re-claimed), or INJECTED for one already past CLAIMED — e.g.
        #    opened earlier with `tabc open`, which acks INJECTED. Both branches are
        #    real (verified: reopening an INJECTED delivery returns INJECTED), so do
        #    not collapse them — the INJECTED case just skips the extra step.
        if orr.get("state") == "CLAIMED":
            call(
                "POST",
                MAPPING["ack"],
                {"node": a.node, "message_id": opened_id, "state": INJECTED},
                node=a.node,
            )
        ac, ar = call(
            "POST",
            MAPPING["ack"],
            {"node": a.node, "message_id": opened_id, "state": READ},
            node=a.node,
        )
        if ac == 200 and ar.get("ok"):
            read_n += 1
        else:
            # 🔴 Body was printed but the READ mark did not take — say so. It stays
            #    unread and will appear again, which is the safe direction.
            print(f"  ⚠ read but could not mark READ ({ar.get('msg')}) — it will appear again")
    # 🔴 Honest close: ask the server again rather than assuming zero. This is where
    #    mid-run arrivals and anything beyond --limit get counted.
    MAILBOX_CAP = 200  # the server clamps /mailbox to this
    code2, r2 = call(
        "GET",
        f"{MAPPING['mailbox']}?node={a.node}&limit={MAILBOX_CAP}",
        node=a.node,
    )
    # 🔴 Honesty is this command's whole promise, so a FAILED closing query must not
    #    fall back to zero — that would be the exact false "inbox clear" this guards
    #    against. call() returns (code, dict) even on failure (a 500 gives
    #    {"error": ...}, still a dict), so the status code is what must be checked,
    #    not the type: a plain len(r2.get("unread", [])) reads a 500 as zero unread.
    if code2 != 200 or not isinstance(r2, dict) or "unread" not in r2:
        detail = r2.get("error") if isinstance(r2, dict) else r2
        print(
            f"\nread {read_n} · could not check how many remain "
            f"(mailbox query failed: {detail}) — do not assume the inbox is clear"
        )
        return
    remaining = len(r2["unread"])
    # 🔴 The count is itself capped by the server, so at the cap there may be more.
    #    Show "200+", never a flat 200 that reads as exact when it might not be.
    shown = f"{remaining}+" if remaining >= MAILBOX_CAP else str(remaining)
    print(f"\nread {read_n} · {shown} still unread")
    if remaining:
        print("  (arrived during this run or beyond --limit — run read again to see them)")


def fn_rm(a):
    # 🔴 A human gate. Deletion is harder to undo than forgery, so this refuses to
    #    run without --yes, which stops a script from removing a node quietly.
    #    The actor is recorded in the audit.
    if not a.yes:
        print(
            "removal is hard to undo — pass --yes to confirm. The actor is recorded in the audit log."
        )
        sys.exit(1)
    acting = _require_acting_node(getattr(a, "actor", None))
    by = _audit_actor(a.by, acting, _user_email())
    code, r = call(
        "POST",
        MAPPING["rm"],
        {"node": a.node, "purge": bool(a.purge), "by": by},
        node=acting,
    )
    if code == 200 and r.get("ok"):
        print(r.get("msg"))
    else:
        # 🔴 Report failure through the exit code, for the same reason as above.
        print(f"failed: {r.get('msg') or r.get('error')}")
        sys.exit(1)


def fn_restore(a):
    acting = _require_acting_node(getattr(a, "actor", None))
    by = _audit_actor(a.by, acting, _user_email())
    code, r = call(
        "POST",
        MAPPING["restore"],
        {"node": a.node, "by": by},
        node=acting,
    )
    if code == 200 and r.get("ok"):
        print(r.get("msg"))
    else:
        print(f"failed: {r.get('msg') or r.get('error')}")
        sys.exit(1)


def _tac_state(row):
    closed = row.get("closed_at")
    return f"closed {closed[:10]}" if closed else "open"


def _designate_tac(given, node):
    """A tac argument → the identifier to send. A name is looked up here, in the client.

    🔴 The server still takes only the identifier. A name is turned into one before the
    request, and the identifier used is printed on stderr, so a later rename cannot
    make the record ambiguous. Only an exact name of an open tac is used. A closed tac,
    or no exact match, prints the candidates with identifier and open/closed and
    exits 2 without doing anything. A partial name is never chosen for the caller.
    """
    from .tac_identity import is_uuid_id

    if not isinstance(given, str) or not given.strip() or is_uuid_id(given):
        return given
    try:
        # Another UUID spelling (uppercase, braces, 32 hex digits) of an identifier.
        spelled = str(uuid.UUID(given.strip()))
    except ValueError:
        spelled = None
    from urllib.parse import urlencode

    # 🔴 The name is asked first, even for a string uuid.UUID can read: a tac may be
    #    named "0123456789abcdef0123456789abcdef", and that name must not turn into
    #    some other tac's identifier. Only with no tac of that exact
    #    name is the string read as an identifier spelling.
    code, r = call("GET", MAPPING["tac_lookup"] + "?" + urlencode({"name": given}), node=node)
    if code == 404:
        # 🔴 A server before this lookup existed: send the string as typed, and the
        #    server answers TAC_ID_INVALID as it always did.
        return given
    if code != 200 or r.get("error"):
        print(f"failed: tac lookup: {r.get('error') or r}", file=sys.stderr)
        sys.exit(1)
    exact, similar = r.get("exact"), r.get("similar") or []
    if exact is None and spelled is not None:
        return spelled
    if exact and not exact.get("closed_at"):
        print(f"tac {exact['name']} = {exact['tac_id']}", file=sys.stderr)
        return exact["tac_id"]
    rows = ([exact] if exact else []) + similar
    if exact:
        print(f"tac {exact['name']} is closed; nothing was done. Use its identifier to read it:",
              file=sys.stderr)
    elif rows:
        print(f"no tac is named {given!r}; nothing was done. Similar names:", file=sys.stderr)
    else:
        print(f"no tac is named {given!r}; nothing was done (list them with: tabc tac ls)",
              file=sys.stderr)
    for row in rows:
        print(f"  {row['name']:<24} {row['tac_id']}  {_tac_state(row)}", file=sys.stderr)
    print("  code TAC_NAME_UNRESOLVED", file=sys.stderr)
    sys.exit(2)


def fn_tac(a):
    """tac — a named topic for group delivery.

    Subcommands: create, add, rm, ls, show, close, link.

    🔴 ls and show are read-only observation and change no state. create, add, rm,
    close, and link all mutate, are permission-checked at the server seam, and
    record who did it.
    Closing is final and refuses further sends. Linking makes one tac continue
    from another, which covers direction, forks, and merges.
    """
    action = a.action
    # 🔴 Every subcommand that takes an existing tac accepts a name here and sends the
    #    identifier. create takes a new name and is not looked up.
    if action in ("show", "add", "rm", "rename", "close", "link") or (action == "search" and a.tac):
        a.tac = _designate_tac(a.tac, a.node)
        if action == "link":
            a.member = _designate_tac(a.member, a.node)
    if action == "search":
        from urllib.parse import urlencode

        acting = _require_acting_node(a.node)
        if not a.query or not a.query.strip() or len(a.query) > 500:
            print("search requires --query with 1..500 characters")
            sys.exit(2)
        if not 1 <= a.limit <= 200:
            print("limit must be from 1 to 200")
            sys.exit(2)
        params = {"q": a.query, "limit": a.limit}
        if a.tac:
            params["tac"] = a.tac
        code, r = call("GET", "/tac_search?" + urlencode(params), node=acting)
        if code != 200 or r.get("error"):
            print("failed:", r.get("error") or r)
            sys.exit(1)
        hits = r.get("hits", [])
        print(f"{len(hits)} matches (read state unchanged)")
        for hit in hits:
            print(f"[{hit['tac_id']}] {hit['kind']} {hit.get('id') or ''}: {hit['subject']}")
            print(hit.get("body") or "")
        return
    if action == "ls":
        _, r = call("GET", MAPPING["tacs"], node=a.node)
        groups = r.get("tacs", [])
        if not groups:
            print("no tacs — create one first: tabc tac create <name>")
            return
        for g in groups:
            label = f" ({g['label']})" if g.get("label") else ""
            name = g.get("name") or g["tac_id"]
            line = f"{name:<20} {g.get('member_count', 0)} members{label}"
            # 🔴 The identifier is printed too. It is what the tac keeps through a
            #    rename, and what a letter written today still resolves to later.
            if g.get("name"):
                line += f"\n{'':<20} id {g['tac_id']}"
            print(line)
        return
    if action == "check":
        # 🔴 Which tacs answer no lookup because their stored key was written by an
        #    interpreter that folds that name differently. Read-only.
        _, r = call("GET", MAPPING["tac_check"], node=a.node)
        if r.get("error"):
            print("failed:", r["error"])
            sys.exit(1)
        rows = r.get("mismatched", [])
        if not rows:
            print("every tac name resolves here")
            return
        print(f"{len(rows)} tac(s) answer no lookup on this interpreter:")
        for row in rows:
            print(f"  {row.get('name')}  id {row.get('tac_id')}")
        print("rename one of them to write the key again: tabc tac rename <id> <name>")
        return
    if action == "show":
        if not a.tac:
            print("usage: tabc tac show <tac>   (add --node <you> to catch up your unread)")
            sys.exit(1)
        # With --node, only returned deliveries advance to INJECTED, not READ.
        # Unreturned deliveries may still block sending. Without it, no state changes.
        _url = f"{MAPPING['tac_messages']}?tac={a.tac}&limit={a.limit}"
        if a.node:
            _url += f"&node={a.node}"
        _, r = call("GET", _url, node=a.node)
        if r.get("error"):
            print("failed:", r["error"])
            if r.get("code"):
                print(f"  code {r['code']}" + (f" · {r['message']}" if r.get("message") else ""))
            sys.exit(1)
        # 🔴 A missing tac comes back as exists:false, not 404. Here 404 means only
        #    that the endpoint does not exist.
        if r.get("exists") is False:
            print(f"no such tac: {a.tac} (list them with: tabc tac ls)")
            sys.exit(1)
        members = ", ".join(r.get("members", [])) or "(no members)"
        msgs = r.get("messages", [])
        closed = r.get("closed_at")
        status = f" · 🔒 closed ({closed[:16]})" if closed else ""
        # 🔴 Named by what a reader types. The identifier follows it, because that is
        #    what a rename keeps and what other tools take.
        _name = r.get("name") or r.get("tac")
        _id = f" · id {r.get('tac')}" if r.get("name") else ""
        print(
            f"[tac {_name}]{_id} members: {members} · {len(msgs)} messages, newest first{status}"
        )
        if r.get("marked_read"):
            print(
                f"  caught up on {r['marked_read']} returned messages (INJECTED, not READ); "
                "unreturned messages may still block sending"
            )
        if closed and r.get("close_summary"):
            print(f"  closing summary: {r['close_summary']}")
        links = r.get("links") or {}
        if links.get("parents"):
            print(f"  continues from: {', '.join(links['parents'])}")
        if links.get("children"):
            print(f"  continued by: {', '.join(links['children'])}")
        for m in msgs:
            head = f"{m.get('accepted_at', '')[:16]} {m.get('sender_id', '?')}"
            print(f"  {head}: {m.get('subject', '')} [id={m.get('id', '?')}]")
            for ln in (m.get("body") or "").strip().splitlines():
                print(f"      {ln}")
        return
    # The mutating subcommands. The actor is self-reported for audit, and
    # enforcement lives at the server seam. 🔴 Here --node is the acting session
    # (you), so it is recorded as the actor — unlike rm/restore, where --node is
    # the target being removed and cannot stand in for who did it.
    acting = _require_acting_node(a.node)
    by = _audit_actor(a.by, acting, _user_email())
    if action == "create":
        if not a.tac:
            print("usage: tabc tac create <name> [--description X]")
            sys.exit(1)
        code, r = call(
            "POST",
            MAPPING["tac_create"],
            # 🔴 --description is the current spelling; --label is the older one and
            #    still works. getattr, because a caller may build the arguments itself.
            {"tac": a.tac,
             "label": getattr(a, "description", None) or getattr(a, "label", None),
             "by": by},
            node=acting,
        )
    elif action == "rename":
        if not (a.tac and a.member):
            print("usage: tabc tac rename <tac id> <new name>   (the identifier does not change)")
            sys.exit(1)
        code, r = call(
            "POST",
            MAPPING["tac_rename"],
            {"tac": a.tac, "name": a.member, "by": by},
            node=acting,
        )
    elif action == "add":
        if not (a.tac and a.member):
            print("usage: tabc tac add <tac> <node>")
            sys.exit(1)
        code, r = call(
            "POST",
            MAPPING["tac_add"],
            {"tac": a.tac, "node": a.member, "by": by},
            node=acting,
        )
    elif action == "rm":
        if not (a.tac and a.member):
            print("usage: tabc tac rm <tac> <node>")
            sys.exit(1)
        code, r = call(
            "POST",
            MAPPING["tac_remove"],
            {"tac": a.tac, "node": a.member, "by": by},
            node=acting,
        )
    elif action == "close":
        if not a.tac:
            print("usage: tabc tac close <tac> [--summary <text>]")
            sys.exit(1)
        code, r = call(
            "POST",
            MAPPING["tac_close"],
            {"tac": a.tac, "summary": a.summary, "by": by},
            node=acting,
        )
    elif action == "link":
        if not (a.tac and a.member):
            print("usage: tabc tac link <child> <parent>   (child continues from parent)")
            sys.exit(1)
        code, r = call(
            "POST",
            MAPPING["tac_link"],
            {"child": a.tac, "parent": a.member, "by": by},
            node=acting,
        )
    else:
        print(f"unknown action: {action} (create/add/rm/rename/ls/show/check/close/link)")
        sys.exit(1)
    if code == 200 and r.get("ok"):
        print(r.get("msg"))
    else:
        print(f"failed: {r.get('msg') or r.get('error')}")
        # 🔴 The code beside the sentence, in the shape a send refusal already prints.
        if r.get("code"):
            print(f"  code {r['code']}" + (f" · {r['message']}" if r.get("message") else ""))
        sys.exit(1)


def _say(text):
    """Prints one line of `file get` with control characters and text direction marks
    escaped (letter_view.line): its parts come from letters, the server and settings."""
    print(letter_view.line(text))


def _letter_body_for_file(a, node):
    """The body of the letter `file get` names. Without --tac it is fetched the way
    `open` fetches it: an unread letter moves to CLAIMED and stays unread, and no
    arrival is recorded. With --tac it is found among the tac's latest
    FILE_GET_TAC_LETTERS letters, the way `tac show` reads them, and no state changes.
    Exits 1 when it cannot be read."""
    if a.tac:
        tac = _designate_tac(a.tac, node)
        code, r = call(
            "GET", f"{MAPPING['tac_messages']}?tac={tac}&limit={FILE_GET_TAC_LETTERS}", node=node
        )
        if code == 200 and r.get("exists") is False:
            _say("not fetched (no such tac)")
            sys.exit(1)
        if code != 200:
            _say(f"not fetched ({r.get('error') or f'the server answered {code}'})")
            sys.exit(1)
        wanted = a.id.lower()
        found = [m for m in r.get("messages", []) if str(m.get("id", "")).startswith(wanted)]
        if len(found) != 1:
            _say(f"not fetched ({'no such letter' if not found else 'id matches several letters'} in that tac)")
            sys.exit(1)
        return found[0].get("body") or ""
    code, r = call("POST", MAPPING["open"], {"node": node, "message_id": a.id}, node=node)
    if code != 200:
        _say(f"not fetched ({r.get('error') or r})")
        sys.exit(1)
    return r.get("body") or ""


def fn_file(a):
    """file get <letter id> <number> --out <folder>: copies one attachment of a v1 letter
    this node can open into the folder, after letter_file.fetch's checks.
    Exit 0 copied, 1 not copied, 2 no allowed folder setting, an unusable folder or an
    attachment number below 1."""
    node = _require_acting_node(a.node)
    try:
        allowed = paths.attach_dirs()
    except paths.ConfigError as e:
        _say(f"config error: {e}")
        sys.exit(2)
    if not allowed:
        _say(
            "no allowed folder is set. Add a list of absolute folders to "
            f'{paths.config_path()}, for example: {{"attach_dirs": ["/path/to/folder"]}}'
        )
        sys.exit(2)
    if a.number < 1:
        _say("the attachment number starts at 1")
        sys.exit(2)
    body = _letter_body_for_file(a, node)
    verdict = letter.judge(letter.body_bytes(body))
    if verdict.kind != letter.KIND_V1:
        why = f": {verdict.error}" if verdict.error else ""
        _say(f"not fetched (the letter is {verdict.kind}{why})")
        sys.exit(1)
    attachments = verdict.obj.get("attachments", [])
    if a.number > len(attachments):
        _say(f"not fetched (the letter has {len(attachments)} attachments)")
        sys.exit(1)
    try:
        copy = letter_file.fetch(attachments[a.number - 1], allowed, a.out)
    except letter_file.FetchSetup as e:
        _say(f"config error: {e}")
        sys.exit(2)
    except letter_file.FetchRefused as e:
        _say(f"not fetched ({e})")
        sys.exit(1)
    _say(f"fetched {copy.path}")
    if copy.left:
        _say(f"warning: {copy.left}")
    _say("local copy (sender device not verified)")


def fn_attach(a):
    node = _require_acting_node(a.node)
    print(f"[attach] node={node} every={a.every}s — Ctrl-C to detach")
    healthy = None  # undecided until the first round settles it
    while True:
        state, code, err = None, None, None
        try:
            call("POST", "/beat", {"node": node}, node=node)
            code, r = call("GET", f"/pull?node={node}&limit=20&mode=title", node=node)
            if code == 200:
                state = "ok"
                if r.get("messages"):
                    _print_titles(r["messages"])
                    print("  (full view: tabc pull --mode full --node X)")
            else:
                state = "reject"
        except Exception as e:  # noqa: BLE001
            state, err = "error", e
        # 🔴 Print one line only on a state change. A server that is up but refusing
        #    looks exactly like a server with no mail, and this command is meant to
        #    be left running in a tab where someone is reading it. Printing every
        #    round would bury the transition that matters.
        if state != healthy:
            if state == "ok":
                if healthy is not None:
                    print("[attach] ✓ recovered — the server is responding")
            elif state == "reject":
                print(
                    f"[attach] ⚠ refused, code={code} — check registration, node key, and clock. Mail may not arrive."
                )
            else:  # error: the connection or the server failed
                print(f"[attach] ⚠ connection error {err} — check the server")
            healthy = state
        time.sleep(max(2, a.every))


# ── the command table: one source for the parser and the help text ──
def _parse_duration_min(s):
    """Parse a duration into minutes. Bare numbers are minutes; off, 0, and empty
    all mean clear."""
    s = str(s).strip().lower()
    if s in ("off", "0", ""):
        return 0
    if s.endswith("h"):
        return int(float(s[:-1]) * 60)
    if s.endswith("m"):
        return int(s[:-1])
    return int(s)  # a bare number is minutes


def fn_snooze(a):
    """Timed quiet: silence the doorbell for N minutes, announcements included, then
    return automatically. With no argument it reads the current state; off or 0
    clears it.

    Quiet applies to ringing only. Everything is still delivered to the inbox and
    can be pulled once it lifts."""
    payload = {"node": a.node}
    if a.duration is not None:
        payload["minutes"] = _parse_duration_min(a.duration)
    code, r = call("POST", MAPPING["snooze"], payload, node=a.node)
    if code != 200:
        print("failed:", r.get("error"))
        sys.exit(1)
    remain = r.get("remain_sec", 0) or 0
    if remain > 0:
        print(
            f"snoozed — {a.node}, {remain // 60} minutes left "
            f"(absolutely silent, broadcasts included; mail still arrives)"
        )
    else:
        print(f"snooze cleared — {a.node} (notifications on)")


COMMANDS = {
    "register": (
        fn_register,
        "register a node",
        [
            (("--node",), dict(required=True)),
            (("--kind",), dict(required=True)),
            (("--codex-queue",), dict(action="store_true",
                help="require Codex queue delivery without terminal fallback; requires kind codex and auto-enter on")),
            (
                ("--take-route",),
                dict(
                    action="store_true",
                    help="move an occupied terminal route to this node; never retried automatically",
                ),
            ),
            (
                ("--program", "--pgm"),
                dict(
                    nargs="?",
                    const="",
                    default=None,
                    metavar="HOST:PORT",
                    help="register as a program node: claims no terminal route, so typing this "
                    "in a terminal does not bind it to that tab. It can send events, but "
                    "cannot be a recipient.",
                ),
            ),
            (
                ("--release-terminal-route",),
                dict(
                    action="store_true",
                    help="revoke this node's iTerm and tmux routes on this machine; for agents "
                    "that now run outside a terminal. Codex queue routes and other machines "
                    "are kept",
                ),
            ),
            (
                ("--auto-enter",),
                dict(
                    choices=["on", "off"],
                    default=None,
                    help="automatic Enter: omit to preserve the same active route; new routes default off",
                ),
            ),
        ],
    ),
    "beat": (fn_beat, "send a heartbeat", [(("--node",), dict(required=True))]),
    "send": (
        fn_send,
        "send a message",
        [
            (("--sender",), dict(required=True)),
            (
                ("--to",),
                dict(
                    required=False,
                    action="append",
                    help="recipient. Repeat the flag or use commas for several; both work",
                ),
            ),
            (
                ("--tac",),
                dict(
                    default=None,
                    help="send to a tac, by identifier or exact name, fanning out to every member (instead of --to)",
                ),
            ),
            (
                ("--broadcast",),
                dict(
                    action="store_true",
                    help="announcement to every non-program, non-removed node other than the sender; rings through SHADOW mode, but not a snoozed node",
                ),
            ),
            (("--subject",), dict(required=True)),
            (("--body",), dict()),
            (("--body-file",), dict()),
            (
                ("--file",),
                dict(
                    action="append",
                    help=f"attach a file (repeat for several, at most {letter.MAX_ATTACHMENTS}): sends a tabc letter v1 whose text is --body or --body-file and whose attachment list gives the file's name, size, sha256 and absolute path. The file's bytes are not sent",
                ),
            ),
            (
                ("--letter-file",),
                dict(
                    default=None,
                    help="send this file as a tabc letter v1, byte for byte; refused (exit 1) if it is not a valid letter",
                ),
            ),
            (
                ("--plain",),
                dict(
                    action="store_true",
                    help="send the --body or --body-file text as the text of a tabc letter v1, even if it looks like a letter",
                ),
            ),
            (("--priority",), dict(default="next", choices=["now", "next", "batch"])),
            (
                ("--id",),
                dict(
                    default=None,
                    help="message UUID for a retry-safe send. The same id with the same envelope is not stored twice; with a changed envelope it is refused as a conflict",
                ),
            ),
            (
                ("--re",),
                dict(
                    default=None,
                    help="reply to a message you sent, received, or can read in one of your tacs: its full id or at least its first 8 characters (0-9, a-f, -; case is folded). Recipients still come from --to, --tac or --broadcast",
                ),
            ),
            (
                ("--check",),
                dict(
                    action="store_true",
                    help="send nothing; ask whether this send would be refused now, and by which unread messages. Exit 0 not blocked, 1 check failed, 2 daemon cannot check, 3 would be refused",
                ),
            ),
        ],
    ),
    "status": (
        fn_status,
        "this node's unread mail: counts, the oldest, and where it blocks a send. Opens and marks nothing. Exit 0 read, 1 query failed, 2 daemon cannot answer",
        [
            (("--node",), dict(default=None, help="acting node; falls back to TABC_NODE")),
            (
                ("--lean",),
                dict(
                    action="store_true",
                    help="print one JSON line {status, marker, boot, seq, unread} from a /status?lean=1 query; this also registers the node for wake marker writes. Exit 0 ok, 1 failed, 2 refused or no lean field",
                ),
            ),
        ],
    ),
    "wait": (
        fn_wait,
        "wait until this node has new unopened mail, print one line and exit 0. Reads only /status: "
        "opens nothing, marks nothing. --follow prints a line per rise and keeps running. "
        "Exit 0 new mail, 1 the query failed --max-failures times in a row, 2 refused",
        [
            (("--node",), dict(default=None, help="acting node; falls back to TABC_NODE")),
            (("--every",), dict(type=float, default=wake.EVERY_DEFAULT, help=f"seconds between queries, {wake.EVERY_MIN:g} to {wake.EVERY_MAX:g} (default {wake.EVERY_DEFAULT:g})")),
            (("--follow",), dict(action="store_true", help="print a line for every rise and keep running")),
            (("--wake-on-existing",), dict(action="store_true", help="wake at the first successful query when unopened mail is already waiting")),
            (("--max-failures",), dict(type=int, default=wake.FAILURES_DEFAULT, help=f"stop with exit 1 after this many failed queries in a row, {wake.FAILURES_MIN} to {wake.FAILURES_MAX} (default {wake.FAILURES_DEFAULT})")),
            (("--resume-base",), dict(type=int, default=None, help=argparse.SUPPRESS)),
            (("--stale-wall",), dict(type=int, default=None, help=argparse.SUPPRESS)),
            (("--stale-checks",), dict(type=int, default=0, help=argparse.SUPPRESS)),
            (("--clock-unreliable",), dict(action="store_true", help=argparse.SUPPRESS)),
        ],
    ),
    "thread": (
        fn_thread,
        "an outline of one thread as this node sees it: time, sender, recipients, subject and id per message, "
        "replies indented under what they answer. No bodies (tabc open shows one). Lists only messages this node "
        "sent, received, or can read in a tac it belongs to now. Times are in this machine's time zone. "
        "Opens and marks nothing. Exit 0 shown, 1 query failed, 2 refused",
        [
            (("--node",), dict(default=None, help="acting node; falls back to TABC_NODE")),
            (("--limit",), dict(type=int, default=THREAD_CLI_LIMIT, help=f"rows per page, 1 to {reply_link.THREAD_PAGE_MAX} (default {THREAD_CLI_LIMIT})")),
            (("--after",), dict(default=None, help="continue after this id: the next_after the previous page printed")),
            (("id",), dict(help="any message in the thread: full id or at least its first 8 characters")),
        ],
    ),
    "who": (fn_who, "who is present, and how much is pending", [(("--node",), dict(default=None, help="acting node; falls back to TABC_NODE"))]),
    "snooze": (
        fn_snooze,
        "timed quiet: silence notifications for N minutes, broadcasts included, then "
        "return automatically. Example: snooze --node alice 1h. Use off to clear, "
        "or omit to read the current state",
        [
            (("--node",), dict(required=True)),
            (("duration",), dict(nargs="?", help="30m / 1h / 2h / 90 (minutes) / off")),
        ],
    ),
    "pull": (
        fn_pull,
        "fetch what is new",
        [
            (("--node",), dict(required=True)),
            (("--limit",), dict(type=int, default=20)),
            (("--mode",), dict(default="title", choices=["title", "full"])),
        ],
    ),
    "dm": (
        fn_mailbox,
        "list unread subjects",
        [
            (("--node",), dict(required=True)),
            (("--limit",), dict(type=int, default=50)),
        ],
    ),
    "sent": (
        fn_sent,
        "list your sent messages and recipient states; --id shows the body without changing state",
        [
            (("--node",), dict(required=True)),
            (("--limit",), dict(type=int, default=20)),
            (("--id",), dict(default=None, help="full message UUID")),
        ],
    ),
    "read": (
        fn_read,
        "read unread safely: print each body and mark READ only what was shown, then "
        "report what is still unread from a fresh query (never a false 'inbox clear')",
        [
            (("--node",), dict(required=True)),
            (("--limit",), dict(type=int, default=20)),
        ],
    ),
    "open": (
        fn_open,
        "open one: shows the body and records arrival. A message already marked READ or PROCESSED is shown again and left as it is. State never moves backwards",
        [
            (("--node",), dict(required=True)),
            (("--id",), dict(required=True)),
            (
                ("--raw",),
                dict(
                    action="store_true",
                    help="write the body bytes unchanged to standard output; the header, notes and the closing sentence go to standard error",
                ),
            ),
        ],
    ),
    "file": (
        fn_file,
        "file get <letter id> <number> --out <folder>: copy one attachment of a tabc letter into a folder after checking it. "
        "Copies a file that is already on this machine, only from a folder listed as attach_dirs in config.json, and only "
        "if its size and sha256 match the letter; the copy is not proof that the sender's machine had it. "
        "Exit 0 copied, 1 not copied, 2 no folder setting or an unusable folder",
        [
            (("action",), dict(choices=["get"])),
            (("id",), dict(help="the letter: full id or a prefix, as open takes it")),
            (("number",), dict(type=int, help="attachment number, from 1, as read and open list them")),
            (("--out",), dict(required=True, help="existing folder to write the copy into; never replaces a file")),
            (("--node",), dict(default=None, help="acting node; falls back to TABC_NODE")),
            (("--tac",), dict(default=None, help=f"read the letter from the latest {FILE_GET_TAC_LETTERS} letters of this tac (members only) instead of your own mail; no state changes")),
        ],
    ),
    "ack": (
        fn_ack,
        "record a state explicitly",
        [
            (("--node",), dict(required=True)),
            (("--id",), dict(required=True)),
            (
                ("--state",),
                dict(required=True, choices=list(OPENED_STATES)),
            ),
        ],
    ),
    "attach": (
        fn_attach,
        "stay attached: heartbeat and long-poll in a loop",
        [
            (("--node",), dict(required=True)),
            (("--every",), dict(type=int, default=25)),
        ],
    ),
    "tac": (
        fn_tac,
        "tac: create/add/rm/rename/ls/show/check/search/close/link; search never marks mail read",
        [
            (
                ("action",),
                dict(
                    choices=["create", "add", "rm", "rename", "ls", "show", "check",
                             "close", "link", "search"],
                    help="create/add/rm/ls/show | rename <tac> <new name> | "
                    "close <tac> --summary | link <child> <parent>",
                ),
            ),
            (("tac",), dict(nargs="?", help="the tac, by its identifier or its exact name (not needed for ls); "
                                            "a name is looked up and the identifier used is printed; "
                                            "for create this is the new name; for link this is the child")),
            (("member",), dict(nargs="?", help="node for add and rm; for link this is the parent; "
                                               "for rename this is the new name")),
            (("--description",), dict(default=None, help="what the tac is for, for create")),
            (("--label",), dict(default=None, help="the older spelling of --description")),
            (("--query",), dict(default=None, help="literal text for search; members only, no read acknowledgment")),
            (
                ("--summary",),
                dict(default=None, help="closing summary, fixed at the moment of closing"),
            ),
            (("--limit",), dict(type=int, default=50, help="how many messages to show")),
            (
                ("--node",),
                dict(
                    default=None,
                    help="your node. For show only returned messages advance to INJECTED, not READ; "
                    "unreturned messages may still block sending (without it, viewing changes nothing). For create/add/rm/"
                    "close/link it is recorded as the actor in the audit",
                ),
            ),
            (
                ("--by",),
                dict(
                    default=None,
                    help="who is doing this, for the audit. Defaults to your --node or TABC_NODE",
                ),
            ),
        ],
    ),
}

def build_parser(prog="tabc", commands=None):
    import argparse as _ap

    class _VersionAction(_ap.Action):
        """Print the version and exit. The core module loads only here, which keeps
        this a thin client.

        🔴 Both versions come from that module and are never duplicated into this
        file. This exits before the required subcommand is enforced, so -v works
        on its own."""

        def __init__(self, option_strings, dest, **kw):
            super().__init__(option_strings, dest, nargs=0, **kw)

        def __call__(self, parser, ns, values, option_string=None):
            from . import bus as tabus  # lazy: without -v the core module is never loaded

            print(f"{parser.prog} (tabus) {tabus.__version__}")
            print(f"protocol {tabus.PROTOCOL_VERSION}")
            parser.exit()

    ap = _ap.ArgumentParser(
        prog=prog, description="Signed messaging client" if prog == "tabc" else "Local administration and signed node management"
    )
    ap.add_argument(
        "-v",
        "--version",
        action=_VersionAction,
        help="print the release and protocol versions, then exit",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, spec in (COMMANDS if commands is None else commands).items():
        fn, help_text, arg_specs = spec[0], spec[1], spec[2]
        sp = sub.add_parser(name, help=help_text)
        for flags, kwargs in arg_specs:
            sp.add_argument(*flags, **kwargs)
    return ap


def main():
    """Console entry point. 🔴 A named function, not a bare __main__ block: an
    installed `tabc` command is a reference to something importable, and a block
    under the guard is not that. Running the module directly still goes through
    here, so there is one path and not two."""
    ap = build_parser()
    args = ap.parse_args()
    COMMANDS[args.cmd][0](args)


if __name__ == "__main__":
    main()
