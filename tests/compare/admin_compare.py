#!/usr/bin/env python3
"""Compare what the person who runs a server may do: the functions of Python's bus, and `tabd admin`
and its socket.

1. The same actions, one after the other: the sentences, and the rows each one changed. A refusal
   changes none. A sentence of Python that names `tabm` names `tabd admin` in Rust. Rust notes who
   asked as `local-admin:` and the name given; Python is given that.
2. A purge ends the memberships of the name, which Python leaves.
3. What only Rust has: `add-member`, and what the socket refuses.
4. The command: what it prints, and its exit code.
5. Where the socket is: its mode, one that was left, a file that is none, a path that is too long, a
   second server in the same directory, a line that does not come, a server that is not there, and one
   whose answer is lost.

A time of a server's own clock is written as <now>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/admin_compare.py
"""

import contextlib
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time

import harness
import server_harness
from cases_send import PREPARATION
from python_side import bus, nodekey
from reads_compare import summary
from rust_probe import ROOT, program
from serve_compare import started
from tac_write_compare import AT_ONCE, BARE, EXIT_OK, EXIT_UNMEASURED, EXIT_WRONG, MISSING, OPEN, RAW, SAID_MOST, THIRD, Changes, no_text

SOCKET = "admin.sock"
LINE_MOST = 64 * 1024
READ_SEC, SLACK_SEC, LIMIT_SEC = 3, 1.5, 40
SHORT = "/tmp"  # a directory with a short path
KEY_A, KEY_B = (nodekey.b58encode(bytes([n]) * 32) for n in (7, 9))
NOT_SENT, UNKNOWN = "Nothing was done.", "The outcome is unknown; check the log of tabd before asking again."
SAID = {"plain": "alice", "none": None, "empty": "", "hidden": "b\n\u202e\\", "long": "z" * (SAID_MOST + 1)}
NOTED = {"plain": "alice", "none": "", "empty": "", "hidden": "b\\u{000A}\\u{202E}\\\\", "long": "z" * SAID_MOST + "…"}
SEED = f"""
INSERT INTO nodes(node_id, last_heartbeat_at, registered_at, node_pubkey) VALUES ('new', 'x', 'x', NULL), ('new2', 'x', 'x', '{KEY_A}'), ('new3', 'x', 'x', ''), ('routed', 'x', 'x', NULL), ('shut', 'x', 'x', NULL);
INSERT INTO tab_routes(node_id, adapter, target, host_id, registered_at, last_seen_at, revoked_at) VALUES ('routed', 'tmux', 't', 'H', 'x', 'x', 'x');
INSERT INTO mailbox_opens(node, opened_at) VALUES ('new', 'x'), ('b', 'x');
INSERT INTO removed_nodes(node_id, removed_at) VALUES ('gone', 'x'), ('shut', 'x');
"""


def talk(home, raw, end=True):
    """The JSON a server answers these bytes with on its socket, or None when it hangs up."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(LIMIT_SEC)
        s.connect(os.path.join(home, SOCKET))
        s.sendall(raw)
        if end:
            with contextlib.suppress(OSError):  # it has answered and hung up
                s.shutdown(socket.SHUT_WR)
        got = b""
        with contextlib.suppress(ConnectionResetError):
            while more := s.recv(65536):
                got += more
    if not got:
        return None
    if got.count(b"\n") != 1 or not got.endswith(b"\n"):
        raise harness.Unmeasured(f"not one line: {got[:200]}")
    return json.loads(got)


class Admin(Changes):
    """A ledger of one build and who changes it: Python's functions, or the socket of the server."""

    def __init__(self, *given):
        super().__init__(*given)
        self.side.window = lambda: (self.side.began - SLACK_SEC, time.time() + SLACK_SEC)

    def act(self, action, node, by, key=None):
        """[whether it was done, the sentence, {table that changed: its rows}]"""
        before = self.rows()
        if self.side.rust:
            said = {"action": action, "node": node, "by": by, **({"pubkey": key} if action == "rotate-key" else {})}
            answer = talk(self.side.world.home, json.dumps({k: v for k, v in said.items() if v is not None}).encode() + b"\n")
            done, sentence = answer.get("ok"), answer.get("msg", answer)
        else:
            done, sentence = self.python(action, node, by, key)
        after = self.rows()
        changed = {table: sorted(self.plain(after[table]), key=json.dumps) for table in after if after[table] != before[table]}
        return [done, sentence, changed]

    def python(self, action, node, by, key):
        with contextlib.closing(sqlite3.connect(self.side.world.db)) as con:
            con.row_factory = sqlite3.Row
            if action == "rotate-key":
                return bus.bus_rotate_key(con, node, key, by)
            if action == "enable":
                return bus.bus_restore(con, node, by)
            done, sentence = bus.bus_remove(con, node, action == "purge", by)
            return done, sentence.replace("tabm enable --node <actor> --target <disabled-node>", f"tabd admin enable --node {node}").replace("drop --purge", "use tabd admin disable")


def actions():
    """{name: (action, node, who asks, key)} in the order they are done."""
    found = {
        "disable": ("disable", "a", "plain"), "disable again": ("disable", "a", "plain"), "disable one shut out before": ("disable", "x", "plain"), "enable": ("enable", "a", "plain"), "enable again": ("enable", "a", "plain"),
        "purge with letters": ("purge", "a", "plain"), "purge with a delivery": ("purge", "b", "plain"), "purge with a letter it sent": ("purge", "c", "plain"), "purge with a route that was revoked": ("purge", "routed", "plain"),
        "purge": ("purge", "new", "plain"), "purge again": ("purge", "new", "plain"), "enable a purged one": ("enable", "new", "plain"), "disable a purged one": ("disable", "new", "plain"),
        "purge one that is shut out": ("purge", "shut", "plain"), "enable a name without a node": ("enable", "gone", "plain"), "disable a program": ("disable", "p", "plain"),
        "rotate": ("rotate-key", "a", "plain", KEY_A), "rotate to the same": ("rotate-key", "a", "plain", KEY_A), "rotate back": ("rotate-key", "a", "plain", KEY_B),
        "rotate a key two have": ("rotate-key", "b", "plain", KEY_B), "rotate, there was none": ("rotate-key", "routed", "plain", KEY_A), "rotate, it was empty": ("rotate-key", "new3", "plain", KEY_A),
        "rotate one that is shut out": ("rotate-key", "x", "plain", KEY_A),
    }
    for how, key in {"empty": "", "blank": " ", "short": "abc", "long": KEY_A + "1", "zeros": "1" * 32, "33 zeros": "1" * 33, "another alphabet": "0" * 44, "not ASCII": "é" * 32, "spaces around": f" {KEY_A}"}.items():
        found[f"rotate, a key that is {how}"] = ("rotate-key", "c", "plain", key)
        found[f"rotate an unknown node, a key that is {how}"] = ("rotate-key", "nobody", "plain", key)
    for action in ("disable", "enable", "purge", "rotate-key"):
        for how, node in {"empty": "", "unknown": "nobody", "blank": " ", "another case": "A", "not ASCII": "é'\"", "no name for a node": "a:b"}.items():
            found[f"{action}, the node is {how}"] = (action, node, "plain", KEY_A)
    for how in SAID:
        found |= {f"disable, by {how}": ("disable", "c", how), f"enable, by {how}": ("enable", "c", how)}
        if SAID[how]:
            found[f"rotate, by {how}"] = ("rotate-key", "d", how, nodekey.b58encode(how.encode().ljust(32, b"k")))
    found["purge, by nobody"] = ("purge", "new2", "none")
    return found


def same(sides):
    """[(name, problem)] of part 1."""
    found, done = [], 0
    for name, (action, node, by, *key) in actions().items():
        python = sides[0].act(action, node, f"local-admin:{NOTED[by]}", *key)
        rust = sides[1].act(action, node, SAID[by], *key)
        problem = "" if python == rust else f"python {summary(python)}\n      rust   {summary(rust)}"
        if not problem and not python[0] and python[2]:
            problem = f"a refusal changed {list(python[2])}"
        done += python[0]
        found.append((name, problem))
    if done < len(found) / 4:
        raise harness.Unmeasured(f"only {done} of {len(found)} actions were done")
    return found


def purged_members(sides):
    """[(name, problem)] of part 2."""
    left = []
    for side in sides:
        side.run(f"INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{OPEN}', 'new', 'x'), ('{THIRD}', 'new', 'x'), ('{OPEN}', 'routed', 'x')")
        refused, purged = side.act("purge", "routed", "me"), side.act("purge", "new", "me")
        if refused[0] or not purged[0]:
            raise harness.Unmeasured(f"{refused} {purged}")
        left.append({(m["tac_id"], m["member_node_id"]) for m in side.rows()["tac_members"]})
    noted = sides[1].side.log().count("purge node=new: ended 2 tac memberships of this name")
    good = left[0] - left[1] == {(OPEN, "new"), (THIRD, "new")} and not left[1] - left[0] and (OPEN, "routed") in left[1] and noted == 1
    return [("a purge ends the memberships of the name and no other", "" if good else f"only in Python {left[0] - left[1]}, only in Rust {left[1] - left[0]}, noted {noted}")]


class Lines:
    """Lines sent to the socket of a server, and what came of each."""

    def __init__(self, rust):
        self.rust, self.home, self.found = rust, rust.side.world.home, []

    def expect(self, name, said, wanted, adds=None):
        """`said`: the fields of a line or its bytes; `adds`: the row of members it makes."""
        before = self.rust.rows()
        got = talk(self.home, said if isinstance(said, bytes) else json.dumps(said).encode() + b"\n")
        after = self.rust.rows()
        added = [m for m in after.pop("tac_members") if m not in before["tac_members"]]
        before.pop("tac_members")
        rows = [(m["tac_id"], m["member_node_id"], m["added_by"]) for m in added]
        good = got == wanted and rows == ([adds] if adds else []) and after == before
        self.found.append((name, "" if good else f"wanted {summary(wanted)}, got {summary(got)}, added {rows}, other rows {'the same' if after == before else 'changed'}"))


def no(sentence, **more):
    return {"ok": False, "msg": sentence, **more}


def first_members(rust):
    """[(name, problem)] of `add-member`, part 3."""
    lines = Lines(rust)
    expect, found, home = lines.expect, lines.found, lines.home
    add = {"action": "add-member", "tac": BARE, "node": "c", "by": "alice"}
    not_found = {"code": "TAC_NOT_FOUND", "message": "no tac carries this identifier, name or previous identifier", "retry": "never"}
    for how, tac in {"missing": MISSING, "a name": "bare", "blank": " "}.items():
        expect(f"add-member, the tac is {how}", {**add, "tac": tac}, no(f"no such tac: {tac}", **not_found, details={"field": "tac", "given": tac}))
    for what in ({"tac": ""}, {"node": ""}, {"tac": None}, {"node": None}):
        expect(f"add-member, {what}", {**add, **what}, no("tac_id and node are required"))
    expect("add-member, an unknown node", {**add, "node": "nobody"}, no("unregistered node: nobody"))
    expect("add-member, a removed node", {**add, "node": "x"}, no("a removed node cannot be added: x (restore it first)"))
    expect("add-member, to one with members", {**add, "tac": THIRD}, no(f"{THIRD} has 2 active member(s); ask one of them to add c"))
    expect("add-member, one of them", {**add, "tac": THIRD, "node": "a"}, no(f"{THIRD} has 2 active member(s); ask one of them to add a"))
    expect("add-member", add, {"ok": True, "msg": f"{BARE} ← c"}, (BARE, "c", "local-admin:alice"))
    expect("add-member again", add, no(f"{BARE} has 1 active member(s); ask one of them to add c"))
    rust.run(f"DELETE FROM tac_members WHERE tac_id = '{THIRD}' AND member_node_id != 'x'")
    expect("add-member, only a removed one is left", {**add, "tac": THIRD, "by": None}, {"ok": True, "msg": f"{THIRD} ← c"}, (THIRD, "c", "local-admin:"))
    rust.run(f"DELETE FROM tac_members WHERE tac_id = '{BARE}'")
    raced = [json.dumps({**add, "node": node}).encode() + b"\n" for node in "abcd" * (AT_ONCE // 4)]
    answers = []
    threads = [threading.Thread(target=lambda line=line: answers.append(talk(home, line)["ok"])) for line in raced]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    members = sum(m["tac_id"] == BARE for m in rust.rows()["tac_members"])
    found.append(("many first members at once", "" if (sum(answers), len(answers), members) == (1, AT_ONCE, 1) else f"{sum(answers)} of {len(answers)} done, {members} members"))

    noted = [line for line in rust.side.log().splitlines() if line.startswith("[tabd] add-member ")]
    found.append(("the log says who asked", "" if f"[tabd] add-member signer=local-admin:alice tac={BARE} node=c" in noted and len(noted) == 3 else f"{noted}"))
    return found


def lines_refused(rust):
    """[(name, problem)] of what the socket refuses, part 3."""
    lines = Lines(rust)
    expect, found, home = lines.expect, lines.found, lines.home
    needs = {"disable": {"node": "a"}, "enable": {"node": "x"}, "purge": {"node": "a"}, "rotate-key": {"node": "a", "pubkey": KEY_A}, "add-member": {"tac": BARE, "node": "c"}}
    for action, fields in needs.items():
        for field in (*fields, "by"):
            for raw, received in (*RAW, ('"\\ud83d"', None)):
                line = json.dumps({"action": action, "by": "alice", **fields})[:-1] + f', "{field}": {raw}}}\n'
                expect(f"{action}, {field} is {raw}", line.encode(), no_text(field, received))
    for how, by in {"no": {}, "null": {"by": None}, "empty": {"by": ""}}.items():
        expect(f"rotate-key, {how} by", {"action": "rotate-key", "node": "a", "pubkey": KEY_A, **by}, no("by is required"))
    expect("an unknown action", {"action": "remove", "node": "a"}, no("unknown action: remove"))
    for how, line in {"no action": b"{}", "action null": b'{"action": null}', "action a number": b'{"action": 5}'}.items():
        expect(how, line + b"\n", no("action is required"))
    for how, line in {"not JSON": b"disable a", "empty": b"", "NaN": b'{"action": NaN}', "not UTF-8": b'{"action": "\xff"}'}.items():
        expect(f"a line that is {how}", line + b"\n", no("the line is not JSON text"))
    expect("a line that is a list", b'["disable"]\n', no("the line is not a JSON object"))
    disable = json.dumps({"action": "enable", "node": "nobody"}).encode()
    absent = no("unregistered node: nobody — purged, or never registered")
    expect("a second line is not read", disable + b"\n" + json.dumps({"action": "disable", "node": "a"}).encode() + b"\n", absent)
    expect("the longest line", disable.ljust(LINE_MOST) + b"\n", absent)
    expect("a longer line", disable.ljust(LINE_MOST + 1) + b"\n", no(f"the line is longer than {LINE_MOST} bytes"))
    expect("a line without an end", disable, None)
    began = time.monotonic()
    with socket.socket(socket.AF_UNIX) as slow:
        slow.connect(os.path.join(home, SOCKET))
        slow.sendall(disable)
        expect("a line beside a slow one", disable + b"\n", absent)
        quick = time.monotonic() - began
        slow.settimeout(LIMIT_SEC)
        try:
            got = slow.recv(9)
        except TimeoutError:
            got = b"it is still read"
    took = time.monotonic() - began
    found.append(("a slow line is dropped", "" if got == b"" and quick < 1 and READ_SEC - 0.1 < took < READ_SEC + SLACK_SEC else f"{got}, {quick:.1f} s, {took:.1f} s"))
    return found


def command(world, *line):
    """(exit code, output, errors) of `tabd admin` with these arguments."""
    ran = subprocess.run([*world.server.tabd, "admin", *line], env=world._env(world.server, "client", {}), capture_output=True, text=True, timeout=LIMIT_SEC)
    return ran.returncode, ran.stdout, ran.stderr


def commands(rust):
    """[(name, problem)] of part 4."""
    world, found = rust.side.world, []

    def expect(line, code, words):
        got = command(world, *line)
        shown, empty = (got[2], got[1]) if code else (got[1], got[2])
        found.append((f"tabd admin {' '.join(line)}", "" if got[0] == code and words in shown and not empty else f"wanted {code} with {words!r}: {got}"))

    expect(("disable", "--node", "a", "--by", "alice", "--yes"), 0, "removed a: blocked from who")
    expect(("enable", "--node=a"), 0, "restored a: active again")
    expect(("purge", "--node", "new", "--yes"), 0, "purged new")
    expect(("rotate-key", "--node", "a", "--pubkey", KEY_A, "--by", "alice"), 0, "rotated a: pubkey")
    expect(("add-member", "--tac", BARE, "--node", "c"), 0, f"{BARE} ← c")
    expect(("enable", "--node", "nobody"), 1, "failed: unregistered node: nobody")
    expect(("add-member", "--tac", MISSING, "--node", "c"), 1, f"failed: no such tac: {MISSING}")
    expect(("disable", "--node", "a"), 2, "pass --yes to confirm")
    expect(("rotate-key", "--node", "a", "--pubkey", KEY_A), 2, "required: --by")
    expect(("remove", "--node", "a"), 2, "unknown admin action: remove")
    expect((), 2, "an admin action is required")
    by = [row["rotated_by"] for row in rust.rows()["key_rotations"]] + [row["removed_by"] for row in sorted(rust.rows()["removals"], key=lambda row: row["id"])][-3:]
    found.append(("who asked by the command", "" if by == ["local-admin:alice", "local-admin:alice", "local-admin:", "local-admin:"] else f"{by}"))
    with contextlib.closing(sqlite3.connect(world.db, isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        expect(("enable", "--node", "a"), 75, "failed: the ledger is busy; nothing was stored")
    return found


def lost_answers(work, tabd):
    """[(name, problem)] of a server that takes the whole line and answers with none, or not with
    all of it."""
    home, found = os.path.join(work, "lost"), []
    world = harness.World(work, harness.Build("rust", (tabd,), "", ROOT), None)
    world.home, world.port, world.db = home, 1, os.path.join(home, "tabus.db")
    os.makedirs(home, mode=0o700)
    for what, answer in {"no answer": b"", "a part of one": b'{"ok": tr', "no JSON": b"yes\n"}.items():
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(LIMIT_SEC)
            s.bind(os.path.join(home, SOCKET))
            s.listen()
            taken = []

            def once():
                with s.accept()[0] as stream:
                    taken.append(stream.makefile("rb").readline())
                    stream.sendall(answer)

            taking = threading.Thread(target=once)
            taking.start()
            code, out, err = command(world, "enable", "--node", "a")
            taking.join()
        os.remove(os.path.join(home, SOCKET))
        good = code == 1 and not out and UNKNOWN in err and NOT_SENT not in err and json.loads(taken[0])["action"] == "enable"
        found.append((f"the server gives {what}", "" if good else f"{code} {out} {err} {taken}"))
    return found


def places(work, tabd):
    """[(name, problem)] of part 5."""
    found = []

    def serve(home, name="tabus.db"):
        return started(tabd, home, os.path.join(home, name), server_harness.free_port())

    def expect(name, good, seen):
        found.append((name, "" if good else f"{seen}"))

    home = os.path.join(work, "place")
    path, ask = os.path.join(home, SOCKET), b'{"action": "enable", "node": "nobody"}\n'
    wanted = {"ok": False, "msg": "unregistered node: nobody — purged, or never registered"}
    with serve(home) as (code, log, process):
        seen = os.lstat(path)
        expect("the socket is for its owner only", code is None and stat.S_ISSOCK(seen.st_mode) and stat.S_IMODE(seen.st_mode) == 0o600 and stat.S_IMODE(os.stat(home).st_mode) == 0o700, oct(seen.st_mode))
        with serve(home, "other.db") as (code, log, _):
            expect("a second server leaves the socket of the first", code is None and "tabd admin is off: another tabd listens on it" in log and os.lstat(path).st_ino == seen.st_ino, log)
        try:
            answered = talk(home, ask)
        except ConnectionRefusedError as e:
            answered = f"{e}"
        expect("the first still answers", answered == wanted, answered)
        process.kill()
        process.wait()
    expect("a killed server leaves its socket", os.path.exists(path), "it is gone")
    world = harness.World(work, harness.Build("rust", (tabd,), "", ROOT), None)
    world.home, world.port, world.db = home, 1, os.path.join(home, "tabus.db")
    got = command(world, "enable", "--node", "a")
    expect("nobody listens on it", got[0] == 1 and NOT_SENT in got[2], got)
    with serve(home) as (code, log, _):
        expect("one that was left is opened anew", code is None and "admin is off" not in log and talk(home, ask) == wanted, log)
    for name, make in {
        "a file": lambda: open(path, "w", encoding="ascii").close(), "a directory": lambda: os.mkdir(path), "a link": lambda: os.symlink(os.path.join(home, "tabus.db"), path),
    }.items():
        with contextlib.suppress(FileNotFoundError):
            (os.rmdir if os.path.isdir(path) and not os.path.islink(path) else os.remove)(path)
        make()
        before = os.lstat(path)
        with serve(home) as (code, log, _):
            after = os.lstat(path)
            expect(f"{name} in its place is kept", code is None and "listening" in log and "tabd admin is off: a file that is no socket has its name" in log and (before.st_ino, before.st_mode) == (after.st_ino, after.st_mode), log)
    long = os.path.join(work, "l" * 100)
    with serve(long) as (code, log, _):
        expect("a path too long for a socket", code is None and "listening" in log and "tabd admin is off: " in log and not os.path.exists(os.path.join(long, SOCKET)), log)
        world.home = long
        got = command(world, "enable", "--node", "a")
        expect("the command says so", got[0] == 1 and NOT_SENT in got[2], got)
    return found


def main():
    python_build = harness.python_build("python", ROOT)
    rust_build = harness.Build("rust", (program("tabd"),), python_build.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-a-", dir=SHORT) as work:
        work = os.path.realpath(work)
        prepared = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION)

        def sides(what):
            made = [Admin(prepared, os.path.join(work, f"{what} {build.name}"), build, build is rust_build) for build in (python_build, rust_build)]
            for side in made:
                side.run(SEED)
            return made

        found = []
        for part in (same, purged_members):
            pair = sides(part.__name__)
            with pair[1].side.serving():
                found += part(pair)
        for part in (first_members, lines_refused, commands):
            rust = sides(part.__name__)[1]
            with rust.side.serving():
                found += part(rust)
        found += places(work, program("tabd")) + lost_answers(work, program("tabd"))
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"WRONG  {name}: {problem}")
    print(f"RESULT: {len(found)} checks, {len(wrong)} wrong")
    return EXIT_WRONG if wrong else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (harness.Unmeasured, OSError, subprocess.TimeoutExpired) as e:
        print(f"NOT MEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
