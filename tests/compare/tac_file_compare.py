#!/usr/bin/env python3
"""Compare the Python and the Rust `tabc` on `tac` and on `file get`.

1. `tac` with every action, with words and options left out, and with every kind of answer of a
   server made here: the output, the exit code and the requests must be the same.
2. `file get` over folders made here: links, hard links, pipes, folders of the state, wrong sizes
   and hashes, names that are taken. The output, the exit code, the requests and every file
   afterwards must be the same.
3. Both against a Python and a Rust tabd over a ledger with tacs: also the rows must be the same.

What may differ is in `problem_of`, and S3-D17: `tac ls`, `tac show` and `tac check` when
tabd answers with an error that Python prints as an empty list.

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build --manifest-path rust/Cargo.toml
     python3 tests/compare/tac_file_compare.py
"""

import concurrent.futures
import hashlib
import json
import os
import re
import stat
import sys
import tempfile

import harness
from cases_send import PREPARATION
from client_compare import ID, state_home
from client_sides import PYTHON, RUST, Seen, answered, environment, problem_of, run
from letters_compare import CLOSED, FIXTURES, TAC, Fixed, id_of, message, real_cases, talk, told
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
WORKERS = max(2, (os.cpu_count() or 2) - 2)
# How a folder list that cannot be used is described (segment 1).
WRONG_FOLDERS = re.compile(r"(config error: \S+: attach_dirs must ).*")
TEMPORARY = re.compile(r"\.tabc-part-[0-9a-f]{16}")
NODE = ("--node", "a")
DATA = b"attachment bytes \x00\x01\x02 end\n"
LARGEST = 32 * 1024 * 1024
UNREADABLE_MODE = 0

LISTS = {name: [] for name in ("tacs", "mismatched", "members", "messages", "hits", "similar")}
DONE = answered(200, {"ok": True, "msg": "done 줄", **LISTS})
FOUND = answered(200, {"exact": TAC, **LISTS})
ERRORS = [answered(status, body) for status in (200, 400, 403, 404, 500) for body in ({"error": "왜 'x'"}, {"error": "x", "code": "C", "message": "뜻"}, {"error": "x", "code": "C"})]
EMPTY = [answered(status, body) for status in (403, 500) for body in ({}, b"")]


def tac_cases():
    """[(name, arguments, answers, whether the answer is an error that Python prints as none)]."""
    lines = [
        (action, *words, *node)
        for action in ("create", "add", "rm", "rename", "close", "link", "show", "ls", "check", "search")
        for words in ((), (ID,), ("이름",), (ID, "b"), ("이름", "b"), (ID, ID), ("", "b"), (ID, ""), (" ", "b"))
        for node in ((), NODE)
    ]
    found = [(f"{line}", ("tac", *line), [DONE], False) for line in lines]
    found += [(f"{line}, a name", ("tac", *line), [FOUND, DONE], False) for line in lines]
    refused = [answered(status, body) for status in (200, 400, 403, 409) for body in ({"ok": False, "msg": "안 됨"}, {"ok": False, "msg": "x", "code": "C", "message": "뜻"}, {"error": "x", "code": "C"}, {})]
    for action in ("create", "add", "rm", "rename", "close"):
        found += [(f"{action}, refusal {n}", ("tac", action, ID, "b", *NODE), [raw], False) for n, raw in enumerate([*refused, answered(200, {"ok": True})])]
    options = [
        ("create", "새 이름", "--description", "설명"), ("create", "n", "--label", "l"), ("create", "n", "--description", "", "--label", "l"), ("create", "n", "--description", "d", "--label", "l"), ("create", "n", "--description", ""), ("create", "n", "b"),
        ("close", ID, "--summary", "끝"), ("close", ID, "--summary", ""), ("add", ID, "b", "--by", "누구"), ("add", ID, "b", "--by", ""), ("add", ID.upper(), "b"), ("rename", ID, " 새 이름 "), ("nothing",), (), ("add", ID, "b", "c"),
    ]
    found += [(f"{line}", ("tac", *line, *NODE), [DONE], False) for line in options]
    found += [("a link of two names", ("tac", "link", "이름", "둘", *NODE), [FOUND, answered(200, {"exact": {**TAC, "tac_id": id_of(7)}}), DONE], False)]
    found += [("a link to a closed name", ("tac", "link", "이름", "둘", *NODE), [FOUND, answered(200, {"exact": CLOSED, "similar": [TAC]}), DONE], False)]
    asking = {"ls": ("ls",), "check": ("check",), "show": ("show", ID), "search": ("search", "--query", "글")}
    for action, line in asking.items():
        found += [(f"{action}, error {n}", ("tac", *line, *NODE), [raw], action == "ls" or (action in ("show", "check") and n >= len(ERRORS))) for n, raw in enumerate([*ERRORS, *EMPTY])]
    tacs = [{}, {"tacs": []}, {"tacs": [{"tac_id": ID, "name": "이름", "label": "뜻", "member_count": 3}, {"tac_id": "old", "name": None, "label": None}, {"tac_id": "x" * 30, "member_count": None}]}, {"tacs": [{"name": "n"}]}]
    found += [(f"ls {n}", ("tac", "ls", *NODE), [answered(200, body)], "tacs" not in body) for n, body in enumerate(tacs)]
    keys = [{"mismatched": []}, {"mismatched": [{"name": "이름", "tac_id": ID}, {"name": None, "tac_id": "x"}]}]
    found += [(f"check {n}", ("tac", "check", *NODE), [answered(200, body)], False) for n, body in enumerate(keys)]
    hits = [{"hits": []}, {"hits": [{"tac_id": ID, "kind": "message", "id": ID, "subject": "s", "body": "글\n둘"}, {"tac_id": ID, "kind": "tac", "subject": "x"}, {"tac_id": ID, "kind": "k", "id": None, "subject": "", "body": None}]}]
    found += [(f"search {n}", ("tac", "search", *NODE, "--query", "a b&c=글/~"), [answered(200, body)], False) for n, body in enumerate(hits)]
    asked = [("--query", ""), ("--query", " \t"), ("--query", "가" * 500), ("--query", "가" * 501), (), *(("--query", "x", "--limit", limit) for limit in ("0", "1", "200", "201", "-1", "9" * 30, "x"))]
    found += [(f"search {[one[:9] for one in line]}", ("tac", "search", *where, *NODE, *line), [answered(200, hits[0])], False) for line in asked for where in ((), (ID,))]
    found += [("search in a name", ("tac", "search", "이름", *NODE, "--query", "x"), [FOUND, answered(200, hits[1])], False)]
    mail = {"accepted_at": "2026-03-02T23:04:05", "sender_id": "b", "subject": "제목", "id": ID, "body": " \n줄\r\n둘\x0b셋\u2028넷\x1c \n\n"}
    shown = {"tac": ID, "name": "이름", "members": ["a", "b"], "messages": [mail, {}, {**mail, "body": None, "subject": None}]}
    shows = [
        shown, {**shown, "name": None, "members": []}, {**shown, "exists": False}, {**shown, "closed_at": "2026-03-02T23:04:05+00:00", "close_summary": "끝"}, {**shown, "close_summary": "x"}, {**shown, "marked_read": 3}, {**shown, "marked_read": 0},
        {**shown, "links": {"parents": ["p", "q"], "children": ["c"]}}, {**shown, "links": {"parents": []}}, {**shown, "links": None}, {**shown, "messages": []},
    ]
    for n, body in enumerate(shows):
        found += [(f"show {n} {more}", ("tac", "show", ID, *more), [answered(200, body)], False) for more in (NODE, (*NODE, "--limit", "3"))]
    found += [(f"no answer to {line[0]}", ("tac", *line, *NODE), [b""], False) for line in (*asking.values(), ("add", ID, "b"), ("add", "이름", "b"))]
    return found


def tac_case(home, case):
    name, args, answers, is_silent = case
    python, rust = talk(home, args, answers)
    if not is_silent or python.code != 0:
        return f"tac {name}", problem_of(python, rust)
    # S3-D17: Python prints an empty list; Rust says what the server said, and ends with 1.
    said = rust.out.startswith("failed: ") or "no usable" in rust.err
    return f"tac {name} (S3-D17)", "" if rust.code == 1 and said and python.request == rust.request else f"{rust}"


class Scene:
    """A folder with an allowed folder, an output folder and a state directory."""

    def __init__(self, root):
        self.root = root
        for name in ("allowed/sub/deep", "out", "other", "ledger"):
            os.makedirs(self.at(name))
        self.home = state_home(root, "state")
        self.put("allowed/a.bin")
        self.more, self.changes, self.args = {}, {}, ()
        self.allowed, self.out, self.number = [self.at("allowed")], self.at("out"), "1"
        self.path, self.count, self.messages = self.at("allowed/a.bin"), 1, None

    def at(self, name):
        return os.path.join(self.root, name)

    def put(self, name, data=DATA):
        with open(self.at(name), "wb") as fh:
            fh.write(data)
        os.chmod(self.at(name), 0o644)

    def link(self, name, to):
        os.symlink(to, self.at(name))

    def body(self):
        one = {"type": "file", "mime": "text/plain", "name": os.path.basename(self.path) or "x", "sha256": hashlib.sha256(DATA).hexdigest(), "bytes": len(DATA), "path": self.path, **self.changes}
        return json.dumps({"format": "tabc.letter.v1", "text": "t", "attachments": [one] * self.count}, ensure_ascii=False)


def scenes():
    """{name: what is changed in a scene}. Each function takes the scene."""

    def named(**fields):
        return lambda s: s.__dict__.update({key: value(s) if callable(value) else value for key, value in fields.items()})

    def both(*steps):
        return lambda s: [step(s) for step in steps]

    def path(name):
        return named(path=lambda s: s.at(name))

    def made(name, data=DATA):
        return lambda s: s.put(name, data)

    def linked(name, to):
        return lambda s: s.link(name, to if to.startswith("..") else s.at(to))

    def moded(name, mode):
        return lambda s: os.chmod(s.at(name), mode)

    def folders(*names):
        return named(allowed=lambda s: [s.at(name) if name else s.root for name in names])

    cases = {
        "as it is": named(),
        "a file deeper": both(made("allowed/sub/deep/글 b.bin"), path("allowed/sub/deep/글 b.bin")),
        "the second one": named(number="2", count=2), "a number too large": named(number="3", count=2), "a number of 30 digits": named(number="9" * 30), "number 0": named(number="0"), "number -1": named(number="-1"), "number x": named(number="x"),
        "a letter without files": named(count=0),
        "the name is taken": made("out/a.bin", b"old"), "the name is a link": linked("out/a.bin", "other/none"), "the name is a folder": lambda s: os.mkdir(s.at("out/a.bin")),
        "another name": named(changes={"name": "딴 이름.bin"}), "a name with a hidden character": named(changes={"name": "a\u202eb"}), "a very long name": named(changes={"name": "가" * 200}),
        "a wrong size": named(changes={"bytes": 3}), "a size of 0": named(changes={"bytes": 0}), "a size with a point": named(changes={"bytes": float(len(DATA))}), **{f"a size of {odd!r}": named(changes={"bytes": odd}) for odd in (len(DATA) + 0.5, -1, -0.5, str(len(DATA)), True, None, 1e30)}, "too large": named(changes={"bytes": LARGEST + 1}), "the largest": named(changes={"bytes": LARGEST}),
        "a wrong hash": named(changes={"sha256": "0" * 64}), "an empty file": both(made("allowed/a.bin", b""), named(changes={"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()})),
        "no such file": path("allowed/none"), "no such folder": path("allowed/none/x"), "a folder": path("allowed/sub"), "the allowed folder itself": path("allowed"), "a file as a folder": path("allowed/a.bin/x"),
        "outside": both(made("other/o"), path("other/o")), "a folder that starts alike": both(lambda s: os.mkdir(s.at("allowed2")), made("allowed2/o"), path("allowed2/o")),
        "a link to a file": both(linked("allowed/l", "allowed/a.bin"), path("allowed/l")), "a link on the way": both(made("other/o"), linked("allowed/way", "other"), path("allowed/way/o")), "a loop of links": both(linked("allowed/l", "allowed/l"), path("allowed/l")),
        "two hard links": lambda s: os.link(s.at("allowed/a.bin"), s.at("other/second")), "a pipe": both(lambda s: os.mkfifo(s.at("allowed/p")), path("allowed/p")), "a file nobody may read": moded("allowed/a.bin", UNREADABLE_MODE), "a folder nobody may enter": both(made("allowed/sub/x"), path("allowed/sub/x"), moded("allowed/sub", UNREADABLE_MODE)),
        "no output folder": named(out=lambda s: s.at("none")), "the output folder is a file": named(out=lambda s: s.at("allowed/a.bin")), "the output folder is a link": both(linked("l", "out"), named(out=lambda s: s.at("l"))), "a link on the way to it": both(linked("l", "other"), lambda s: os.mkdir(s.at("other/in")), named(out=lambda s: s.at("l/in"))),
        "a relative link on the way": both(linked("other/l", "../out"), named(out=lambda s: s.at("other/l/"))), "a link to nothing": both(linked("l", "none/deep"), named(out=lambda s: s.at("l"))), "a missing one below a link": both(linked("l", "other"), named(out=lambda s: s.at("l/none"))),
        "a relative output folder": named(out="out"), "dots in the output folder": named(out="other/../out/."), "an empty output folder": named(out=""), "slashes after it": named(out=lambda s: s.at("out") + "//"), "an output folder nobody may write": moded("out", 0o555), "an output folder nobody may read": moded("out", UNREADABLE_MODE),
        "output into the state": named(out=lambda s: s.at("state")), "output above the state": named(out=lambda s: s.root), "output below the state": both(lambda s: os.mkdir(s.at("state/in")), named(out=lambda s: s.at("state/in"))), "output into the ledger's folder": named(out=lambda s: s.at("ledger"), more=lambda s: {"TABC_DB": s.at("ledger/x.db")}),
        "output into the folder of a ledger behind a link": both(linked("l", "ledger"), named(out=lambda s: s.at("ledger"), more=lambda s: {"TABC_DB": s.at("l/x.db")})), "output into the doorbell's folder": named(out=lambda s: s.at("ledger"), more=lambda s: {"DOORBELL_LEDGER": s.at("ledger/x.db")}),
        "a ledger that is not there": named(more=lambda s: {"TABC_DB": s.at("none/deep/x.db")}), "output above a ledger that is not there": named(more=lambda s: {"TABC_DB": s.at("out/deep/x.db")}), "the state is a link": both(lambda s: os.rename(s.at("state"), s.at("real")), linked("state", "real"), named(out=lambda s: s.at("real"))),
        "a ledger nobody may see": both(lambda s: os.mkdir(s.at("ledger/in")), moded("ledger", UNREADABLE_MODE), named(more=lambda s: {"TABC_DB": s.at("ledger/in/x.db")})),
        "allowed is not there": folders("none"), "one of two is not there": folders("none", "allowed"), "the file's own is not there": both(folders("other", "none"), path("none/x")), "allowed twice": folders("allowed", "allowed"), "the longest counts": both(folders("allowed", "allowed/none"), path("allowed/none/x")),
        "allowed holds the state": folders(""), "allowed is the state": folders("state"), "allowed is a link": both(linked("l", "allowed"), folders("l")), "allowed is a file": folders("allowed/a.bin"), "allowed is /": named(allowed=["/"]), "none allowed": named(allowed=[]), "no setting": named(allowed=None), "a wrong setting": named(allowed="x"), "a relative one allowed": named(allowed=["x"]),
        "output is allowed too": both(folders("allowed", "out"), named(out=lambda s: s.at("allowed"))), "output beside itself": both(named(out=lambda s: s.at("allowed/sub"))),
    }  # fmt: skip
    newest = [message(1, "x"), message(2, "y")]
    for name, body in {"a text": "x", "no body": None, "another form": '{"format": "tabc.letter.v2"}', "a broken letter": '{"format": "tabc.letter.v1"}'}.items():
        letter = message(1, body, id=ID)
        cases[f"the letter: {name}"] = named(messages=[answered(200, letter)])
        cases[f"the letter in a tac: {name}"] = named(messages=[answered(200, {"messages": [letter]})], args=("--tac", ID))
    for name, raw in {"refused": answered(409, {"error": "x\u202e"}), "refused without a word": answered(500, {}), "no JSON": answered(200, b"<"), "no answer": b""}.items():
        cases[f"the letter: {name}"] = named(messages=[raw])
        cases[f"the letter in a tac: {name}"] = named(messages=[raw], args=("--tac", ID))
    tac = {"messages": newest, "exists": True}
    cases["a tac without it"] = named(args=("--tac", ID), messages=[answered(200, tac)])
    cases["no such tac"] = named(args=("--tac", ID), messages=[answered(200, {**tac, "exists": False})])
    cases["a tac by a closed name"] = named(args=("--tac", "이름"), messages=[answered(200, {"exact": CLOSED})])
    cases["an empty tac"] = named(args=("--tac", ""))
    cases["in a tac"] = named(args=("--tac", "이름"), messages=lambda s: [FOUND, answered(200, {"messages": [message(1, "x"), message(2, s.body(), id=ID)]})])
    cases["twice in a tac"] = named(args=("--tac", ID), messages=lambda s: [answered(200, {"messages": [message(1, s.body(), id=ID)] * 2})])
    return cases


def files(root):
    """{path: (mode, links, content)} of everything in a folder; a folder nobody may enter is opened."""
    found = {}
    for folder, folders, names in os.walk(root):
        for name in sorted(folders + names):
            path = os.path.join(folder, name)
            info = os.lstat(path)
            kind = stat.S_IFMT(info.st_mode)
            content = None
            if kind == stat.S_IFLNK:
                content = os.readlink(path).replace(root, "<root>")
            elif kind == stat.S_IFREG:
                os.chmod(path, 0o600)
                with open(path, "rb") as fh:
                    content = hashlib.sha256(fh.read().replace(root.encode(), b"<root>")).hexdigest()
            elif kind == stat.S_IFDIR:
                os.chmod(path, 0o700)
            found[TEMPORARY.sub("<temporary>", os.path.relpath(path, root))] = (oct(info.st_mode), info.st_nlink if content else None, content)
    return found


def file_case(work, number, name, change):
    """One scene, made once for each command."""
    seen, left = [], []
    for command, side in ((PYTHON, "p"), (RUST, "r")):
        scene = Scene(os.path.join(work, f"scene{number}{side}"))
        change(scene)
        if scene.allowed is not None:
            with open(os.path.join(os.path.realpath(scene.home), "config.json"), "w", encoding="utf-8") as fh:
                json.dump({"attach_dirs": scene.allowed}, fh)
        answers = scene.messages or [answered(200, message(1, scene.body(), id=ID))]
        with Fixed(told(answers)) as server:
            env = environment(scene.home, server.url, **scene.more)
            args = ("file", "get", ID[:8].upper(), scene.number, "--out", scene.out, *NODE, *scene.args)
            code, out, err = run(command, args, env, cwd=scene.root)
        requests = [(first, body) for first, _, body in server.got]
        requests = [(first, json.loads(body) if body else None) for first, body in requests]
        seen.append(Seen(code, *(WRONG_FOLDERS.sub(r"\1<why>", TEMPORARY.sub("<temporary>", text.replace(scene.root, "<root>"))) for text in (out, err)), requests))
        left.append(files(scene.root))
    problem = problem_of(*seen)
    return f"file get, {name}", problem or ("" if left[0] == left[1] else f"files {sorted(set(left[0].items()) ^ set(left[1].items()))}")


def real_steps(ids):
    """Sequences of commands over the seeded ledger."""
    a, b, c = (("--node", one) for one in "abc")
    out = ("--out", "/no-such-folder")
    letter = ("send", "--sender", "a", "--subject", "s", "--body", "t", "--file", os.path.join(FIXTURES, "schema.json"))
    return [
        [("tac", *line) for line in (("ls", *a), ("ls", *b), ("ls", *c), ("check", *a), ("show", "topic", *a), ("show", "topic", *a), ("show", "topic", *c), ("show", "old tac", *b), ("show", "oldtac", *b), ("show", "labeltac", *a), ("show", "top", *a), ("show", id_of(1), *a), ("show", "topic", *b, "--limit", "1"))],
        [("tac", *line) for line in (("search", *a, "--query", "subject"), ("search", "topic", *a, "--query", "tac"), ("search", *c, "--query", "subject"), ("search", "topic", *c, "--query", "x"), ("search", *a, "--query", "%_\\"))],
        [
            ("tac", *line)
            for line in (
                ("create", "새 이름", "--description", "뜻", *a), ("create", "새 이름", *a), ("create", "topic", *a), ("create", "x" * 300, *a), ("add", "새 이름", "a", *a), ("add", "새 이름", "b", *a), ("add", "새 이름", "b", *a), ("add", "새 이름", "nobody", *a), ("add", "topic", "c", *c),
                ("rename", "새 이름", "또", *a), ("rename", "또", "topic", *a), ("rm", "또", "b", *a), ("rm", "또", "b", *a), ("link", "또", "topic", *a), ("link", "topic", "또", *a), ("link", "또", "또", *a), ("show", "또", *a), ("show", "topic", *a), ("close", "또", "--summary", "끝", *b),
                ("close", "또", "--summary", "끝", *a), ("close", "또", *a), ("show", "또", *a), ("add", "또", "c", *a), ("ls", *a),
            )
        ],
        [
            (*letter, "--to", "b", "--id", id_of(1)), ("file", "get", id_of(1)[:8], "1", *b, *out), ("file", "get", id_of(1), "2", *b, *out), ("file", "get", id_of(1), "1", *c, *out), ("file", "get", ids["acc"], "1", *b, *out), ("dm", *b),
            (*letter, "--tac", "topic", "--id", id_of(2)), ("file", "get", id_of(2)[:8], "1", "--tac", "topic", *b, *out), ("file", "get", "", "1", "--tac", "topic", *b, *out), ("file", "get", id_of(2)[:8], "1", "--tac", "topic", *c, *out),
        ],
    ]


def main():
    for name in ("tabc", "tabd"):
        if not os.path.isfile(program(name)):
            print(f"no {name} built: cargo build --manifest-path rust/Cargo.toml")
            return EXIT_UNMEASURED
    try:
        with tempfile.TemporaryDirectory(prefix="tabc-tac-file-compare-") as made, concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            work = os.path.realpath(made)
            harness.use_fake_tools(work, "#!/bin/sh\nexit 1\n")
            home = state_home(work, "tacs")
            tacs = pool.map(lambda case: tac_case(home, case), tac_cases())
            copies = pool.map(lambda one: file_case(work, one[0], *one[1]), enumerate(scenes().items()))
            found = [*tacs, *copies]
            python = harness.python_build("python", ROOT)
            rust = harness.Build("rust", (program("tabd"),), RUST)
            prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
            found += real_cases(prepared, work, ((python, False), (rust, True)), pool, real_steps, {"attach_dirs": [FIXTURES]})
    except harness.Unmeasured as e:
        print(f"could not be measured: {e}")
        return EXIT_UNMEASURED
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"  {name}\n      {problem}")
    if wrong:
        print(f"RESULT: {len(wrong)} of {len(found)} do not hold")
        return EXIT_WRONG
    print(f"RESULT: all {len(found)} hold")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
