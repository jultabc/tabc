#!/usr/bin/env python3
"""Compare how the Python and the Rust tabd change tacs.

1. Which texts can be a name: every character in two places, and texts of other kinds.
2. The same requests to both, one after the other, on a ledger whose tacs are converted and on
   one with tacs of older versions: the answers, and the rows each request changed. A refusal
   changes none. Rust makes the node that creates a tac its first member; the comparison adds
   that row to the ledger of the Python server.
3. INTENDED: what Rust refuses on purpose where Python makes the change. It changes no row.
4. Who made a change: Rust writes the node that signed, whatever the request says, and notes in
   its log what the request says.
5. The `tac` commands of the client, against both servers.
6. Many changes at the same time, and a server killed while it makes them.

An id the server chose is written as <new n>, a time of a server's own clock as <now>.

Every ledger is made in a new temporary directory. Exit codes: 0 all hold, 1 one of them does
not, 2 something could not be run.

Run: cargo build -p tabd -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/tac_write_compare.py
"""

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

import harness
from cases_send import PREPARATION
from python_side import tac_identity
from reads_compare import NOW, Side, at, summary
from rust_probe import ROOT, program, run_probe
from serve_compare import exchange, signed

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
UNICODE_OF_NAMES = "14.0.0"  # the version whose characters a name may hold
AT_ONCE, KILLS = 20, 100
SAID_MOST = 200  # how many characters of what a request says of its maker the log keeps
OPEN, SHUT, OTHER, THIRD, BARE, FOURTH = (f"{n * 8}-0000-4000-8000-000000000000" for n in "567abc")
MISSING = "99999999-0000-4000-8000-000000000000"
LOST = "88888888-0000-4000-8000-000000000000"  # no tac, but rows of members
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")
CREATE, ADD, REMOVE, RENAME, CLOSE, LINK = (f"/tac_{verb}" for verb in ("create", "add", "remove", "rename", "close", "link"))
# a, b and x (removed) are members of each tac but `other`, which has a alone, and `bare`, which
# has none.
SEED = f"""
INSERT INTO tacs(tac_id, name, name_key, label, created_at, closed_at) VALUES
    ('{OPEN}', 'open', 'open', 'what for', '{at("08:00:00")}', NULL),
    ('{SHUT}', 'shut', 'shut', NULL, '{at("08:00:00")}', '{at("09:00:00")}'),
    ('{OTHER}', 'Straße', 'strasse', NULL, '{at("08:00:00")}', NULL),
    ('{THIRD}', 'third', 'third', NULL, '{at("08:00:00")}', NULL),
    ('{BARE}', 'bare', 'bare', NULL, '{at("08:00:00")}', NULL),
    ('{FOURTH}', 'fourth', 'fourth', NULL, '{at("08:00:00")}', NULL);
INSERT INTO tac_members(tac_id, member_node_id, added_at)
    SELECT tac_id, node_id, 'x' FROM tacs, nodes WHERE tac_id IN ('{OPEN}', '{SHUT}', '{THIRD}', '{FOURTH}') AND node_id IN ('a', 'b', 'x');
INSERT INTO tac_members(tac_id, member_node_id, added_at) VALUES ('{OTHER}', 'a', 'x'), ('{OPEN}', 'ghost', 'x'), ('{LOST}', 'a', 'x'), ('{LOST}', 'b', 'x');
"""


def names():
    """Texts that may be a name or not: every character at the end and in the middle of one."""
    characters = [chr(c) for c in range(sys.maxunicode + 1) if not 0xD800 <= c < 0xE000]
    return [f"a{c}" for c in characters] + [f"a{c}b" for c in characters] + ["", " ", "\u3000", "\x1f", " a ", "\u3000a b\n", "\x1ca", "a  b", "a\u200b"]


def name_problem(work):
    """Why the two do not refuse the same texts for the same reasons, or "". None where this
    Python has the characters of another Unicode version."""
    if unicodedata.unidata_version != UNICODE_OF_NAMES:
        print(f"NOT COMPARED  which characters a name may hold: this Python knows Unicode {unicodedata.unidata_version}, not {UNICODE_OF_NAMES}")
        return None
    path, asked = os.path.join(work, "names.json"), names()
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(asked, fh, ensure_ascii=False)
    code, out, err = run_probe(["name-refusals", "--names", path])
    if code:
        raise harness.Unmeasured(f"the probe ended with {code}: {err}")
    got = json.loads(out)
    if len(got) != len(asked):
        return f"{len(asked)} texts, {len(got)} answers"
    wrong = [(name, why) for name, why in zip(asked, got) if why != tac_identity.check_name(name)]
    return f"{len(wrong)} of {len(asked)} differ, the first {ascii(wrong[0])}" if wrong else ""


def ask(node, path, raw="", /, **fields):
    """(signer, path, JSON) of a request that says `node` makes the change; `raw` is more JSON at
    the end, where a name written again counts."""
    text = json.dumps({"by": node, **fields}, ensure_ascii=False)
    return node, path, text if not raw else f"{text[:-1]}, {raw}}}"


def converted_cases():
    """{name: request} in the order they are asked."""
    found = {
        "create": ask("a", CREATE, tac="New Tac", label="for this"), "create, no label": ask("b", CREATE, tac="Café"),
        "create, label empty": ask("a", CREATE, tac="empty label", label=""), "create, label null": ask("a", CREATE, tac="null label", label=None),
        "create, spaces around": ask("a", CREATE, tac=" \u3000 around \n"), "create, an emoji": ask("c", CREATE, tac="🐳 고래"),
        "create by a program": ask("p", CREATE, tac="by a program"), "create, a label of any text": ask("a", CREATE, tac="labelled", label=" \n'x' | \u202e"),
        "create, an unknown field": ask("a", CREATE, tac="unknown field", other=1),
        "create, the name taken": ask("a", CREATE, tac="new tac"), "create, another form of a name": ask("a", CREATE, tac="CAFE\u0301"),
        "create, folded the same": ask("a", CREATE, tac="STRASSE"), "create, the name of a closed one": ask("a", CREATE, tac="shut"),
        "create, the name of a node": ask("a", CREATE, tac="b"), "create, a removed node's name": ask("a", CREATE, tac=" x "),
        "create, a node's name in upper case": ask("a", CREATE, tac="B"), "create, an id as the name": ask("a", CREATE, tac=OPEN),
        "create, blank": ask("a", CREATE, tac=" "), "create, a tab inside": ask("a", CREATE, tac="a\tb"), "create, a wide space": ask("a", CREATE, tac="a\u3000b"),
        "create, a hidden mark": ask("a", CREATE, tac="a\u200bb"), "create, a newer letter": ask("a", CREATE, tac="a\u1c89"),
        "create, empty": ask("a", CREATE, tac=""), "create, no name": ask("a", CREATE), "create, null": ask("a", CREATE, tac=None),
        "create, not JSON": ("a", CREATE, "hello"), "create, a list": ("a", CREATE, "[1]"), "create, no body": ("a", CREATE, ""),
        "add": ask("a", ADD, tac=OPEN, node="c"), "add again": ask("a", ADD, tac=OPEN, node="c"), "add by the one added": ask("c", ADD, tac=OPEN, node="d"),
        "add a program": ask("a", ADD, tac=OPEN, node="p"), "add to a closed one": ask("a", ADD, tac=SHUT, node="c"), "add itself again": ask("a", ADD, tac=OPEN, node="a"),
        "add a removed node": ask("a", ADD, tac=OTHER, node="x"), "add a removed member": ask("a", ADD, tac=OPEN, node="x"), "add an unknown node": ask("a", ADD, tac=OPEN, node="nobody"),
        "remove": ask("a", REMOVE, tac=OPEN, node="c"), "remove again": ask("a", REMOVE, tac=OPEN, node="c"), "remove a removed node": ask("a", REMOVE, tac=OPEN, node="x"),
        "remove one that is no node": ask("a", REMOVE, tac=OPEN, node="ghost"), "remove an unknown node": ask("a", REMOVE, tac=OPEN, node="nobody"),
        "remove itself": ask("d", REMOVE, tac=OPEN, node="d"), "remove from a closed one": ask("a", REMOVE, tac=SHUT, node="b"),
        "rename": ask("a", RENAME, tac=OPEN, name="Opened"), "rename to the same": ask("a", RENAME, tac=OPEN, name="Opened"),
        "rename to another case": ask("b", RENAME, tac=OPEN, name=" OPENED "), "rename to a name taken": ask("a", RENAME, tac=OPEN, name="Shut"),
        "rename to a node's name": ask("a", RENAME, tac=OPEN, name="a"), "rename to its old name": ask("a", RENAME, tac=OPEN, name="open"),
        "rename a closed one": ask("a", RENAME, tac=SHUT, name="closed for good"), "rename, blank": ask("a", RENAME, tac=OPEN, name=" "),
        "rename, a hidden mark": ask("a", RENAME, tac=OPEN, name="a\u202eb"), "rename, name empty": ask("a", RENAME, tac=OPEN, name=""),
        "rename, no name": ask("a", RENAME, tac=OPEN), "rename, name null": ask("a", RENAME, tac=OPEN, name=None),
        "rename one that is not there, to a bad name": ask("a", RENAME, tac=MISSING, name=" "),
        "link": ask("a", LINK, child=OPEN, parent=OTHER), "link again": ask("a", LINK, child=OPEN, parent=OTHER), "link the other way": ask("a", LINK, child=OTHER, parent=OPEN),
        "link closed ones": ask("a", LINK, child=SHUT, parent=THIRD), "link to itself": ask("a", LINK, child=OPEN, parent=OPEN),
        "link, no such child": ask("a", LINK, child=MISSING, parent=OPEN), "link, no such parent": ask("a", LINK, child=OPEN, parent=MISSING),
        "link, neither is there": ask("a", LINK, child="none", parent="nothing"), "link one that is not there to itself": ask("a", LINK, child="none", parent="none"),
        "link by names": ask("a", LINK, child="open", parent="shut"),
        **{f"link, {what}": ask("a", LINK, **ends) for what, ends in {
            "no child": {"parent": OPEN}, "no parent": {"child": OPEN}, "nothing": {}, "child null": {"child": None, "parent": OPEN}, "parent empty": {"child": OPEN, "parent": ""}}.items()},
        "close": ask("a", CLOSE, tac=OPEN, summary="끝 | \u202e done"), "close again": ask("a", CLOSE, tac=OPEN, summary="other"), "close a closed one": ask("a", CLOSE, tac=SHUT),
        "close, no summary": ask("a", CLOSE, tac=OTHER), "close, summary null": ask("a", CLOSE, tac=THIRD, summary=None),
        "close, summary blank": ask("a", CLOSE, tac=FOURTH, summary=" "),
    }
    # The ways a tac can be named wrongly, for each path that takes one.
    wrong = {"missing": MISSING, "its name": "open", "in upper case": THIRD.upper(), "blank": " ", "empty": "", "null": None, "with a space": f"{OPEN} "}
    for path, more in ((ADD, {"node": "c"}), (REMOVE, {"node": "b"}), (RENAME, {"name": "another"}), (CLOSE, {})):
        found |= {f"{path}, the tac {how}": ask("a", path, tac=tac, **more) for how, tac in wrong.items()}
        found[f"{path}, no tac"] = ask("a", path, **more)
    for path in (ADD, REMOVE):
        found |= {f"{path}, the node {how}": ask("a", path, tac=OPEN, node=node) for how, node in {"empty": "", "null": None, "blank": " "}.items()}
        found[f"{path}, no node"] = ask("a", path, tac=OPEN)
    return found


def older_cases():
    """{name: request} for a ledger with tacs that have no UUID."""
    return {
        "create": ask("a", CREATE, tac="new"), "create, a bad name": ask("a", CREATE, tac=" "), "create, a node's name": ask("a", CREATE, tac="b"),
        "create, empty": ask("a", CREATE, tac=""), "rename": ask("a", RENAME, tac=OPEN, name="new"), "rename an old one": ask("a", RENAME, tac="labeltac", name="new"),
        "rename to a bad name": ask("a", RENAME, tac=OPEN, name=" "), "rename one that is not there": ask("a", RENAME, tac="none", name="new"),
        "add": ask("a", ADD, tac="labeltac", node="c"), "add to one that is not there": ask("a", ADD, tac="none", node="c"),
        "remove": ask("a", REMOVE, tac="labeltac", node="c"), "remove from one that is not there": ask("a", REMOVE, tac="none", node="c"),
        "link": ask("a", LINK, child="labeltac", parent=OPEN), "close": ask("a", CLOSE, tac="labeltac", summary="s"), "close a closed one": ask("b", CLOSE, tac="oldtac"),
        "close one that is not there": ask("a", CLOSE, tac="none"),
    }


GONE = {"ok": False, "msg": "a removed node cannot change a tac: x (restore it first)"}


def outsider(tac):
    """The answer to a node that is no member of this tac."""
    return {"ok": False, "msg": f"not a member of tac {tac}", "code": "TAC_NOT_MEMBER", "message": "only a member may change a tac; ask a member to add this node",
            "details": {"field": "tac", "tac": tac}, "retry": "after_condition"}


def no_text(field, received):
    """The answer to a field that holds this JSON type, or half a pair when it is None."""
    if received is None:
        return {"ok": False, "msg": f"{field} is not valid UTF-8 text", "code": "FIELD_ENCODING_INVALID", "retry": "never", "details": {"field": field},
                "message": f"{field} contains characters that cannot be encoded as UTF-8, such as an unpaired surrogate"}
    return {"ok": False, "msg": f"{field} must be a string", "code": "FIELD_TYPE_INVALID", "retry": "never", "details": {"field": field, "received": received},
            "message": f"{field} must be a JSON string; received {received}"}


def no_member(node, tac):
    """The answer to the removal of a node that is no member of this tac."""
    return {"ok": False, "msg": f"{node} is not a member of {tac}"}


RAW = (("5", "number"), ("true", "boolean"), ("[]", "array"), ("{}", "object"), ("0", "number"), ("false", "boolean"))


def intended():
    """{name: (request, status, answer)} of what Rust refuses."""
    changes = {ADD: {"tac": THIRD, "node": "d"}, REMOVE: {"tac": THIRD, "node": "b"}, RENAME: {"tac": THIRD, "name": "changed"}, CLOSE: {"tac": THIRD}}
    found = {f"{path} by one that is no member": (ask("c", path, **fields), 403, outsider(THIRD)) for path, fields in changes.items()}
    found |= {
        "remove itself, no member": (ask("c", REMOVE, tac=THIRD, node="c"), 403, outsider(THIRD)),
        "add itself, no member": (ask("c", ADD, tac=THIRD, node="c"), 403, outsider(THIRD)),
        "add to one without members": (ask("a", ADD, tac=BARE, node="a"), 403, outsider(BARE)),
        "remove from a tac that is gone, a member": (ask("a", REMOVE, tac=LOST, node="b"), 409, no_member("b", LOST)),
        "remove from a tac that is gone, no member": (ask("c", REMOVE, tac=LOST, node="a"), 409, no_member("a", LOST)),
        "says it is a member": (("c", CLOSE, json.dumps({"tac": THIRD, "by": "a"})), 403, outsider(THIRD)),
        "close a closed one, no member": (ask("c", CLOSE, tac=SHUT), 403, outsider(SHUT)),
        "add an unknown node, no member": (ask("c", ADD, tac=THIRD, node="nobody"), 403, outsider(THIRD)),
        "rename to a name taken, no member": (ask("c", RENAME, tac=THIRD, name="shut"), 403, outsider(THIRD)),
        "link, member of the parent alone": (ask("b", LINK, child=OTHER, parent=THIRD), 403, outsider(OTHER)),
        "link, member of the child alone": (ask("b", LINK, child=THIRD, parent=OTHER), 403, outsider(OTHER)),
        "link, member of neither": (ask("c", LINK, child=THIRD, parent=OTHER), 403, outsider(THIRD)),
        "create by a removed node": (ask("x", CREATE, tac="by a removed node"), 409, GONE),
        "create by a removed node, empty": (ask("x", CREATE, tac=""), 409, GONE),
        "link by a removed member": (ask("x", LINK, child=THIRD, parent=SHUT), 409, GONE),
        **{f"{path} by a removed member": (ask("x", path, **fields), 409, GONE) for path, fields in changes.items()},
        "create, NaN in a field it does not use": (("a", CREATE, '{"tac": "not a number", "other": NaN}'), 409, {"ok": False, "msg": "tac_id is required"}),
        "by a removed node, a number": (ask("x", CLOSE, tac=5), 400, no_text("tac", "number")),
    }
    every = {CREATE: {"tac": "typed", "label": "l"}, **changes, CLOSE: {"tac": THIRD, "summary": "s"}, LINK: {"child": THIRD, "parent": SHUT}}
    for path, fields in every.items():
        for field in (*fields, "by"):
            found |= {f"{path}, {field} is {raw}": (ask("a", path, f'"{field}": {raw}', **fields), 400, no_text(field, received)) for raw, received in RAW}
            found[f"{path}, {field} is half a pair"] = (ask("a", path, f'"{field}": "\\ud83d"', **fields), 400, no_text(field, None))
    return found


class Changes:
    """One server over its own copy of the prepared ledger, asked to change tacs."""

    def __init__(self, prepared, directory, build, rust, older=False):
        self.side, self.new = Side(prepared, directory, build, rust, seeded=older), {}
        self.run(SEED)
        self.plain([row["tac_id"] for row in self.rows()["tacs"]])

    def run(self, script, *values):
        with contextlib.closing(sqlite3.connect(self.side.world.db)) as con:
            if values:
                con.execute(script, values)
            else:
                con.executescript(script)
            con.commit()

    def post(self, node, path, text, by=None):
        """(status, JSON) of a request of `node`, signed with the key of `by` (the node itself)."""
        world = self.side.world
        if self.side.rust:
            world.epoch = int(time.time())
        return exchange(world.port, [signed(world, node, "POST", path, text, by=by)])

    def rows(self):
        return self.side.table_rows()

    def plain(self, value):
        """`value` with the times of the server's clock and the ids it chose written as words."""
        def word(match):
            return match[0] if match[0].endswith("-0000-4000-8000-000000000000") else self.new.setdefault(match[0], f"<new {len(self.new) + 1}>")
        return json.loads(UUID.sub(word, json.dumps(self.side.clean(value), ensure_ascii=False)))

    def changed(self, before, after, done):
        """{table that changed: its rows}. Of what was done, a row of which only a time of the server's
        clock changed did not: the clock of one side may have gone on by a second."""
        found = {table: sorted(self.plain(rows), key=json.dumps) for table, rows in after.items() if rows != before[table]}
        return {table: rows for table, rows in found.items() if not done or rows != sorted(self.plain(before[table]), key=json.dumps)}

    def first_member(self, node, answer):
        """Adds the row Rust makes for the node that created the tac of `answer`."""
        tac = UUID.search(answer["msg"])[0]
        self.run("INSERT INTO tac_members SELECT tac_id, ?, created_at, created_by FROM tacs WHERE tac_id = ?", node, tac)

    def ask(self, request):
        """(status, answer, {table the request changed: its rows after it})"""
        before = self.rows()
        status, answer = self.post(*request)
        if status == 200 and request[1] == CREATE and not self.side.rust:
            self.first_member(request[0], answer)
        after = self.rows()
        answer = self.plain(answer)
        changed = self.changed(before, after, status == 200)
        return [status, answer, changed]


def equal_cases(sides, cases):
    """[(name, problem)] of part 2; `sides` are the servers of the two builds."""
    found, done = [], 0
    for name, request in cases.items():
        python, rust = (side.ask(request) for side in sides)
        problem = "" if python == rust else f"python {summary(python)}\n      rust   {summary(rust)}"
        if not problem and python[0] != 200 and python[2]:
            problem = f"a refusal changed {list(python[2])}"
        done += python[0] == 200
        found.append((name, problem))
    if not done:
        raise harness.Unmeasured("no request changed a tac")
    return found


def intended_cases(sides, cases):
    """[(name, problem)] of part 3; `cases` as `intended` gives them."""
    found = []
    for name, (request, status, wanted) in cases.items():
        python, (got, answer, changed) = (side.ask(request) for side in sides)
        problem = "" if (got, answer, changed) == (status, wanted, {}) else f"wanted {status} {summary(wanted)}: {got} {summary(answer)}, changed {list(changed)}"
        found.append((name, problem or ("Python gives the same answer: not a difference" if python[:2] == [got, answer] else "")))
    return found


def audit_problem(rust):
    """Why a change is not of the node that signed it, or ""."""
    said, shown = "b\n\u202e\\forged ", "b\\u{000A}\\u{202E}\\\\forged "
    said, shown = said + "z" * SAID_MOST, shown + "z" * (SAID_MOST - len(said)) + "…"
    columns = {CREATE: (("tacs", "created_by"), ("tac_members", "added_by")), ADD: (("tac_members", "added_by"),), RENAME: (("tac_name_changes", "changed_by"),),
               LINK: (("tac_links", "linked_by"),), CLOSE: (("tacs", "closed_by"),), REMOVE: ()}
    changes = lambda n: [
        (CREATE, {"tac": f"audited {n}"}), (ADD, {"tac": THIRD, "node": "cdp"[n]}), (REMOVE, {"tac": THIRD, "node": "cdp"[n]}), (RENAME, {"tac": THIRD, "name": f"third {n}"}),
        (LINK, {"child": (THIRD, SHUT, OPEN)[n], "parent": FOURTH}), (CLOSE, {"tac": (THIRD, OPEN, FOURTH)[n]}),
    ]
    for n, more in enumerate(({"by": said}, {}, {"by": None})):
        for path, fields in changes(n):
            before = rust.rows()
            status, answer = rust.post("a", path, json.dumps({**fields, **more}))
            if status != 200:
                raise harness.Unmeasured(f"{path} was refused: {summary(answer)}")
            after = rust.rows()
            for table, column in columns[path]:
                if [row[column] for row in after[table] if row not in before[table]] != ["a"]:
                    return f"{path} with {summary(more)} did not write one row of {table} with a in {column}"
            tac = (fields.get("child") or fields["tac"]) if path != CREATE else next(row["tac_id"] for row in after["tacs"] if row not in before["tacs"])
            member = f" member={fields['node']}" if "node" in fields else ""
            line = next(one for one in reversed(rust.side.log().splitlines()) if f"{path} signer=" in one)
            if not line.endswith(f"{path} signer=a tac={tac}{member}" + (f" by={shown}" if more.get("by") else "")):
                return f"{path} is noted as {line!r}"
    return ""


def commands(sides):
    """[(name, problem)] of part 5: what the client prints and its exit code."""
    lines = (
        ("create", "from the client", "--description", "for this", "--node", "a"), ("create", "from the client", "--node", "a"), ("create", "b", "--node", "a"),
        ("create", " ", "--node", "a"), ("add", "from the client", "b", "--node", "a"), ("add", "from the client", "nobody", "--node", "a"), ("add", "no such", "b", "--node", "a"),
        ("rename", "from the client", "renamed", "--node", "b"), ("rename", "renamed", "shut", "--node", "b"), ("link", "renamed", "shut", "--node", "a"), ("link", "renamed", "renamed", "--node", "a"),
        ("rm", "renamed", "b", "--node", "a"), ("rm", "renamed", "b", "--node", "a"), ("close", "renamed", "--summary", "done", "--node", "a"), ("close", "renamed", "--node", "a"), ("ls", "--node", "a"),
    )
    found = []
    for side in sides:
        side.run("DELETE FROM tac_members WHERE member_node_id = 'ghost'")  # Python counts it
        side.side.world.running, side.side.world.epoch = True, int(time.time())
        side.side.world.client = sides[0].side.world.client
    for line in lines:
        seen = []
        for side in sides:
            result = side.side.world.run(harness.Step(("tac", *line)))
            if line[0] == "create" and not result["exit"] and not side.side.rust:
                side.first_member("a", {"msg": result["stdout"]})
            if line[0] == "ls":  # listed by id, which each server chose; two lines each
                shown = result["stdout"].splitlines()
                result["stdout"] = sorted(zip(shown[::2], shown[1::2], strict=True))
            seen.append(json.loads(STAMP.sub(NOW, json.dumps(side.plain(result), ensure_ascii=False))))
        found.append((f"tabc tac {' '.join(line)}", "" if seen[0] == seen[1] else f"python {summary(seen[0])}\n      rust   {summary(seen[1])}"))
    outsider = sides[1].side.world.run(harness.Step(("tac", "close", "third", "--node", "c")))
    if not outsider["exit"] or "not a member" not in outsider["stdout"] + outsider["stderr"]:
        found.append(("tabc tac close by one that is no member", summary(outsider)))
    return found


def at_once(rust, requests):
    """The statuses of requests sent at the same moment."""
    world = rust.side.world
    world.epoch = int(time.time())
    raw = [signed(world, node, "POST", path, text, by=by[0] if by else None) for node, path, text, *by in requests]
    start, answers = threading.Barrier(len(raw)), []

    def one(request):
        start.wait()
        answers.append(exchange(world.port, [request])[0])

    threads = [threading.Thread(target=one, args=(r,)) for r in raw]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(answers, key=str)


def races(rust):
    """[(name, problem)] of the changes made at the same time."""
    found = []

    def expect(name, got, want):
        found.append((name, "" if got == want else f"wanted {want}, got {got}"))

    created = at_once(rust, [ask("a", CREATE, tac=name) for name in ("Raced", "raced") * (AT_ONCE // 2)])
    rows = rust.rows()
    made = [row["tac_id"] for row in rows["tacs"] if row["name_key"] == "raced"]
    expect("one name created many times", (created, len(made), sum(m["tac_id"] in made for m in rows["tac_members"])), ([200] + [400] * (AT_ONCE - 1), 1, 1))
    closed = at_once(rust, [ask("ab"[n % 2], CLOSE, tac=THIRD, summary=f"said by {n}") for n in range(AT_ONCE)])
    expect("one tac closed many times", closed, [200] + [409] * (AT_ONCE - 1))
    renamed = at_once(rust, [ask("a", RENAME, tac=tac, name="one name") for tac in (OPEN, SHUT, FOURTH, OTHER)])
    expect("four tacs given one name", (renamed, [c["new_name"] for c in rust.rows()["tac_name_changes"]].count("one name")), ([200, 400, 400, 400], 1))
    removed = at_once(rust, [ask("a", REMOVE, tac=FOURTH, node="b")] * AT_ONCE)
    expect("one member removed many times", removed, [200] + [409] * (AT_ONCE - 1))
    for n in range(AT_ONCE):
        rust.post(*ask("a", ADD, tac=OPEN, node="b"))
        mid = f"{n:08x}-1111-4000-8000-000000000000"
        at_once(rust, [ask("a", REMOVE, tac=OPEN, node="b"), ("a", "/send", json.dumps({"from": "a", "tac": OPEN, "subject": "s", "body": "b", "message_id": mid}))])
        rows = rust.rows()
        to = [d["recipient_id"] for d in rows["deliveries"] if d["message_id"] == mid]
        if any(m["tac_id"] == OPEN and m["member_node_id"] == "b" for m in rows["tac_members"]) or to not in ([], ["b"]) or bool(to) != any(m["id"] == mid for m in rows["messages"]):
            found.append(("a member removed while a letter is sent", f"round {n}: recipients {to}"))
            break
    late = json.dumps({"from": "b", "tac": OPEN, "subject": "s", "body": "b", "message_id": "dddddddd-1111-4000-8000-000000000000"})
    expect("a letter of the member that was removed", rust.post("b", "/send", late)[0], 403)
    return found


def created_or_renamed(number):
    """A request to create a tac, or to rename one."""
    name = f"killed {number}"
    return ask("a", CREATE, tac=name) if number % 2 else ask("a", RENAME, tac=OPEN, name=name)


def whole_tac(rows, number):
    """Whether the change of `created_or_renamed` is there, and why it is there in part, or ""."""
    name = f"killed {number}"
    made = [row["tac_id"] for row in rows["tacs"] if row["name"] == name]
    beside = [m for m in rows["tac_members"] if made and m["tac_id"] == made[0]] if number % 2 else [c for c in rows["tac_name_changes"] if c["new_name"] == name]
    if len(made) != len(beside) or (number % 2 and len(rows["tacs"]) != len({m["tac_id"] for m in rows["tac_members"]} - {LOST} | {BARE})):
        return bool(made), f"the tac {made}, beside it {beside}"
    return bool(made), ""


def killed(rust, asked, seen):
    """Kills servers while they make a change, but for the first, which shows how long that takes.
    `asked` gives the request of a number; `seen` takes the rows and the number, and says whether
    the change is there and why it is there in part. Returns that reason, or ""."""
    world, took, cut, whole = rust.side.world, None, 0, 0
    for number in range(KILLS):
        world.port = harness.server_harness.free_port()
        process = subprocess.Popen([*world.server.tabd, "--port", str(world.port)], env=world._env(world.server, "server", {}), stdout=subprocess.PIPE, text=True)
        while "listening" not in (line := process.stdout.readline()):
            if not line:
                raise harness.Unmeasured(f"the server did not start again after {number} kills")
        request, answers = asked(number), []
        sending = threading.Thread(target=lambda: answers.append(rust.post(*request)))
        began = time.monotonic()
        sending.start()
        if took is None:
            sending.join()
            took = time.monotonic() - began
        else:
            time.sleep(harness.kill_after(took, number // 2))
        process.kill()
        process.wait()
        process.stdout.close()
        sending.join()
        made, problem = seen(rust.rows(), number)
        if problem or (answers[0][0] == 200 and not made):
            return f"kill {number}: {problem or 'answered 200 and is not there'}"
        whole, cut = whole + made, cut + (not made)
    if not cut or whole < 2:
        raise harness.Unmeasured(f"of {KILLS - 1} kills {cut} came before the change was stored; one took {took:.4f} s")
    return ""


def main():
    python_build = harness.python_build("python", ROOT)
    rust_build = harness.Build("rust", (program("tabd"),), python_build.tabc, ROOT)
    with tempfile.TemporaryDirectory(prefix="tabc-tac-write-compare-") as work:
        work = os.path.realpath(work)
        prepared = harness.prepare(os.path.join(work, "prepared"), python_build, PREPARATION)

        def sides(what, **state):
            return [Changes(prepared, os.path.join(work, f"{what} {build.name}"), build, build is rust_build, **state) for build in (python_build, rust_build)]

        found = [("the texts that can be a name", name_problem(work))]
        for what, cases, older in (("", converted_cases(), False), ("older tacs: ", older_cases(), True)):
            pair = sides(f"equal {older}", older=older)
            with pair[0].side.serving(), pair[1].side.serving():
                found += [(what + name, problem) for name, problem in equal_cases(pair, cases)]
        pair = sides("intended")
        with pair[0].side.serving(), pair[1].side.serving():
            found += intended_cases(pair, intended())
        pair = sides("commands")
        with pair[0].side.serving(), pair[1].side.serving():
            found += commands(pair)
        for part in (audit_problem, races):
            rust = sides(part.__name__)[1]
            with rust.side.serving():
                got = part(rust)
            found += got if isinstance(got, list) else [("who made a change", got)]
        found.append(("a server killed while it changes a tac", killed(sides("killed")[1], created_or_renamed, whole_tac)))
    found = [(name, problem) for name, problem in found if problem is not None]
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
