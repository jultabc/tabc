#!/usr/bin/env python3
"""Compare the Python and the Rust `tabc` on the commands with a body: send, read, open and pull.

1. Bodies: letters in the form v1, letters with one or more faults (SEED), and texts. A server
   made here gives them to `read`, `open` and `pull`; the output and the marks must be the same.
2. `--letter-file` with the same bodies: sent as they are, or refused with the same words.
3. `send` with files, with a recipient of every kind, with `--check` and with every kind of answer.
4. What only the Rust command does: S3-D9 and S3-D11.
5. All four against a Python and a Rust tabd over a ledger with mail of every kind. The outputs and
   the rows must be the same.

What may differ is in `problem_of`; the words of a reader of JSON are left out (S3-D10).

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.

Run: cargo build --manifest-path rust/Cargo.toml
     python3 tests/compare/letters_compare.py
"""

import concurrent.futures
import copy
import datetime
import json
import mimetypes
import os
import random
import re
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import harness
from cases_send import PREPARATION
from client_compare import AMBIGUOUS, ID, NOW, REFUSED, ask, state_home
from client_sides import PYTHON, RUST, TRACEBACK, Fixed, Seen, answered, environment, problem_of, run, signature_is_good
from reads_compare import CLOCK_SLACK_SEC, Side, ids_of
from rust_probe import ROOT, program

EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
SEED = 20261227
RANDOM_BODIES = 2000
BODIES_AT_ONCE = 120
RANDOM_FILES = 400
WORKERS = max(2, (os.cpu_count() or 2) - 2)
DIVIDER = "=" * 60
PROCESS = re.compile(r"pid\d+")
ANY_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\+00:00)?")
# The words of a reader of JSON are its own (S3-D10).
NOT_JSON = re.compile(r"(not JSON: ).*")
RANDOM_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

FIXTURES = os.path.join(ROOT, "tests", "letter_fixtures")
SHA = "9f2c1e0b7a6d5c4b3a291807f6e5d4c3b2a1908f7e6d5c4b3a2918070f6e5d4c"
ATTACHMENT = {"type": "image", "mime": "image/png", "name": "a b.png", "sha256": SHA, "bytes": 48213, "path": "/tmp/x/a b.png", "width": 920, "height": 210}
WHOLE = {
    "format": "tabc.letter.v1",
    "text": "본문\n\t둘째 줄 \u202e\u0007 🐳",
    "fields": [{"name": "종류\n", "value": "a\nb\u2028"}, {"name": "x", "value": ""}],
    "attachments": [ATTACHMENT, {**ATTACHMENT, "type": "file", "mime": "text/x-a.b+c", "bytes": 1.0}],
    "origin": {"tool": "tabc", "source_id": "s", "app": "Text", "bundle_id": "a.b", "made_at": "2026-12-16T20:14:00+09:00"},
    "ext": {"a": {"b": [1, None, True]}},
}
# Values that stand in for one of a letter.
ODD_VALUES = (
    None, True, False, 0, -1, 1, 1.0, 1.5, -0.0, 1e16, 1.5e300, 1e-7, 2**53 - 1, 2**53, -(2**53), "", " ", "a", "a" * 64, "0" * 64, "a" * 128, "a" * 256, "a" * 1025, "가" * 255, "가" * 256, "\n", "\x7f", "\u2028", "\u200e", "\ud7ff",
    ".", "..", "a/b", "/", "/a", "//a", "/a/", "/a/../b", "/a/./b", "/a/..", "/.a", "/a..b/c", "/a\n", "image", "file", "image/png", "image/", "/png", "Image/png", "a/b/c", "a/b_c", "tabc.letter.v1", "tabc.letter.v2", "tabc.letter.",
    "it's \"q\"", "'" * 80, [], {}, [1], [[]], {"a": 1}, {"a": {}}, {"name": "a", "value": "b"}, [{"name": "a", "value": "b"}] * 3, [ATTACHMENT] * 16, [ATTACHMENT] * 17, {"tool": "x"},
)
ODD_TIMES = (
    "2026-12-16T20:14:00Z", "2026-02-29T00:00:00Z", "2028-02-29T00:00:00Z", "1900-02-29T00:00:00Z", "2000-02-29T00:00:00Z", "0000-01-01T00:00:00Z", "0000-02-29T00:00:00Z", "9999-12-31T23:59:59Z", "2026-13-01T00:00:00Z", "2026-00-01T00:00:00Z",
    "2026-01-00T00:00:00Z", "2026-01-32T00:00:00Z", "2026-04-31T00:00:00Z", "2026-01-01T24:00:00Z", "2026-01-01T23:60:00Z", "2026-01-01T23:59:60Z", "2026-01-01T00:00:00.1Z", "2026-01-01T00:00:00.123456789Z", "2026-01-01T00:00:00.1234567890Z",
    "2026-01-01T00:00:00.Z", "2026-01-01T00:00:00+23:59", "2026-01-01T00:00:00-24:00", "2026-01-01T00:00:00+00:60", "2026-01-01T00:00:00", "2026-01-01 00:00:00Z", "2026-01-01t00:00:00z", "２026-01-01T00:00:00Z", "2026-01-01T00:00:00+0900", "2026-01-01T00:00:00Z ",
)
ABSENT = object()
# Pieces that are put into the text of a letter.
PIECES = (
    '"', "\\", "{", "}", "[", "]", ",", ":", " ", "\n", "\x00", "\x1f", "\\u0000", "\\ud800", "\\udc00", "\\ud83d\\udc33", "\\u00e", "\\x", "\\/", "NaN", "Infinity", "-Infinity", "-", "0", "01", "1.", ".5", "1e5", "1E+400", "1e", "9" * 32, "9" * 33,
    "1." + "0" * 31, "true", "null", '"format":"tabc.letter.v1",', '"format":"tabc.letter.v9",', '"format":1,', '"text":"x",', '"a":{"a":1,"a":2},', "\ufeff", "가", "🐳", "[" * 14, "[" * 15, "]" * 15, '{"a":' * 15, "\\", '"\\"', "\t", "\u3000", "\u00a0",
)
TEXTS = (
    "", "a", "\n", "plain\x1b[31m \u202e text\n", "{", "{}", "[]", '{"format": "tabc.letter"}', '{"format": "other"}', '{"a": {"format": "tabc.letter.v1"}}', '["tabc.letter.v1"]', ' \t\r\n{"format": "tabc.letter.v1", "text": "t"}\n',
    '\u3000{"format": "tabc.letter.v1", "text": "t"}', '{"format": "tabc.letter.v1"', '{"for\\u006dat": "tabc.letter.v1", "text": "t"}', '{"format": "tabc.letter.\\u0076\\u0031", "text": "t"}', '{"format": "tabc.letter.\\n\\u202e"}', '{"format": "tabc.letter.\\ud800"}',
    '{"format" "tabc.letter.v1"}', '{"format": x "tabc.letter.v1"}', '{"x": "format": "tabc.letter.v1"}', '{"format": "a", "format": "tabc.letter.v1", "text": "t"}', '{"format": {"a": 1}, "format": "tabc.letter.v1"}', '{"format": "tabc.letter.v1", "text": "t"} x',
    '{"format": "tabc.letter.v1", "text": "' + "x" * 65_600 + '"}', '{"format": "tabc.letter.v1", "' + "k" * 70 + '": 1, "' + "k" * 70 + '": 1}', '{"format": "tabc.letter.v1", "text": "t", "it\'s": 1}', '{"format": "tabc.letter.v1", "text": "t", "ext": {"가\\n": 1}}',
)


def fixtures():
    found = []
    for name in sorted(os.listdir(FIXTURES)):
        with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
            found.append(fh.read())
    return found


def places(value, at=()):
    """The way to every value inside a value."""
    inner = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, one in inner:
        yield (*at, key)
        yield from places(one, (*at, key))


def letters_with_one_change():
    """The texts of the whole letter with each of its values left out, and with every odd value in
    its place."""
    for way in places(WHOLE):
        for value in (ABSENT, *(ODD_TIMES if way[-1] == "made_at" else ()), *ODD_VALUES):
            letter = holder = copy.deepcopy(WHOLE)
            for key in way[:-1]:
                holder = holder[key]
            if value is ABSENT:
                del holder[way[-1]]
            else:
                holder[way[-1]] = copy.deepcopy(value)
            yield json.dumps(letter, ensure_ascii=False)


def changed_letter(rng):
    """The text of a letter with one or more changes to its fields or its characters."""
    letter = copy.deepcopy(WHOLE)
    for _ in range(rng.choice((0, 1, 1, 1, 2))):
        *way, last = rng.choice(list(places(letter)))
        holder = letter
        for key in way:
            holder = holder[key]
        what = rng.random()
        if what < 0.25:
            del holder[last]
        elif what < 0.35 and isinstance(holder, dict):
            holder[rng.choice(("a", "", "가\n", "x" * 70, "name", "text", "width"))] = copy.deepcopy(rng.choice(ODD_VALUES))
        else:
            holder[last] = copy.deepcopy(rng.choice(ODD_TIMES if last == "made_at" else ODD_VALUES))
    if rng.random() < 0.3 and isinstance(letter, dict):
        for name in rng.sample(sorted(letter), rng.randint(0, len(letter))):
            if name not in ("format", "text"):
                del letter[name]
    text = json.dumps(letter, ensure_ascii=rng.random() < 0.3, separators=rng.choice(((",", ":"), (", ", ": "))))
    if rng.random() < 0.35:
        for _ in range(rng.randint(1, 3)):
            at, piece = rng.randrange(len(text) + 1), rng.choice(PIECES)
            if rng.random() < 0.5:  # where a value or a key may stand
                at = rng.choice([m.end() for m in re.finditer(r"[{\[:,]", text)] or [at])
            text = text[:at] + piece + text[at + rng.choice((0, 0, 1, 5)) :]
    return text


def id_of(number):
    return f"{number:08x}-0000-4000-8000-000000000000"


class Post:
    """What a server of part 1 knows: messages by id. It gives and marks them as tabd does."""

    def __init__(self, messages):
        self.messages, self.marks = messages, []

    def __call__(self, first, headers, body):
        method, target, _ = first.split(" ")
        path = urlsplit(target).path
        if path == "/mailbox":
            return answered(200, {"unread": [{"message_id": one} for one in self.messages][: int(parse_qs(urlsplit(target).query)["limit"][0])]})
        if path == "/pull":
            return answered(200, {"messages": list(self.messages.values())})
        asked = json.loads(body)
        if path == "/reopen":
            return answered(200, self.messages[asked["message_id"]])
        self.marks.append((asked["message_id"], asked["state"]))
        return answered(200, {"ok": True})


def message(number, body, **more):
    return {"id": id_of(number), "sender_id": "b", "from": "b", "subject": "s", "priority": "next", "state": "INJECTED", "body": body, **more}


def show(home, args, messages):
    """The two runs of a command over these messages, and the marks each made."""
    seen = []
    for command in (PYTHON, RUST):
        post = Post(messages)
        with Fixed(post) as server:
            seen.append((Seen(*run(command, args, environment(home, server.url))), post.marks))
    return seen


def body_cases(home, first, bodies):
    """[(name, problem)] of `read` over these bodies."""
    messages = {id_of(first + n): message(first + n, body) for n, body in enumerate(bodies)}
    (python, python_marks), (rust, rust_marks) = show(home, ("read", "--node", "a", "--limit", str(len(bodies))), messages)
    if TRACEBACK in python.err:
        return [(f"bodies {first}", f"python failed: {python.err[-300:]}")]
    if (python.code, python.err, python_marks) != (rust.code, rust.err, rust_marks):
        return [(f"bodies {first}", f"python {python.code} {python.err} {len(python_marks)} rust {rust.code} {rust.err} {len(rust_marks)}")]
    parts = [NOT_JSON.sub(r"\1<why>", seen.out).split(f"\n{DIVIDER}\nid      ") for seen in (python, rust)]
    if len(parts[0]) != len(parts[1]):
        return [(f"bodies {first}", "not as many messages")]
    found = [(f"the end of {first}", "" if parts[0][0] == parts[1][0] else "differs")]
    for one, two, body in zip(parts[0][1:], parts[1][1:], bodies):
        found.append((f"body {body[:3000]!r}", "" if one == two else f"python {one[-400:]!r}\n      rust   {two[-400:]!r}"))
    return found


REPLY = {"id": ID, "subject": "앞 편지"}
HEADS = (
    {}, {"state": "CLAIMED"}, {"state": "READ"}, {"state": "PROCESSED"}, {"state": None}, {"reply_to": REPLY}, {"reply_to": {"id": ID}}, {"reply_to": {"id": ID, "subject": None}}, {"reply_to": {"subject": "x"}}, {"reply_to": None}, {"reply_to": "x"}, {"reply_to": {"id": "short", "subject": ""}},
    {"sender_id": None}, {"sender_id": ""}, {"body": None}, {"body": ""}, {"body": "끝에 줄바꿈\n"}, {"body": json.dumps(WHOLE)}, {"body": "\x1b[1m\u202e"},
)


def head_cases(home):
    """[(name, problem)]: what stands around a body, in every command that shows one."""
    found = []
    for n, head in enumerate(HEADS):
        messages = {id_of(n): {**message(n, "본문"), **head}}
        for args in (("read", "--node", "a"), ("open", "--node", "a", "--id", id_of(n)), ("open", "--node", "a", "--id", id_of(n), "--raw"), ("pull", "--node", "a"), ("pull", "--node", "a", "--mode", "full")):
            (python, python_marks), (rust, rust_marks) = show(home, args, messages)
            problem = problem_of(python, rust) or ("" if python_marks == rust_marks else f"marks {python_marks} {rust_marks}")
            found.append((f"{args[0]} {args[-1]}: {head}", problem))
    return found


def told(answers):
    """A server that gives the answers of a list, one after the other, and then the last again."""
    left = list(answers)
    return lambda *request: left.pop(0) if len(left) > 1 else left[0]


def talk(home, args, answers, cwd=None):
    """The two runs of a command over a list of answers, with the requests each made."""
    seen = []
    for command in (PYTHON, RUST):
        with Fixed(told(answers)) as server:
            code, out, err = run(command, args, environment(home, server.url), cwd=cwd)
        asked = []
        for first, headers, body in server.got:
            if not signature_is_good(home, first, headers, body):
                raise harness.Unmeasured(f"a signature that is not the one of the request: {args}")
            method, target, _ = first.split(" ")
            asked.append((method, target, headers["x-node"], json.loads(RANDOM_ID.sub("<id>", body.decode("utf-8")) or "null")))
        texts = (NOT_JSON.sub(r"\1<why>", text) for text in (out, err))
        seen.append(Seen(code, *texts, asked))
    return seen


OPENED = answered(200, message(1, "본문", id=ID))
MAIL = answered(200, {"unread": [{"message_id": ID}, {"message_id": id_of(2)}]})
MARKED = answered(200, {"ok": True})
NO_MARK = answered(200, {"ok": False, "msg": "out of order"})
NOTHING = answered(200, {"unread": []})
BAD = answered(500, {"error": "busy"})


def answer_cases():
    """[(name, arguments, answers)]: what tabd can say to `read`, `open` and `pull`."""
    read, opened, pull = ("read", "--node", "a"), ("open", "--node", "a", "--id", ID[:8]), ("pull", "--node", "a", "--mode", "full")
    many = answered(200, {"unread": [{"message_id": ID}] * 200})
    refusals = [answered(status, body) for status in (400, 401, 404, 409, 500) for body in ({"error": "왜 'x'"}, {}, REFUSED, b"")]
    found = [(f"{args[0]}, refusal {n}", args, [raw]) for args in (read, opened, pull) for n, raw in enumerate(refusals)]
    found += [(f"read, a message refused {n}", read, [MAIL, raw, OPENED, MARKED, NOTHING]) for n, raw in enumerate(refusals)]
    found += [
        ("read, no mail", read, [NOTHING]), ("read, all read", read, [MAIL, OPENED, MARKED, OPENED, MARKED, NOTHING]), ("read, some left", read, [MAIL, OPENED, MARKED, OPENED, MARKED, MAIL]), ("read, very many left", read, [MAIL, OPENED, MARKED, OPENED, MARKED, many]),
        ("read, not marked", read, [MAIL, OPENED, NO_MARK, OPENED, MARKED, MAIL]), ("read, marking fails", read, [MAIL, OPENED, BAD, OPENED, answered(200, {}), MAIL]), ("read, no count", read, [MAIL, OPENED, MARKED, OPENED, MARKED, BAD]),
        ("read, a count without a list", read, [MAIL, OPENED, MARKED, OPENED, MARKED, answered(200, {"error": "x"})]), ("read, a count with nothing", read, [MAIL, OPENED, MARKED, OPENED, MARKED, answered(503, b"")]),
        ("open, marking fails", opened, [OPENED, BAD]), ("open, not marked", opened, [OPENED, NO_MARK]), ("open, no id", opened, [answered(200, {"body": "x"}), MARKED]),
        ("pull, nothing", pull, [answered(200, {"messages": []})]), ("pull, not marked", pull, [answered(200, {"messages": [message(1, "x"), message(2, "y", state="CLAIMED")]}), NO_MARK, MARKED]), ("pull, none marked", pull, [answered(200, {"messages": [message(1, "x"), message(2, "y")]}), BAD]),
        ("pull, no list", pull, [answered(200, {})]), ("pull, a message without a subject", pull, [answered(200, {"messages": [{"id": ID}]})]),
    ]
    return found


STORED = {"id": ID, "info": {"recipients": ["b"]}, "pending": {"b": 3}}
TAC = {"name": "이름", "tac_id": ID, "closed_at": None}
CLOSED = {**TAC, "closed_at": "2026-03-02T23:04:05+00:00"}
BLOCKED = {"would_send": False, "error": "unread mail", "code": "UNREAD_BLOCKED", "details": {"messages": [{"id": ID, "from": "b", "subject": "s"}, {}], "more": 4}}


def send_cases(work):
    """[(name, arguments, answers, folder)] of part 3."""
    to_b, stored = ("send", "--sender", "a", "--to", "b", "--subject", "s"), [answered(200, STORED)]
    folder = os.path.join(work, "files")
    os.makedirs(os.path.join(folder, "sub"))
    files = {
        "a.png": b"png", "b.TXT": "글".encode(), "none": b"", "c.tar.gz": b"1", "d.svgz": b"1", ".png": b"1", "..png": b"1", "e.JPG": b"1", "f.webp": b"1", "g.unheard": b"1", "h.gz": b"1", "i.tgz": b"1", "가 나.pdf": b"%PDF", "j.png.Z": b"1", "k.TAR.GZ": b"1", "l.": b"1", "m.b.html": b"1", "n.png.bz2": b"1", "o.TGZ": b"1", "p.Gz": b"1",
        "line\nend.txt": b"1", "crlf.txt": b"a\r\nb\rc\n", "bad.txt": b"a\xff", "bom.txt": b"\xef\xbb\xbfa", "letter.txt": json.dumps(WHOLE).encode(), "sub/deep.csv": b"1,2",
    }
    for name, data in files.items():
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
    with open(os.path.join(folder, "large.bin"), "wb") as fh:
        fh.truncate(32 * 1024 * 1024 + 1)
    with open(os.path.join(folder, "most.bin"), "wb") as fh:
        fh.truncate(32 * 1024 * 1024)
    os.symlink("a.png", os.path.join(folder, "link.txt"))
    os.symlink("nowhere", os.path.join(folder, "broken.txt"))
    os.symlink("sub", os.path.join(folder, "other"))
    os.mkfifo(os.path.join(folder, "fifo"))
    with open(os.path.join(folder, "closed.txt"), "wb"):
        pass
    os.chmod(os.path.join(folder, "closed.txt"), 0)
    found = [(f"--file {name!r}", (*to_b, "--body", "t", "--file", name), stored) for name in [*files, "large.bin", "most.bin", "link.txt", "broken.txt", "other/deep.csv", "other", "fifo", "closed.txt", "a.png/", "nothing.txt", "./a.png", "sub/../a.png", folder + "/a.png"]]
    found += [(f"--body-file {name}", (*to_b, "--body-file", name, *more), stored) for name in ("b.TXT", "crlf.txt", "bom.txt", "none", "letter.txt", "bad.txt", "nothing.txt", "sub") for more in ((), ("--plain",))]
    found += [(f"--letter-file {name}", (*to_b, "--letter-file", name), stored) for name in ("letter.txt", "a.png", "bad.txt", "none", "nothing.txt", "sub", "most.bin", "closed.txt", "")]
    found += [(f"--body {text[:60]!r} {' '.join(more)}", (*to_b, f"--body={text}", *more), stored) for text in TEXTS if len(text) < 60_000 and "\0" not in text for more in ((), ("--plain",))]
    found += [(f"--letter-file {' '.join(more)}", (*to_b, "--letter-file", "letter.txt", *more), stored) for more in (("--body", ""), ("--body-file", "none"), ("--file", "a.png"), ("--plain",))]
    found += [(f"{count} files", (*to_b, "--body", "t", *("--file", "a.png") * count), stored) for count in (2, 16, 17)]
    found += [("a letter that is too large", (*to_b, "--plain", "--body", "x" * 65_536), stored), ("files without a text", (*to_b, "--file", "a.png"), stored), ("no body", to_b, stored), ("an empty --body-file", (*to_b, "--body", "x", "--body-file", ""), stored)]
    people = ("send", "--sender", "a", "--subject", "s", "--body", "x")
    answers = [answered(200, {**STORED, "info": {"recipients": ["b", "c"]}, "pending": {}})]
    for more in (("--to", "b,c"), ("--to", "b, c ,,b"), ("--to", "b", "--to", "c"), ("--to", "b", "--to", "b", "--to", "d\u3000"), ("--to", ","), ("--to", ""), (), ("--broadcast",), ("--broadcast", "--to", "b"), ("--tac", ""), ("--tac", ID), ("--tac", ID, "--broadcast"), ("--tac", " ")):
        for check in ((), ("--check",)):
            found.append((f"for {more} {check}", (*people, *more, *check), answers if not check else [answered(200, {"would_send": True, "recipients": ["b"], "checked_at": "2026"})]))
    looked = {
        "exact": {"exact": TAC}, "closed": {"exact": CLOSED}, "closed and similar": {"exact": CLOSED, "similar": [TAC, CLOSED]}, "similar": {"exact": None, "similar": [TAC, {**CLOSED, "name": "x" * 30}]}, "nothing": {"exact": None, "similar": []},
        "empty": {}, "error": {"error": "x"},
    }
    for given in ("이름", "a b&c", " " + ID, ID.upper(), ID.replace("-", ""), "it's"):
        for name, body in looked.items():
            for check in ((), ("--check",)):
                found.append((f"--tac {given!r}, {name} {check}", (*people, "--tac", given, *check), [answered(200, body), answered(200, {**STORED, "would_send": True})]))
    for status in (400, 404, 500):
        for check in ((), ("--check",)):
            found.append((f"--tac, lookup {status} {check}", (*people, "--tac", "x", *check), [answered(status, {"error": "no"}), answered(200, {**STORED, "would_send": True})]))
    for one in (ID, ID.upper(), "{" + ID + "}", ID[:8], "", "urn:uuid:" + ID):
        found.append((f"--id {one!r}", (*to_b, "--id", one, "--body", "x"), stored))
    for more in (("--re", ID[:8]), ("--re", ""), ("--priority", "now"), ("--priority", "later"), ("--subject", ""), ("--subject", "제목\n🐳\u2028"), ("--sender", ""), ("--sender", "b/c")):
        found.append((f"with {more}", (*to_b, "--body", "x", *more), stored))
    said = [
        STORED, {**STORED, "pending": None}, {"id": ID, "info": "already stored"}, {"id": ID, "info": ""}, {"id": ID}, {"id": ID, "info": {}}, {"id": ID, "info": {"recipients": []}}, {**STORED, "pending": {"b": None, "c": 1.5}}, {**STORED, "info": {"recipients": ["c"]}},
        {**STORED, "info": {"recipients": None}}, {},
    ]
    no = [{"error": "no"}, {}, REFUSED, {**REFUSED, "details": {**REFUSED["details"], "field": "body"}}, AMBIGUOUS, {**AMBIGUOUS, "details": None}, {"code": "X"}, b"", b"<html>"]
    found += [(f"send, answer {n}", (*to_b, "--body", "x"), [answered(200, body)]) for n, body in enumerate(said)]
    found += [(f"send, HTTP {status}, body {n}", (*to_b, "--body", "x"), [answered(status, body)]) for status in (400, 404, 409, 500) for n, body in enumerate(no)]
    check = (*to_b, "--body", "x", "--check")
    would = [
        {"would_send": True, "recipients": ["b"], "checked_at": "2026"}, {"would_send": True}, {"would_send": 1, "recipients": None}, {"would_send": 0}, BLOCKED, {**BLOCKED, "details": None}, {**BLOCKED, "details": {"messages": []}}, {"would_send": None, "error": None}, {**REFUSED, "would_send": False}, {}, {"error": "x"},
    ]
    found += [(f"check, answer {n}", check, [answered(200, body)]) for n, body in enumerate(would)]
    found += [(f"check, HTTP {status}, body {n}", check, [answered(status, body)]) for status in (400, 401, 403, 404, 409, 500) for n, body in enumerate([*no, {"error": "not found"}])]
    return [(name, args, answers, folder) for name, args, answers in found]


def own_cases(home):
    """[(name, problem)] of what only the Rust command does."""
    found = []
    line = ("send", "--sender", "a", "--to", "b", "--subject", "s", "--body", "x")
    for what, raw in (("no answer", b""), ("half an answer", b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{"), ("no JSON", answered(200, b"<html>")), ("a list", answered(200, []))):
        for more in ((), ("--id", ID)):
            with Fixed(raw) as server:
                code, out, err = run(RUST, (*line, *more), environment(home, server.url))
            sent = json.loads(server.got[0][2])["message_id"]
            right = code == 1 and out == "" and err.count("\n") == 1 and f"--id {sent}" in err and "unknown" in err and len(server.got) == 1 and (not more or sent == ID)
            found.append((f"send, {what} {more} (S3-D9)", "" if right else f"{code} {out!r} {err!r} {len(server.got)} requests"))
    with Fixed(answered(200, {"id": ID, "info": {"recipients": 5}})) as server:
        code, out, err = run(RUST, (*line, "--id", ID), environment(home, server.url))
    found.append(("send, stored but the rest cannot be read", "" if code == 1 and f"{ID} is stored" in err else f"{code} {out!r} {err!r}"))
    marked = Post({id_of(1): message(1, "x"), id_of(2): message(2, "글")})
    half = b'{"id": "%s", "state": "CLAIMED", "body": "\\ud800"}' % id_of(1).encode()

    def given(first, headers, body):
        is_half = "/reopen" in first and json.loads(body)["message_id"] == id_of(1)
        return answered(200, half) if is_half else marked(first, headers, body)

    with Fixed(given) as server:
        code, out, err = run(RUST, ("read", "--node", "a"), environment(home, server.url))
    right = code == 0 and marked.marks == [(id_of(2), "READ")] and "could not open" in out and "read 1 " in out
    found.append(("half a character in a body stays unread (S3-D11)", "" if right else f"{code} {out!r} {err!r} {marked.marks}"))
    return found


def type_cases(home, work):
    """[(name, problem)]: the type of a file with every ending of Python's own table, without the
    tables of this machine (S3-D7)."""
    known = mimetypes.MimeTypes()
    endings = sorted({*known.types_map[True], *known.types_map[False], *known.suffix_map, *(".png" + e for e in known.encodings_map), ".unheard"})
    names = [name for n, ending in enumerate(endings) for name in (f"a{n}{ending}", f"b{n}{ending.upper()}", f"c{n}.x{ending}y")]
    folder = os.path.join(work, "types")
    os.mkdir(folder)
    for name in names:
        with open(os.path.join(folder, name), "wb"):
            pass
    found = []
    for first in range(0, len(names), 16):
        some = names[first : first + 16]
        with Fixed(answered(200, STORED)) as server:
            run(RUST, ("send", "--sender", "a", "--to", "b", "--subject", "s", "--body", "t", *(word for name in some for word in ("--file", name))), environment(home, server.url), cwd=folder)
        types = [one["mime"] for one in json.loads(json.loads(server.got[0][2])["body"])["attachments"]]
        wanted = [known.guess_type(name, strict=False)[0] or "application/octet-stream" for name in some]
        found += [(f"the type of {name}", "" if one == two else f"python {one} rust {two}") for name, one, two in zip(some, wanted, types, strict=True)]
    return found


def real_steps(ids):
    """Sequences of commands over the seeded ledger."""
    new = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in "456789"]
    letter = ("--file", os.path.join(FIXTURES, "schema.json"))
    return [
        [("read", "--node", "b"), ("read", "--node", "b"), ("dm", "--node", "b")],
        [("read", "--node", "d", "--limit", "1"), ("read", "--node", "d"), ("read", "--node", "x")],
        [("pull", "--node", "b"), ("pull", "--node", "b", "--mode", "full"), ("pull", "--node", "b", "--limit", "1"), ("read", "--node", "b")],
        [("open", "--node", node, "--id", one) for one in (ids["r0"], ids["injd"], ids["acc"], ids["gone"], ids["bc3"], ids["acc"][:8], "x", "") for node in "bd"],
        [("open", "--node", "b", "--id", ids["acc"], "--raw"), ("open", "--node", "b", "--id", ids["acc"], "--raw"), ("ack", "--node", "b", "--id", ids["acc"], "--state", "READ"), ("open", "--node", "b", "--id", ids["acc"])],
        [
            ("send", "--sender", "p", "--to", "a", "--subject", "제목", "--body", "본문\n", "--id", new[0]), ("send", "--sender", "p", "--to", "a", "--subject", "제목", "--body", "본문\n", "--id", new[0]), ("send", "--sender", "p", "--to", "a", "--subject", "다른", "--body", "본문\n", "--id", new[0]),
            ("send", "--sender", "p", "--to", "a", "--subject", "letter", "--body", "t", *letter, "--id", new[1], "--re", new[0]), ("send", "--sender", "p", "--to", "a,nobody", "--subject", "s", "--body", "t", "--id", new[2]), ("send", "--sender", "p", "--to", "nobody", "--subject", "s", "--body", "t", "--id", new[3]),
            ("send", "--sender", "p", "--to", "a", "--subject", "s" * 1025, "--body", "t", "--id", new[4]), ("send", "--sender", "p", "--to", "a", "--subject", "s", "--id", new[4]), ("read", "--node", "a"), ("open", "--node", "a", "--id", new[1]),
        ],
        [("send", "--sender", "b", "--to", "a", "--subject", "s", "--body", "x", "--id", new[0], *check) for check in (("--check",), ())] + [("read", "--node", "b"), ("send", "--sender", "b", "--to", "a", "--subject", "s", "--body", "x", "--id", new[0], "--check"), ("send", "--sender", "b", "--to", "a", "--subject", "s", "--body", "x", "--id", new[0])],
        [("send", "--sender", "a", "--tac", tac, "--subject", "s", "--body", "x", "--id", new[n], *check) for n, tac in enumerate(("nothing", "x")) for check in (("--check",), ())] + [("send", "--sender", "a", "--broadcast", "--subject", "s", "--body", "x", "--id", new[2])],
    ]


def without_times(rows, began):
    """The rows in one order, without the number of the process that answered. Every time since
    `began` is <now>, and a later one is <later>."""

    def one(match):
        moment = datetime.datetime.fromisoformat(match.group(0) if match.group(1) else match.group(0) + "+00:00").timestamp()
        if moment < began - CLOCK_SLACK_SEC:
            return match.group(0)
        return NOW if moment <= time.time() + CLOCK_SLACK_SEC else "<later>"

    text = PROCESS.sub("pid<n>", ANY_TIME.sub(one, json.dumps(rows, default=repr)))
    return {table: sorted(found or (), key=repr) for table, found in json.loads(text).items()}


def real_run(prepared, work, server, is_rust, number, steps, command, config):
    """What each step of one sequence gave with one kind of server and of command, and the rows. An
    id that was neither there before nor given is <new>."""
    side = Side(prepared, os.path.join(work, f"{server.name}-{number}-{os.path.basename(command[0])}"), server, is_rust)
    began = side.world.epoch = int(time.time())
    if config:
        with open(os.path.join(side.world.home, "config.json"), "x", encoding="utf-8") as fh:
            json.dump(config, fh)
    known = set(RANDOM_ID.findall(json.dumps([side.table_rows(), steps], default=repr)))

    def named(text):
        return RANDOM_ID.sub(lambda found: found.group(0) if found.group(0) in known else "<new>", text)

    with side.serving():
        seen = [ask(side, command, args) for args in steps]
        rows = json.loads(named(json.dumps(without_times(side.table_rows(), began))))
    return [Seen(one.code, named(one.out), named(one.err)) for one in seen], {table: sorted(found, key=repr) for table, found in rows.items()}


def real_cases(prepared, work, servers, pool, steps_of=real_steps, config=None):
    """[(name, problem)] of the same sequences of commands, given by the ids of the seeded ledger,
    with every kind of server and of command."""
    ids = ids_of(Side(prepared, os.path.join(work, "ids"), *servers[0]).world.db)
    runs = [
        (server.name, number, steps, [pool.submit(real_run, prepared, work, server, is_rust, number, steps, command, config) for command in (PYTHON, RUST)])
        for server, is_rust in servers
        for number, steps in enumerate(steps_of(ids))
    ]
    found = []
    for server, number, steps, both in runs:
        (python, python_rows), (rust, rust_rows) = (one.result() for one in both)
        for args, one, two in zip(steps, python, rust):
            found.append((f"{server} tabd: {' '.join(args)[:100]}", problem_of(one, two)))
        for table, rows in python_rows.items():
            differ = [pair for pair in zip(rows, rust_rows[table]) if pair[0] != pair[1]]
            problem = f"{differ[:3] or (rows, rust_rows[table])}" if rows != rust_rows[table] else ""
            found.append((f"{server} tabd: {table} after steps {number}", problem))
    return found


def main():
    for name in ("tabc", "tabd"):
        if not os.path.isfile(program(name)):
            print(f"no {name} built: cargo build --manifest-path rust/Cargo.toml")
            return EXIT_UNMEASURED
    rng = random.Random(SEED)
    bodies = [*fixtures(), *TEXTS, *(changed_letter(rng) for _ in range(RANDOM_BODIES)), *letters_with_one_change()]
    try:
        with tempfile.TemporaryDirectory(prefix="tabc-letters-compare-") as work, concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            harness.use_fake_tools(work, "#!/bin/sh\nexit 1\n")
            home = state_home(work, "letters")

            def shown(first):
                return body_cases(home, first, bodies[first : first + BODIES_AT_ONCE])

            def told_case(case):
                name, args, answers, folder = case
                return name, problem_of(*talk(home, args, answers, folder))

            def file_case(numbered):
                number, body = numbered
                path = os.path.join(work, f"letter{number}")
                with open(path, "wb") as fh:
                    fh.write(body.encode("utf-8"))
                return f"--letter-file {body[:3000]!r}", problem_of(*talk(home, ("send", "--sender", "a", "--to", "b", "--subject", "s", "--letter-file", path), [answered(200, STORED)]))

            found = [one for part in pool.map(shown, range(0, len(bodies), BODIES_AT_ONCE)) for one in part]
            found += head_cases(home)
            found += pool.map(told_case, [(*case, None) for case in answer_cases()])
            found += pool.map(told_case, send_cases(work))
            found += type_cases(home, work)
            found += own_cases(home)
            found += pool.map(file_case, enumerate(bodies[: len(TEXTS) + RANDOM_FILES]))
            python = harness.python_build("python", ROOT)
            rust = harness.Build("rust", (program("tabd"),), RUST)
            prepared = harness.prepare(os.path.join(work, "prepared"), python, PREPARATION)
            found += real_cases(prepared, work, ((python, False), (rust, True)), pool)
    except harness.Unmeasured as e:
        print(f"could not be measured: {e}")
        return EXIT_UNMEASURED
    wrong = [(name, problem) for name, problem in found if problem]
    for name, problem in wrong:
        print(f"  {name}\n      {problem}")
    print(f"seed {SEED}: {len(bodies)} bodies")
    if wrong:
        print(f"RESULT: {len(wrong)} of {len(found)} do not hold")
        return EXIT_WRONG
    print(f"RESULT: all {len(found)} hold")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
