#!/usr/bin/env python3
"""register --release-terminal-route: explicit release of this machine's terminal routes.

Contract:
  - Release revokes only this node's iterm2 and tmux routes on release_host_id.
  - A codex-queue route and a route on another machine stay active, auto_enter unchanged.
  - Release combined with auto_enter, route fields, program, take_route, or revoke_route
    is refused before any state changes, over HTTP as well as in the client.
  - A route-less registration without the flag keeps the stored route, whatever the
    environment says about where the process runs.
  - The client refuses when this process captured its own route, and treats a response
    without released_routes (an older tabd) as a failure.
Temp DB, own HTTP server, stubbed client transport. No live database or network.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="release_route_")
os.environ["TABC_DB"] = os.path.join(TMP, "t.db")
os.environ["TABC_HOME"] = TMP
sys.path.insert(0, ROOT)

import tabus  # noqa: E402
from tabus import cli as tabc  # noqa: E402
from tabus import daemon as tabd  # noqa: E402
from tabus import nodekey  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")
    if not cond:
        fails.append(name)


class QuietServer(tabd.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def post(port, node, keypath, payload):
    """Signed POST /register → (status, body)."""
    body = json.dumps(payload, ensure_ascii=False)
    ts = str(int(time.time()))
    canon = nodekey.canonical_request(node, "POST", "/register", body, ts)
    sig = nodekey.b58encode(nodekey.sign(canon, keypath))
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/register",
        data=body.encode(),
        method="POST",
        headers={"X-Node": node, "X-Node-Ts": ts, "X-Node-Sig": sig, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except (ValueError, OSError):
            return e.code, {}


def route(node):
    """node → (adapter, host_id, auto_enter, revoked_at) or None."""
    con = tabus.connect()
    try:
        r = con.execute(
            "SELECT adapter, host_id, auto_enter, revoked_at FROM tab_routes WHERE node_id=?", (node,)
        ).fetchone()
        return (r["adapter"], r["host_id"], r["auto_enter"], r["revoked_at"]) if r else None
    finally:
        con.close()


HOST = "host-A"
OTHER = "host-B"

tabd.init_extras()
keys = {}


def key(node):
    """node → (key path, public key), created once."""
    if node not in keys:
        kp = nodekey.key_path(node)
        keys[node] = (kp, nodekey.public_key_b58(kp))
    return keys[node]


def setup_route(port, node, adapter, target, host):
    """Register node with a verified route and auto_enter on, over HTTP."""
    kp, pub = key(node)
    code, body = post(
        port,
        node,
        kp,
        {
            "node": node,
            "kind": "claude",
            "pubkey": pub,
            "adapter": adapter,
            "target": target,
            "host_id": host,
            "route_verified": True,
            "auto_enter": True,
        },
    )
    check(f"setup {node} {adapter}@{host} (200)", code == 200, str(body))


def release(port, node, **extra):
    """Route-less register of node with the release fields plus extra → (status, body)."""
    kp, pub = key(node)
    payload = {"node": node, "kind": "claude", "pubkey": pub, "release_terminal_route": True, "release_host_id": HOST}
    payload.update(extra)
    for k, v in list(payload.items()):
        if v is DROP:
            del payload[k]
    return post(port, node, kp, payload)


DROP = object()

server = QuietServer(("127.0.0.1", 0), tabd.BusHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    port = server.server_port

    # 1. iterm2 route on this machine is released.
    setup_route(port, "rel-iterm", "iterm2", "w0t1p0:GUID-1", HOST)
    code, body = release(port, "rel-iterm")
    check("iterm2 here: 200 with released_routes [iterm2]", code == 200 and body.get("released_routes") == ["iterm2"], str(body))
    check("iterm2 here: route revoked", route("rel-iterm")[3] is not None)
    check("iterm2 here: message names the release", "terminal route released: iterm2" in str(body.get("msg")))

    # 2. tmux route on this machine is released.
    setup_route(port, "rel-tmux", "tmux", "/tmp/tmux-1/default:%3", HOST)
    code, body = release(port, "rel-tmux")
    check("tmux here: released_routes [tmux]", code == 200 and body.get("released_routes") == ["tmux"], str(body))
    check("tmux here: route revoked", route("rel-tmux")[3] is not None)

    # 3. codex-queue route is kept, auto_enter unchanged.
    setup_route(port, "rel-codex", "codex-queue", "thread-123", HOST)
    code, body = release(port, "rel-codex")
    check("codex-queue: 200 with released_routes []", code == 200 and body.get("released_routes") == [], str(body))
    check("codex-queue: route active, auto_enter still 1", route("rel-codex") == ("codex-queue", HOST, 1, None))
    check("codex-queue: message says none", "terminal route released: none" in str(body.get("msg")))

    # 4. iterm2 route on another machine is kept, auto_enter unchanged.
    setup_route(port, "rel-other", "iterm2", "w0t1p0:GUID-2", OTHER)
    code, body = release(port, "rel-other")
    check("other host: released_routes []", code == 200 and body.get("released_routes") == [], str(body))
    check("other host: route active, auto_enter still 1", route("rel-other") == ("iterm2", OTHER, 1, None))

    # 5. Without the flag a route-less registration keeps the stored route.
    setup_route(port, "rel-none", "iterm2", "w0t1p0:GUID-3", HOST)
    kp, pub = key("rel-none")
    code, body = post(port, "rel-none", kp, {"node": "rel-none", "kind": "claude", "pubkey": pub})
    check("no flag: 200 and no released_routes field", code == 200 and "released_routes" not in body, str(body))
    check("no flag: route active, auto_enter still 1", route("rel-none") == ("iterm2", HOST, 1, None))

    # 6. Refused combinations: each hits its named refusal and leaves the route unchanged.
    setup_route(port, "rel-guard", "iterm2", "w0t1p0:GUID-4", HOST)
    combo = "release_terminal_route cannot be combined"
    revoke = dict(revoke_route=True, revoke_adapter="iterm2", revoke_target="w0t1p0:GUID-8", revoke_host_id=HOST)
    refused = [
        ("auto_enter false", dict(auto_enter=False), combo),
        ("auto_enter true", dict(auto_enter=True), "auto_enter requires a complete terminal route"),
        ("adapter", dict(adapter="iterm2", target="w0t1p0:GUID-9", host_id=HOST), combo),
        ("host_id alone", dict(host_id=HOST), combo),
        ("revoke_route", revoke, combo),
        ("missing release_host_id", dict(release_host_id=DROP), "requires release_host_id"),
        ("empty release_host_id", dict(release_host_id=""), "requires release_host_id"),
        ("release_host_id number", dict(release_host_id=5), "release_host_id must be a JSON string"),
        ("release flag string", dict(release_terminal_route="true"), "release_terminal_route must be a JSON boolean"),
        ("release_host_id without flag", dict(release_terminal_route=DROP), "requires release_terminal_route=true"),
        ("release_host_id with flag false", dict(release_terminal_route=False), "requires release_terminal_route=true"),
    ]
    for label, extra, reason in refused:
        code, body = release(port, "rel-guard", **extra)
        check(f"refused: {label} (409, {reason})", code == 409 and reason in str(body.get("msg")), str(body))
        check(f"refused: {label} leaves route unchanged", route("rel-guard") == ("iterm2", HOST, 1, None))

    # 7. A new program node with the release flag is refused by the release guard.
    code, body = release(port, "rel-prog", program=True)
    check("refused: new program node (409, combo)", code == 409 and combo in str(body.get("msg")), str(body))
    con = tabus.connect()
    try:
        prog_row = con.execute("SELECT 1 FROM nodes WHERE node_id=?", ("rel-prog",)).fetchone()
    finally:
        con.close()
    check("refused: new program node is not registered", prog_row is None)
finally:
    server.shutdown()
    server.server_close()


# Client side: stub transport and route capture.
sent = []
reply = {}


def fake_call(method, path, payload, node=None):
    sent.append(dict(payload))
    r = {"ok": True, "msg": f"registered {payload['node']}", "auto_enter_policy": "preserve-same-route"}
    r.update(reply)
    return 200, r


tabc.call = fake_call
tabc._user_email = lambda: None
tabc._host_id = lambda: "HID"
tabc._nodekey = lambda: types.SimpleNamespace(key_path=lambda n: f"/tmp/.k.{n}", public_key_b58=lambda p: "PUB")


def run_client(capture=(None, None), **kw):
    """fn_register with the given args → (exit code or None, stdout)."""
    tabc._capture_route = lambda: capture
    args = dict(node="cli-node", kind="claude", program=None, take_route=False, auto_enter=None,
                codex_queue=False, release_terminal_route=True)
    args.update(kw)
    out = io.StringIO()
    code = None
    with contextlib.redirect_stdout(out):
        try:
            tabc.fn_register(types.SimpleNamespace(**args))
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


sent.clear()
reply.clear()
reply["released_routes"] = ["iterm2"]
code, out = run_client()
p = sent[-1] if sent else {}
check("client: sends release flag and host id", p.get("release_terminal_route") is True and p.get("release_host_id") == "HID")
check("client: sends no auto_enter and no route fields", not ({"auto_enter", "adapter", "target", "host_id"} & set(p)))
check("client: success exits normally", code is None, out)

for label, extra in [
    ("--auto-enter off", dict(auto_enter="off")),
    ("--auto-enter on", dict(auto_enter="on")),
    ("--take-route", dict(take_route=True)),
    ("--codex-queue", dict(codex_queue=True, kind="codex")),
    ("--program", dict(program="")),
]:
    sent.clear()
    code, out = run_client(**extra)
    check(
        f"client: {label} refused before sending (exit 2)",
        code == 2 and not sent and "--release-terminal-route cannot be combined" in out,
        out,
    )

sent.clear()
code, out = run_client(capture=("iterm2", "w0t1p0:GUID-X"))
check(
    "client: own captured route refuses release before sending",
    code == 2 and not sent and "this process has its own route" in out,
    out,
)

sent.clear()
reply.clear()
code, out = run_client()
check("client: older tabd without released_routes is a failure (exit 1, release unknown)", code == 1 and "unknown" in out, out)

sent.clear()
reply.clear()
os.environ["CLAUDE_CODE_ENTRYPOINT"] = "claude-desktop"
code, out = run_client(release_terminal_route=False)
p = sent[-1] if sent else {}
check(
    "client: without the flag no release field is sent, whatever the environment says",
    "release_terminal_route" not in p and "release_host_id" not in p,
)

# Release set = the adapters route capture can produce, from one source.
from tabus import bus as tabus_bus  # noqa: E402
from tabus import route_capture  # noqa: E402

check("bus uses route_capture.TERMINAL_ADAPTERS", tabus_bus.TERMINAL_ADAPTERS is route_capture.TERMINAL_ADAPTERS)
declared = {v for k, v in vars(route_capture).items() if k.endswith("_ADAPTER") and isinstance(v, str)}
check("every *_ADAPTER constant is in TERMINAL_ADAPTERS", declared == set(route_capture.TERMINAL_ADAPTERS), str(declared))
captured = set()
for env in (
    {"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%3"},
    {"ITERM_SESSION_ID": "w0t1p0:GUID-Z"},
):
    d = route_capture.inspect_route(env, terminal_tty=lambda: "ttys009", route_tty=lambda a, t: "ttys009")
    captured.add(d.adapter)
check(
    "adapters captured from tmux and iTerm2 environments equal TERMINAL_ADAPTERS",
    captured == set(route_capture.TERMINAL_ADAPTERS),
    str(captured),
)

print(f"\n{'FAIL' if fails else 'ALL PASS'} — {len(fails)} failing")
sys.exit(1 if fails else 0)
