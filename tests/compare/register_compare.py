#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd register nodes.

1. The same requests to both, one after the other: the answers, and the rows each one changed. A
   refusal changes none.
2. INTENDED: what Rust refuses on purpose where Python registers the node or drops the
   connection. It changes no row, and its log says why a key was refused.
3. What Rust registers otherwise: a kind that is null, a name that was a member before, and the
   text of the capabilities, which `/who` tells too. And what the log says of a body without fields.
4. The `register` command of the client, against both servers.
5. Many registrations at the same time, and a server killed while it registers.

The process, the time and the machine of a server in an instance or a boot id are written as
words, a time of its own clock as <now>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/register_compare.py
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import harness
from cases_send import PREPARATION
from reads_compare import NOW, summary
from rust_probe import ROOT, program
from tac_write_compare import AT_ONCE, EXIT_OK, EXIT_UNMEASURED, EXIT_WRONG, KILLS, OPEN, RAW, STAMP, Changes, at_once, equal_cases, intended_cases, killed, no_text

REGISTER = "/register"
KNOWN = ("a", "b", "c", "d", "p", "x")
ODD = ("a b", "é", "a'b", "a\\b", "a.b", "a\u00a0b", "a\"b'c")
NEW = ("n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8", "late", "newer", "cap", "typed", "back", "nokey", "stale", "r1", "r2", "r3")
RACED = tuple(f"key{n}" for n in range(AT_ONCE))
CUT = tuple(f"cut{n}" for n in range(KILLS))
TEXTS = ("kind", "instance_id", "boot_id", "email", "adapter", "target", "host_id", "revoke_adapter", "revoke_target", "revoke_host_id", "pubkey")
FLAGS = ("program", "auto_enter", "take_route", "revoke_route", "route_verified", "release_terminal_route")
DEEP, FAR_TOO_DEEP = 400, 100_000  # how deep capabilities are nested; the second only for Rust, which reads them no further
ONE_PER_TARGET = """
DROP INDEX ux_tab_routes_target_active;
CREATE UNIQUE INDEX ux_tab_routes_target_active ON tab_routes(target) WHERE revoked_at IS NULL;
"""
KEYS = {}


def make_keys(home):
    """Writes a key for every name that has none, and notes the public key of each."""
    for name in (*KNOWN, *ODD, *NEW, *RACED, *CUT):
        path = os.path.join(home, f".node_key.{name}")
        if not os.path.exists(path):
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
                fh.write(os.urandom(32))
        with open(path, "rb") as fh:
            KEYS[name] = harness._base58(Ed25519PrivateKey.from_private_bytes(fh.read()).public_key().public_bytes_raw())


def ask(node, raw="", /, by=None, without=(), **fields):
    """(node, path, JSON, signer) of a registration; `raw` is more JSON at its end."""
    said = {"node": node, "pubkey": KEYS[by or node], "kind": "claude", **fields}
    text = json.dumps({k: v for k, v in said.items() if k not in without}, ensure_ascii=False)
    return node, REGISTER, text if not raw else f"{text[:-1]}, {raw}}}", by


def on(target, host="H1", adapter="iterm2", **more):
    return {"adapter": adapter, "target": target, "host_id": host, **more}


def off(target, host="H1", adapter="iterm2"):
    return {"revoke_route": True, "revoke_adapter": adapter, "revoke_target": target, "revoke_host_id": host}


class Nodes(Changes):
    """One server over its own copy of the prepared ledger, asked to register nodes."""

    def ask(self, request):
        """As `Changes.ask`, but of a node that was registered every row there is after it: a
        registration within the same second may change none."""
        status, answer, changed = super().ask(request)
        if status == 200:
            changed = {table: sorted(self.plain(rows), key=json.dumps) for table, rows in self.rows().items() if rows}
        return [status, answer, changed]

    def plain(self, value):
        text = json.dumps(super().plain(value), ensure_ascii=False)
        text = re.sub(r'"boot_id": "\d+-\d+"', '"boot_id": "<process and time>"', text)
        return json.loads(re.sub(r'"instance_id": "[^":]*:pid\d+"', '"instance_id": "<machine and process>"', text))


def capabilities():
    """JSON texts of capabilities."""
    return (
        "null", "false", "true", "0", "0.0", "-0", "-0.0", "1", '""', '"x"', "[]", "{}", "[0]", '{"a": 1}', ' { "b" : [ 1 , 2.50 ] , "a" : null } ',
        '{"a": 1, "b": 2, "a": 3}', '{"a": 1, "\\u0061": 2}', '{"": "", "é🐳": "\\u00e9\\ud83d\\udc33 / \\/ \\b\\f\\n\\r\\t \x7f\u2028 \\u0000"}', '["\\ud83d", "\\udc33\\ud83d"]',
        "[1e5, 1E+5, 1e15, 1e16, 123456789012345678, 1234567890123456789012345678901234567890, 0.0001, 0.00001, 1.5e-7, 5e-324, 1.7976931348623157e308, 1e999, -1e999, 0.1, 100.0, 1.0e22, 0e9]",
        "[" * DEEP + "]" * DEEP,
    )


def equal():
    """{name: request} in the order they are asked."""
    found = {
        "again": ask("a"), "another kind": ask("a", kind="codex"), "no kind": ask("a", without=("kind",)), "kind empty": ask("a", kind=""),
        "without a key": ask("a", without=("pubkey",)), "naming another key": ask("a", pubkey=KEYS["b"]), "key null": ask("a", pubkey=None),
        "an instance and a boot": ask("a", instance_id="i 1", boot_id="b 1"), "both empty": ask("a", instance_id="", boot_id=""), "both null": ask("a", instance_id=None, boot_id=None),
        "an address": ask("a", email="a@example.invalid"), "no address keeps it": ask("a"), "address null keeps it": ask("a", email=None), "address empty": ask("a", email=""),
        "an unknown field": ask("a", other=[1]), "with a query": ("a", REGISTER + "?x=1", ask("a")[2], None),
        "new": ask("n1"), "new, again": ask("n1", kind="codex"), "new, no kind": ask("n2", without=("kind",)), "new, any words": ask("n3", kind="한글 | '\n\u202e", email="é"),
        "new, signed by another key": ("n4", REGISTER, ask("n4")[2], "n5"), "new, no key": ask("n4", without=("pubkey",)), "new, key empty": ask("n4", pubkey=""),
        "new, key null": ask("n4", pubkey=None), "new, a key that is none": ask("n4", pubkey="0OIl"), "new, a short key": ask("n4", pubkey="abc"),
        "new, not JSON": ("n4", REGISTER, "hello", None), "new, no body": ("n4", REGISTER, "", None),
        "known, signed by another key": ("a", REGISTER, ask("a")[2], "b"), "known, by another key that it names": ask("a", by="b"),
        "for another node": ("a", REGISTER, ask("b")[2], None), "node null": ask("a", node=None), "node a number": ask("a", node=5), "no node": ask("a", without=("node",)), "node half a pair": ask("a", '"node": "\\ud83d"'),
        "known, not JSON": ("a", REGISTER, "hello", None), "known, no body": ("a", REGISTER, "", None),
        "removed": ask("x"), "removed, a program with a route": ask("x", program=True, **on("t9")), "booted later": ask("newer"), "booted later, a bad route": ask("newer", take_route=True),
        "a new program": ask("n5", program=True, kind="script"), "a program again": ask("n5", program=True), "a program becomes an agent": ask("n5"), "and no program again": ask("n5", program=True), "a program that has a route": ask("r3", program=True), "and has none now": ask("r3", program=True),
        "an agent becomes a program": ask("a", program=True), "a program, false": ask("p", program=False), "a program with an adapter": ask("n6", program=True, adapter="iterm2"),
        "a program with a target": ask("n6", program=True, target="t"), "a program with a host": ask("n6", program=True, host_id="H1"), "a program with a whole route": ask("n6", program=True, **on("t")),
        "a program, take": ask("n6", program=True, take_route=True), "a program, verified": ask("n6", program=True, route_verified=True), "a program, revoke": ask("n6", program=True, **off("t")),
        "a program, auto_enter off": ask("n6", program=True, auto_enter=False), "a program, auto_enter on": ask("n6", program=True, auto_enter=True),
        # Routes.
        "a route": ask("a", **on("t1")), "a route again": ask("a", **on("t1")), "a route, no host": ask("b", adapter="iterm2", target="t2"), "a route, host empty": ask("b", **on("t2", host="")),
        "an adapter alone": ask("b", adapter="iterm2"), "a target alone": ask("b", target="t2"), "a host alone": ask("b", host_id="H1"), "texts empty": ask("b", adapter="", target="", host_id=""), "a target empty": ask("b", **on("")),
        "occupied": ask("b", **on("t1")), "occupied, another adapter": ask("b", **on("t1", adapter="tmux")), "not to take": ask("b", **on("t1", take_route=False)), "the same target elsewhere": ask("b", **on("t1", host="H2")),
        "occupied, a new node": ask("n7", **on("t1")), "taken": ask("c", **on("t1", take_route=True, auto_enter=True)), "taken back by a new node": ask("n7", **on("t1", take_route=True)),
        "taken, from nobody": ask("d", **on("t5", take_route=True)), "take, no route": ask("d", take_route=True), "take, no host": ask("d", adapter="iterm2", target="t", take_route=True),
        "a route revoked before": ask("c", **on("t6")), "auto_enter on": ask("d", **on("t5", auto_enter=True)), "auto_enter kept": ask("d", **on("t5")), "auto_enter elsewhere": ask("d", **on("t7")),
        "auto_enter on again": ask("d", **on("t7", auto_enter=True)), "auto_enter, another adapter": ask("d", **on("t7", adapter="tmux")), "auto_enter on, no route": ask("d", auto_enter=True),
        "auto_enter on, no host": ask("d", adapter="tmux", target="t7", auto_enter=True), "on once more": ask("d", **on("t7", adapter="tmux", auto_enter=True)), "no route keeps it": ask("d"),
        "auto_enter off, no route": ask("d", auto_enter=False), "auto_enter off again": ask("d", auto_enter=False), "auto_enter off, never a route": ask("n1", auto_enter=False),
        "verified": ask("d", **on("t7", adapter="tmux", route_verified=True)), "verified, refreshed without proof": ask("d", **on("t7", adapter="tmux")), "verified, moved without proof": ask("d", **on("t8")),
        "verified, to another host without proof": ask("d", **on("t7", adapter="tmux", host="H2")), "verified, moved by taking": ask("d", **on("t8", take_route=True)),
        "verified, takes an occupied one without proof": ask("d", **on("t1", take_route=True)),
        "verified, moved with proof": ask("d", **on("t8", route_verified=True)), "verified, no route": ask("d", route_verified=True), "verified, no host": ask("d", adapter="tmux", target="t", route_verified=True),
        "verified, moved to an occupied one": ask("d", **on("t1")), "verified, to an occupied one with proof": ask("d", **on("t1", route_verified=True)),
        "report of an unverified route": ask("a", **off("t1")), "report without a route": ask("n1", **off("t1")), "report of a verified route": ask("d", **off("t8")), "report, not whole": ask("d", revoke_route=True, revoke_target="t8"),
        "report, a part empty": ask("d", **{**off("t8"), "revoke_host_id": ""}), "report and a route": ask("d", **off("t8"), **on("t8")), "report and a host": ask("d", host_id="H1", **off("t8")), "report and take": ask("d", take_route=True, **off("t8")),
        "report, not flagged": ask("d", revoke_adapter="iterm2"), "report, flagged false": ask("d", **{**off("t8"), "revoke_route": False}), "report, false and empty": ask("d", revoke_route=False, revoke_target=""),
        "release elsewhere": ask("d", release_terminal_route=True, release_host_id="H9"), "release": ask("d", release_terminal_route=True, release_host_id="H1"), "release again": ask("d", release_terminal_route=True, release_host_id="H1"),
        "verified and released, without proof": ask("d", **on("t8")), "verified and released, with proof": ask("d", **on("t8", route_verified=True)),
        "release tmux": ask("r1", **on("m1", adapter="tmux")), "release tmux, now": ask("r1", release_terminal_route=True, release_host_id="H1"),
        "release a queue": ask("r2", **on("q1", adapter="codex-queue")), "release a queue, now": ask("r2", release_terminal_route=True, release_host_id="H1"),
        "release, no host": ask("d", release_terminal_route=True), "release, host empty": ask("d", release_terminal_route=True, release_host_id=""), "release, a host alone": ask("d", release_host_id="H1"),
        "release, a host alone, empty": ask("d", release_host_id=""), "release, false": ask("d", release_terminal_route=False, release_host_id="H1"),
        **{f"release and {what}": ask("n8", release_terminal_route=True, release_host_id="H1", **more) for what, more in {
            "a program": {"program": True}, "an adapter": {"adapter": "tmux"}, "a host": {"host_id": "H1"}, "auto_enter": {"auto_enter": False}, "a report": off("t"), "take": {"take_route": True}}.items()},
        "a program's route": ask("p", program=False, **on("t10", auto_enter=True)),
        # Two faults at once: the first one in Python's order is named.
        "program and auto_enter wrong": ask("a", program=1, auto_enter=1), "a flag and the host wrong": ask("a", take_route=1, release_host_id=1), "two flags wrong": ask("a", route_verified=None, revoke_route="x"),
        "take and auto_enter, no route": ask("d", take_route=True, auto_enter=True), "take and verified, no route": ask("d", take_route=True, route_verified=True), "removed, and a flag wrong": ask("x", program=1),
    }
    found |= {f"{flag} is {raw}": ask("a", f'"{flag}": {raw}') for flag in FLAGS for raw in ("null", "1", '"true"', "[]", "{}", "0")}
    found |= {f"release_host_id is {raw}": ask("a", f'"release_host_id": {raw}') for raw in ("null", "1", "true", "[]", "{}")}
    found |= {f"the name {node!a}": ask(node) for node in ODD if all(ord(c) < 128 for c in node)}
    return found


def local_only():
    return {"ok": False, "msg": "nodes are removed and restored only on the machine of the ledger", "code": "ADMIN_LOCAL_ONLY", "message": "use `tabd admin` on the machine that runs tabd", "details": {}, "retry": "never"}


def intended():
    """{name: (request, status, answer)} of what Rust refuses."""
    token, own = {"error": "token"}, {"error": "a node may act only on its own node"}
    other_host = {"ok": False, "msg": "this ledger allows one node per terminal target, and a node of another host has it: b"}
    found = {
        "a node without a key": (ask("nokey"), 401, token),
        "a target of another host": (ask("a", **on("old")), 409, other_host),
        "a target of another host, a new node": (ask("n1", **on("old")), 409, other_host),
        "a target of another host, take": (ask("a", **on("old", take_route=True)), 409, other_host),
        "NaN, a known node": (ask("a", '"capabilities": NaN'), 403, own),
        "NaN, a new node": (ask("n2", '"other": NaN'), 401, token),
        "a list, a new node": (("n2", REGISTER, "[1]", None), 401, token),
        "remove": (("a", "/remove", json.dumps({"node": "c", "by": "a"})), 403, local_only()),
        "remove for good": (("a", "/remove", json.dumps({"node": "typed", "purge": True})), 403, local_only()),
        "remove, a list": (("a", "/remove", json.dumps({"node": ["c"]})), 403, local_only()),
        "restore": (("a", "/restore", json.dumps({"node": "x", "by": "a"})), 403, local_only()),
        "remove, no such node": (("a", "/remove", json.dumps({"node": "nobody"})), 403, local_only()),
    }
    for field in TEXTS:
        found |= {f"{field} is {raw}": (ask("a", f'"{field}": {raw}'), 400, no_text(field, received)) for raw, received in RAW}
        found[f"{field} is half a pair"] = (ask("a", f'"{field}": "\\ud83d"'), 400, no_text(field, None))
    found["release_host_id is half a pair"] = (ask("a", '"release_terminal_route": true, "release_host_id": "\\ud83d"'), 400, no_text("release_host_id", None))
    return found


def capabilities_kept(sides):
    """[(name, problem)] of capabilities: Rust keeps the JSON text it was sent, and Python the same value
    in its own spelling, or {} for a value that is empty. `/who` tells every node the text that is kept."""
    def kept(side, text):
        status, answer, _ = side.ask(ask("cap", f'"capabilities": {text}'))
        return [status, answer], next(n["capabilities"] for n in side.rows()["nodes"] if n["node_id"] == "cap")

    def told(side):
        _, body = side.side.get("b", "/who")
        return next(n["capabilities"] for n in body["nodes"] if n["node_id"] == "cap")

    found = []
    for text in capabilities():
        (python, theirs), (rust, ours) = (kept(side, text) for side in sides)
        problem = "" if python == rust and rust[0] == 200 else f"python {summary(python)}, rust {summary(rust)}"
        same = repr(json.loads(ours) or {}) == repr(json.loads(theirs))
        found.append((f"capabilities {text[:40]}", problem or ("" if ours == text.strip() and same else f"kept {ours[:80]!r}, Python {theirs[:80]!r}")))
        shown = [told(side) for side in sides]
        found.append((f"capabilities {text[:40]} in /who", "" if shown == [theirs, ours] else f"{shown}"[:200]))
    far = "[" * FAR_TOO_DEEP + "]" * FAR_TOO_DEEP
    answer, ours = kept(sides[1], far)
    found.append(("capabilities nested very deeply", "" if answer[0] == 200 and ours == far == told(sides[1]) else f"{summary(answer)}, kept {len(ours)} characters"))
    return found


def unread_bodies(sides):
    """[(name, problem)] of bodies without fields: both answer the same and change no row, and the
    log of Rust says why once, without what the body holds."""
    found, secret = [], "not-to-be-noted"
    bodies = {"no JSON": (secret, "not JSON text"), "a list": (f'["{secret}"]', "not a JSON object"), "empty": ("", None), "another node": (json.dumps({"node": "b", "from": "b", "tac": ""}), None)}
    for path in (REGISTER + "?x=not-to-be-noted", "/beat", "/send", "/tac_create"):
        for what, (body, why) in bodies.items():
            noted = len(sides[1].side.log().splitlines())
            python, rust = (side.ask(("a", path, body)) for side in sides)
            lines = [line for line in sides[1].side.log().splitlines()[noted:] if "the body is" in line]
            wanted = [f"[tabd] POST {path.partition('?')[0]}: the body is {why}; no field was read"] if why else []
            problem = "" if python == rust and rust[0] >= 400 and not rust[2] else f"python {summary(python)}, rust {summary(rust)}"
            found.append((f"{path.partition('?')[0]}, a body that is {what}", problem or ("" if lines == wanted else f"the log has {lines}")))
    if secret in sides[1].side.log():
        found.append(("the log holds a body", secret))
    return found


INTENDED_ROWS = f"""
UPDATE nodes SET node_pubkey = NULL WHERE node_id = 'nokey';
INSERT INTO tab_routes(node_id, adapter, target, host_id, registered_at, last_seen_at) VALUES ('b', 'iterm2', 'old', 'H2', 'x', 'x');
{ONE_PER_TARGET}
"""


def reasons(rust):
    """Why the log does not say what was wrong with a key, or ""."""
    log = rust.side.log()
    wanted = ("node=\"nokey\": node is registered but has no key; give it one with `tabd admin rotate-key`", 'node="n2": node is not registered')
    return "; ".join(f"the log has no {line!r}" for line in wanted if f"refused POST {REGISTER} {line}" not in log)


def otherwise(sides):
    """[(name, problem)] of part 3."""
    found = []
    answers = [side.ask(ask("a", kind=None)) for side in sides]
    kinds = [answer["msg"] for _, answer, _ in answers]
    stored = [next(n["kind"] for n in side.rows()["nodes"] if n["node_id"] == "a") for side in sides]
    found.append(("a kind that is null", "" if (kinds, stored) == (["registered a (None)", "registered a (generic)"], [None, "generic"]) else f"{kinds} {stored}"))
    for side in sides:
        side.run(f"INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{OPEN}', 'back', 'x'), ('{OPEN}', 'late', 'x')")
        side.asked = [side.ask(ask("back")), side.ask(ask("back"))]
    members = [{(m["tac_id"], m["member_node_id"]) for m in side.rows()["tac_members"]} for side in sides]
    noted = sides[1].side.log().count(f"{REGISTER} node=back: ended 1 tac memberships of this name")
    if sides[0].asked[0][:2] != sides[1].asked[0][:2] or members[0] - members[1] != {(OPEN, "back")} or members[1] - members[0] or noted != 1:
        found.append(("a name that was a member", f"{sides[1].asked}, only in Python {members[0] - members[1]}, noted {noted} times"))
    else:
        found.append(("a name that was a member", ""))
    refused = [side.post(*ask("late", take_route=True)) for side in sides]
    left = [any(m["member_node_id"] == "late" for m in side.rows()["tac_members"]) for side in sides]
    found.append(("a refused registration ends no membership", "" if refused[0] == refused[1] and all(left) else f"{refused} {left}"))
    return found


def commands(sides):
    """[(name, problem)] of part 4: what the client prints, its exit code and the rows."""
    lines = (
        ("--node", "fresh", "--kind", "claude"), ("--node", "fresh", "--kind", "codex"), ("--node", "fresh", "--kind", "claude", "--auto-enter", "off"), ("--node", "fresh", "--kind", "claude", "--release-terminal-route"),
        ("--node", "tool", "--kind", "script", "--program"), ("--node", "fresh", "--kind", "script", "--program"), ("--node", "x", "--kind", "claude"), ("--node", "b", "--kind", "claude", "--take-route"),
        ("--node", "p", "--kind", "script", "--program"), ("--node", "c", "--kind", "claude", "--release-terminal-route"),
    )
    found = []
    for side in sides:
        side.run("INSERT INTO tab_routes(node_id, adapter, target, host_id, registered_at, last_seen_at, auto_enter) VALUES ('c', 'iterm2', 't', 'H', 'x', 'x', 1)")
        side.side.world.running, side.side.world.epoch = True, int(time.time())
        side.side.world.client = sides[0].side.world.client
    for line in lines:
        seen = []
        for side in sides:
            result = side.side.world.run(harness.Step(("register", *line)))
            nodes = [{k: v for k, v in n.items() if k != "node_pubkey"} for n in side.rows()["nodes"]]
            found_now = json.loads(STAMP.sub(NOW, json.dumps(side.plain([result, nodes, side.rows()["tab_routes"]]), ensure_ascii=False)))
            seen.append([found_now[0], *(sorted(rows, key=json.dumps) for rows in found_now[1:])])
        found.append((f"tabc register {' '.join(line)}", "" if seen[0] == seen[1] else f"python {summary(seen[0])}\n      rust   {summary(seen[1])}"))
    return found


def races(rust):
    """[(name, problem)] of the registrations made at the same time."""
    found = []

    def expect(name, got, want):
        found.append((name, "" if got == want else f"wanted {want}, got {got}"))

    statuses = at_once(rust, [ask("n1", by=key, kind=key, **on(f"of {key}")) for key in RACED])
    rows = rust.rows()
    routes = [r["target"] for r in rows["tab_routes"] if r["node_id"] == "n1"]
    kept = [(KEYS.get(n["kind"]) == n["node_pubkey"], routes == [f"of {n['kind']}"]) for n in rows["nodes"] if n["node_id"] == "n1"]
    expect("one name with many keys", (statuses, kept), ([200] + [401] * (AT_ONCE - 1), [(True, True)]))
    statuses = at_once(rust, [ask(key, **on("raced")) for key in RACED])
    rows = rust.rows()
    owners = [r["node_id"] for r in rows["tab_routes"] if r["target"] == "raced"]
    expect("one terminal for many new nodes", (statuses, len(owners), [n["node_id"] for n in rows["nodes"] if n["node_id"] in RACED]), ([200] + [409] * (AT_ONCE - 1), 1, owners))
    statuses = at_once(rust, [ask("n2", instance_id=f"i{n}") for n in range(AT_ONCE)])
    expect("one new node many times", (statuses, sum(n["node_id"] == "n2" for n in rust.rows()["nodes"])), ([200] * AT_ONCE, 1))
    return found


def cut(number):
    return ask(f"cut{number}", **on(f"of {number}"))


def whole_node(rows, number):
    """Whether the node of `cut` is there, and why it is there in part, or ""."""
    name = f"cut{number}"
    node = any(n["node_id"] == name for n in rows["nodes"])
    route = any(r["node_id"] == name for r in rows["tab_routes"])
    member = any(m["member_node_id"] == name for m in rows["tac_members"])
    return node, "" if node == route != member else f"node {node}, route {route}, earlier membership {member}"


def main():
    python_build = harness.python_build("python", ROOT)
    rust_build = harness.Build("rust", (program("tabd"),), python_build.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-register-compare-") as work:
        work = os.path.realpath(work)
        harness.use_fake_tools(work, "#!/bin/sh\nexit 1\n")
        prepared = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION)
        make_keys(prepared.home)

        def sides(what):
            made = [Nodes(prepared, os.path.join(work, f"{what} {build.name}"), build, build is rust_build) for build in (python_build, rust_build)]
            for side in made:
                side.run("UPDATE nodes SET boot_at = '2026-01-01T00:00:00+00:00'")  # before the clocks of both
                rows = [(name, KEYS[name], "9999-01-01T00:00:00+00:00" if name == "newer" else None) for name in ("newer", "nokey", "typed", "r3")]
                for row in rows:
                    side.run("INSERT INTO nodes(node_id, node_pubkey, boot_at, kind, last_heartbeat_at, registered_at) VALUES (?, ?, ?, 'claude', 'x', 'x')", *row)
                side.run("UPDATE nodes SET is_program = 1 WHERE node_id = 'r3'")
                side.run("INSERT INTO tab_routes(node_id, adapter, target, host_id, registered_at, last_seen_at) VALUES ('r3', 'tmux', 'of a program', 'H1', 'x', 'x')")
            return made

        pair = sides("equal")
        with pair[0].side.serving(), pair[1].side.serving():
            found = equal_cases(pair, equal())
        pair = sides("intended")
        for side in pair:
            side.run(INTENDED_ROWS)
        with pair[0].side.serving(), pair[1].side.serving():
            found += intended_cases(pair, intended())
            found.append(("the log says why a key was refused", reasons(pair[1])))
        for part in (otherwise, capabilities_kept, unread_bodies, commands):
            pair = sides(part.__name__)
            with pair[0].side.serving(), pair[1].side.serving():
                found += part(pair)
        rust = sides("races")[1]
        with rust.side.serving():
            found += races(rust)
        rust = sides("killed")[1]
        rust.run("".join(f"INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{OPEN}', '{name}', 'x');" for name in CUT))
        found.append(("a server killed while it registers a node", killed(rust, cut, whole_node)))
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong, {len(intended())} intended differences")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
