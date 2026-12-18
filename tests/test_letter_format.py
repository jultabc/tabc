#!/usr/bin/env python3
"""The letter format v1 rules (tabus.letter): which bodies are letters and which are not.

Checks, with no daemon and no database:
- the three example letters pass, and each broken field of an example is refused;
- bodies outside the limits are refused by `parse`, and bodies just inside them are v1;
- `classify` sorts 23 bodies into plain, v1, unknown and format-error as the format says;
- limits are written once: MAX_BODY_BYTES is the send limit and MAX_ATTACHMENTS equals the
  schema's maxItems;
- random bodies built from the examples never make `classify` raise and never make
  `parse` raise anything but LetterError (2,000 bodies and 500 deep ones by default;
  TABC_LETTER_FUZZ_FULL=1 runs 20,000 and 5,000);
- when the optional `jsonschema` package is installed, `letter.check` agrees with
  tests/letter_fixtures/schema.json on structured random changes to the examples.
"""

import collections
import copy
import json
import os
import random
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tabus import cli, letter, send_refusal  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "letter_fixtures")
EXAMPLES = ("image-with-origin.json", "fields.json", "text-only.json")
FUZZ_SEED = 20261217
FUZZ_COUNT, FUZZ_DEEP_EVERY = 2000, 4
FUZZ_FULL_COUNT = 20000


def example_bytes(name):
    with open(os.path.join(FIXTURES, name), "rb") as f:
        return f.read()


def example(name):
    return json.loads(example_bytes(name).decode("utf-8"))


HEAD = '{"format":"tabc.letter.v1","text":"x","ext":{"a":{"n":%s}}}'


def nest(k):
    return (HEAD % ("[" * k + "0" + "]" * k)).encode()


class Examples(unittest.TestCase):
    def test_the_fixture_folder_holds_exactly_the_three_examples(self):
        found = sorted(f for f in os.listdir(FIXTURES) if f.endswith(".json") and f != "schema.json")
        self.assertEqual(found, sorted(EXAMPLES))

    def test_each_example_is_a_v1_letter_within_the_body_limit(self):
        for name in EXAMPLES:
            raw = example_bytes(name)
            self.assertEqual(letter.classify(raw), letter.KIND_V1, name)
            self.assertLessEqual(len(raw), send_refusal.MAX_BODY_BYTES, name)


def attachment(d):
    return d["attachments"][0]


BROKEN_FIELDS = {
    "no text": lambda d: d.pop("text"),
    "empty text": lambda d: d.update(text=""),
    "other format": lambda d: d.update(format="tabc.letter.v2"),
    "unknown top key": lambda d: d.update(subject="x"),
    "relative path": lambda d: attachment(d).update(path="captures/a.png"),
    "dotdot path": lambda d: attachment(d).update(path="/tmp/../a.png"),
    "empty segment path": lambda d: attachment(d).update(path="/tmp//a.png"),
    "trailing slash path": lambda d: attachment(d).update(path="/tmp/a.png/"),
    "NUL in path": lambda d: attachment(d).update(path="/tmp/a\x00b.png"),
    "U+0085 in path": lambda d: attachment(d).update(path="/tmp/a\u0085b.png"),
    "name with slash": lambda d: attachment(d).update(name="../a.png"),
    "name ..": lambda d: attachment(d).update(name=".."),
    "name with newline": lambda d: attachment(d).update(name="a\nb.png"),
    "U+0085 in name": lambda d: attachment(d).update(name="a\u0085b.png"),
    "U+2028 in app": lambda d: d["origin"].update(app="a b"),
    "short sha": lambda d: attachment(d).update(sha256="abc"),
    "sha with newline": lambda d: attachment(d).update(sha256=attachment(d)["sha256"] + "\n"),
    "63 hex and newline": lambda d: attachment(d).update(sha256=attachment(d)["sha256"][:63] + "\n"),
    "upper-case sha": lambda d: attachment(d).update(sha256=attachment(d)["sha256"].upper()),
    "no sha": lambda d: attachment(d).pop("sha256"),
    "bad time": lambda d: d["origin"].update(made_at="yesterday"),
    "time with newline": lambda d: d["origin"].update(made_at="2026-12-16T20:14:00+09:00\n"),
    "no such date": lambda d: d["origin"].update(made_at="2026-02-31T00:00:00Z"),
    "offset minute 65": lambda d: d["origin"].update(made_at="2026-01-01T00:00:00+01:65"),
    "hour 24": lambda d: d["origin"].update(made_at="2026-01-01T24:00:00Z"),
    "ten fraction digits": lambda d: d["origin"].update(made_at="2026-01-01T00:00:00.1234567890Z"),
    "origin null": lambda d: d.update(origin=None),
    "origin list": lambda d: d.update(origin=[]),
    "origin string": lambda d: d.update(origin="x"),
    "ext not object": lambda d: d["ext"].update({"capture-tool": "x"}),
    "17 attachments": lambda d: d.update(attachments=[attachment(d)] * 17),
}

REFUSED_BODIES = {
    "duplicate key (top)": b'{"format":"tabc.letter.v1","text":"a","format":"tabc.letter.v2"}',
    "duplicate key (nested)": b'{"format":"tabc.letter.v1","text":"a","origin":{"tool":"x","tool":"y"}}',
    "NaN in ext": (HEAD % "NaN").encode(),
    "Infinity": (HEAD % "-Infinity").encode(),
    "lone surrogate": b'{"format":"tabc.letter.v1","text":"\\ud800"}',
    "4400-digit integer": (HEAD % ("1" + "0" * 4399)).encode(),
    "integer 2^53": (HEAD % str(2**53)).encode(),
    "1e400": (HEAD % "1e400").encode(),
    "33-char number": (HEAD % ("0." + "1" * 31)).encode(),
    "depth 17": nest(letter.MAX_DEPTH - 3 + 1),
    "depth 1103": nest(1100),
    "body over limit": (HEAD % ("1" + " " * send_refusal.MAX_BODY_BYTES)).encode(),
    "top array, depth 17": ("[" * 17 + "0" + "]" * 17).encode(),
    "top array, depth 1100": ("[" * 1100 + "0" + "]" * 1100).encode(),
    "top array of a letter": b'[{"format":"tabc.letter.v1","text":"x"}]',
    "top string": b'"tabc.letter.v1"',
    "top number": b"0",
    "empty body": b"",
}

ALLOWED_BODIES = {
    "integer 2^53-1": (HEAD % str(letter.MAX_SAFE_INT)).encode(),
    "32-char number": (HEAD % ("0." + "1" * 30)).encode(),
    "depth 16": nest(letter.MAX_DEPTH - 3),
    "offset +23:59": b'{"format":"tabc.letter.v1","text":"x","origin":{"tool":"a","made_at":"2026-01-01T00:00:00+23:59"}}',
    "leap day": b'{"format":"tabc.letter.v1","text":"x","origin":{"tool":"a","made_at":"2028-02-29T23:59:59Z"}}',
}

CLASSIFY_CASES = [
    ("plain text", b"hello", "plain"),
    ("not UTF-8", b"\xff\xfe", "plain"),
    ("other JSON", b'{"a":1}', "plain"),
    ("JSON list", b"[1]", "plain"),
    ("format nested only", b'{"a":{"format":"tabc.letter.v1"}}', "plain"),
    ("v1 example", example_bytes("text-only.json"), "v1"),
    ("v2", b'{"format":"tabc.letter.v2","text":"a"}', "unknown"),
    ("v1 failing the field rules", b'{"format":"tabc.letter.v1"}', "format-error"),
    ("v1 broken JSON", b'{"format":"tabc.letter.v1","text":', "format-error"),
    (
        "v1 no such date",
        b'{"format":"tabc.letter.v1","text":"a","origin":{"tool":"x","made_at":"2026-02-31T00:00:00Z"}}',
        "format-error",
    ),
    ("v1 origin null", b'{"format":"tabc.letter.v1","text":"x","origin":null}', "format-error"),
    (
        "duplicate format",
        b'{"format":"tabc.letter.v1","text":"a","format":"tabc.letter.v2"}',
        "format-error",
    ),
    (
        "duplicate, escaped format",
        b'{"format":"tabc\\u002eletter.v1","text":"a","text":"b"}',
        "format-error",
    ),
    ("escaped key", b'{"\\u0066ormat":"tabc.letter.v1","text":"a"}', "v1"),
    (
        "duplicate, example only in text",
        b'{"text":"{\\"format\\":\\"tabc.letter.v1\\"}","a":1,"a":2}',
        "plain",
    ),
    (
        "nested duplicate, v1 top",
        b'{"format":"tabc.letter.v1","text":"a","origin":{"tool":"x","tool":"y"}}',
        "format-error",
    ),
    ("NaN, v1 top", (HEAD % "NaN").encode(), "format-error"),
    ("NaN, no format", b'{"n":NaN}', "plain"),
    ("4400-digit integer, v1 top", (HEAD % ("1" + "0" * 4399)).encode(), "format-error"),
    ("depth 1103, v1 top", nest(1100), "format-error"),
    ("depth 1103, no format", ("[" * 1100 + "]" * 1100).encode(), "plain"),
    ("1e400, v1 top", (HEAD % "1e400").encode(), "format-error"),
    (
        "offset +01:65, v1 top",
        b'{"format":"tabc.letter.v1","text":"x","origin":{"tool":"a","made_at":"2026-01-01T00:00:00+01:65"}}',
        "format-error",
    ),
]


class Rules(unittest.TestCase):
    def test_each_broken_field_is_caught_by_check(self):
        self.assertEqual(len(BROKEN_FIELDS), 31)
        for label, change in BROKEN_FIELDS.items():
            d = copy.deepcopy(example("image-with-origin.json"))
            change(d)
            with self.subTest(label):
                self.assertIsNotNone(letter.check(d))

    def test_each_refused_body_raises_only_letter_error(self):
        self.assertEqual(len(REFUSED_BODIES), 18)
        for label, raw in REFUSED_BODIES.items():
            with self.subTest(label):
                with self.assertRaises(letter.LetterError):
                    letter.parse(raw)

    def test_bodies_just_inside_the_limits_are_v1(self):
        for label, raw in ALLOWED_BODIES.items():
            with self.subTest(label):
                self.assertEqual(letter.classify(raw), "v1")

    def test_classify_sorts_the_cases(self):
        self.assertEqual(len(CLASSIFY_CASES), 23)
        for label, raw, want in CLASSIFY_CASES:
            with self.subTest(label):
                self.assertEqual(letter.classify(raw), want)

    def test_body_size_boundary(self):
        base = '{"format":"tabc.letter.v1","text":"%s"}'
        fill = send_refusal.MAX_BODY_BYTES - len(base % "")
        self.assertEqual(letter.classify((base % ("a" * fill)).encode()), "v1")
        self.assertEqual(letter.classify((base % ("a" * (fill + 1))).encode()), "format-error")

    def test_a_body_over_the_limit_that_is_not_a_letter_is_plain(self):
        self.assertEqual(letter.classify(b"a" * (send_refusal.MAX_BODY_BYTES + 1)), "plain")

    def test_the_scanner_reads_only_the_top_object(self):
        formats, deepest = letter.scan('{"format":"tabc.letter.v1","x":{"format":"no"},"format":"b"}')
        self.assertEqual(formats, ["tabc.letter.v1", "b"])
        self.assertEqual(deepest, 2)
        self.assertEqual(letter.scan("[1]"), ([], 0))

    def test_error_text_is_one_short_line_per_problem(self):
        d = example("image-with-origin.json")
        d["origin"]["made_at"] = "2026-02-31T00:00:00Z"
        self.assertIn("origin.made_at", letter.check(d))
        raw = b'{"format":"tabc.letter.v1","text":"x\\u000ay","origin":{"tool":"t","made_at":"' + b"9" * 500 + b'"}}'
        verdict = letter.judge(raw)
        self.assertEqual(verdict.kind, "format-error")
        self.assertLess(len(verdict.error), 200)

    def test_a_number_written_as_a_float_still_counts_as_an_integer(self):
        d = example("image-with-origin.json")
        d["attachments"][0]["bytes"] = 48213.0
        self.assertIsNone(letter.check(d))
        d["attachments"][0]["bytes"] = True
        self.assertIsNotNone(letter.check(d))


class LimitsAreWrittenOnce(unittest.TestCase):
    def test_body_limit_is_the_send_limit(self):
        self.assertIs(letter.MAX_BODY_BYTES, send_refusal.MAX_BODY_BYTES)

    def test_max_attachments_equals_the_schema_max_items(self):
        with open(os.path.join(FIXTURES, "schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        self.assertEqual(letter.MAX_ATTACHMENTS, schema["properties"]["attachments"]["maxItems"])

    def test_top_level_fields_equal_the_schema_properties(self):
        with open(os.path.join(FIXTURES, "schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        self.assertEqual(set(letter.TOP_FIELDS), set(schema["properties"]))
        self.assertEqual(set(letter.ORIGIN_FIELDS), set(schema["properties"]["origin"]["properties"]))
        self.assertEqual(
            set(letter.ATTACHMENT_FIELDS), set(schema["$defs"]["attachment"]["properties"])
        )
        self.assertEqual(
            set(letter.ATTACHMENT_REQUIRED), set(schema["$defs"]["attachment"]["required"])
        )

    def test_limit_values(self):
        self.assertEqual(letter.MAX_DEPTH, 16)
        self.assertEqual(letter.MAX_NUMBER_CHARS, 32)
        self.assertEqual(letter.MAX_SAFE_INT, 2**53 - 1)
        self.assertEqual(letter.MAX_ATTACHMENT_BYTES, 32 * 1024 * 1024)
        self.assertEqual(send_refusal.MAX_BODY_BYTES, 65536)

    def test_the_reference_states_the_limits_the_code_uses(self):
        with open(os.path.join(ROOT, "docs", "reference.md"), encoding="utf-8") as f:
            text = " ".join(f.read().split())
        mib = letter.MAX_ATTACHMENT_BYTES // (1024 * 1024)
        stated = [
            f"at most {send_refusal.MAX_BODY_BYTES:,} bytes of UTF-8",
            f"{send_refusal.MAX_BODY_BYTES:,}-byte body limit",
            f"nest at most {letter.MAX_DEPTH} deep",
            f"a number is at most {letter.MAX_NUMBER_CHARS} characters",
            f"at most 2^{(letter.MAX_SAFE_INT + 1).bit_length() - 1} - 1 in size",
            f"| `attachments` | no | at most {letter.MAX_ATTACHMENTS}:",
            f"any file larger than {mib} MiB",
            f"It is at most {mib} MiB.",
            f"latest {cli.FILE_GET_TAC_LETTERS} letters of a tac",
        ]
        for phrase in stated:
            self.assertTrue(phrase in text, f"docs/reference.md does not say: {phrase}")


ALPHABET = list(b'{}[]:,"\\ 0123456789.eE+-ntrufalsNaIiy') + [0xFF, 0xC3, 0x85]
PIECES = [
    b'"format"',
    b'"tabc.letter.v1"',
    b'"tabc.letter.v2"',
    b"NaN",
    b"1e400",
    b"[" * 40,
    b"]" * 40,
    b'"\\ud800"',
    b"9" * 50,
    b"null",
    b"{",
    b"}",
]


def fuzz_bodies(count):
    """Yields (label, bytes): `count` random changes of the examples (delete, insert a
    byte, insert a piece; seed FUZZ_SEED) and, after every FUZZ_DEEP_EVERY-th, one
    object or array nested 1 to 1,500 deep."""
    rnd = random.Random(FUZZ_SEED)
    seeds = [example_bytes(n) for n in EXAMPLES]
    for i in range(count):
        b = bytearray(rnd.choice(seeds))
        for _ in range(rnd.randint(1, 6)):
            op = rnd.random()
            p = rnd.randrange(len(b) + 1)
            if op < 0.3 and b:
                del b[p : p + rnd.randint(1, 8)]
            elif op < 0.6:
                b[p:p] = bytes([rnd.choice(ALPHABET)])
            else:
                b[p:p] = rnd.choice(PIECES)
        yield "mutated", bytes(b)
        if i % FUZZ_DEEP_EVERY == 0:
            k = rnd.randint(1, 1500)
            opener = rnd.choice(["[", '{"a":'])
            closer = "]" if opener == "[" else "}"
            yield "deep", (opener * k + "0" + closer * k).encode()


class RandomBodies(unittest.TestCase):
    def test_classify_never_raises_and_parse_raises_only_letter_error(self):
        count = FUZZ_FULL_COUNT if os.environ.get("TABC_LETTER_FUZZ_FULL") else FUZZ_COUNT
        seen = collections.Counter()
        for label, raw in fuzz_bodies(count):
            seen[label, letter.classify(raw)] += 1
            try:
                letter.parse(raw)
            except letter.LetterError:
                pass
        self.assertEqual(sum(n for (label, _), n in seen.items() if label == "mutated"), count)
        self.assertGreater(seen["mutated", "format-error"], 0)
        self.assertGreater(seen["mutated", "plain"], 0)
        self.assertGreater(seen["mutated", "v1"], 0)
        self.assertGreater(seen["mutated", "unknown"], 0)
        self.assertEqual(sum(n for (label, _), n in seen.items() if label == "deep"), (count + 3) // 4)


def _structured_changes(rnd, count):
    pool = [
        None, True, False, 0, 1, -1, 1.0, 1.5, 2**53, "", "a", "x" * 300, "x" * 256, "\n", "a\nb",
        "/a//b", "/a/../b", "/ok/file.png", "/ok/dir/", "image/png", "Image/png", "image/png\n", "A" * 64,
        "9f2c1e0b7a6d5c4b3a291807f6e5d4c3b2a1908f7e6d5c4b3a2918070f6e5d4c",
        "2026-01-01T00:00:00Z", "2026-02-31T00:00:00Z", "2026-01-01T00:00:00.1234567890Z",
        "2026-01-01T00:00:00+23:59", "2026-01-01T00:00:00+24:00", "2026-01-01 00:00:00Z",
        "tabc.letter.v1", "tabc.letter.v2", "image", "file", "..", ".", "a/b", "a\u0085b",
        "a b", "\x7f", [], {}, [1], {"a": 1}, {"name": "n", "value": "v"},
        [{"name": "n", "value": "v"}],
    ]
    keys = ["format", "text", "fields", "attachments", "origin", "ext", "type", "mime", "name",
            "sha256", "bytes", "path", "width", "height", "tool", "source_id", "app", "bundle_id",
            "made_at", "value", "extra"]

    def walk(o, p=()):
        yield p
        if isinstance(o, dict):
            for k, x in o.items():
                yield from walk(x, p + (k,))
        elif isinstance(o, list):
            for i, x in enumerate(o):
                yield from walk(x, p + (i,))

    seeds = [example(n) for n in EXAMPLES]
    for _ in range(count):
        o = copy.deepcopy(rnd.choice(seeds))
        for _ in range(rnd.randint(1, 3)):
            spots = [p for p in walk(o) if p]
            if not spots:
                break
            p = rnd.choice(spots)
            parent = o
            for k in p[:-1]:
                parent = parent[k]
            op = rnd.random()
            if op < 0.5:
                parent[p[-1]] = rnd.choice(pool)
            elif op < 0.7:
                if isinstance(parent, dict):
                    del parent[p[-1]]
                else:
                    parent.pop(p[-1])
            elif isinstance(parent, dict):
                parent[rnd.choice(keys)] = rnd.choice(pool)
        yield o


class AgreesWithTheSchema(unittest.TestCase):
    def test_the_schema_states_the_length_limits_the_code_uses(self):
        with open(os.path.join(FIXTURES, "schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        defs, origin = schema["$defs"], schema["properties"]["origin"]["properties"]
        attachment = defs["attachment"]["properties"]
        self.assertEqual(attachment["name"]["maxLength"], letter.MAX_NAME_CHARS)
        self.assertEqual(attachment["mime"]["maxLength"], letter.MAX_MIME_CHARS)
        self.assertEqual(attachment["path"]["maxLength"], letter.MAX_PATH_CHARS)
        self.assertEqual(origin["made_at"]["maxLength"], letter.MAX_MADE_AT_CHARS)
        for key in letter.ORIGIN_FIELDS:
            if key != "made_at":
                self.assertEqual(origin[key]["maxLength"], letter.MAX_ORIGIN_CHARS, key)

    def test_the_schema_alone_refuses_more_than_nine_fraction_digits(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is not installed")
        with open(os.path.join(FIXTURES, "schema.json"), encoding="utf-8") as f:
            validator = Draft202012Validator(json.load(f))
        with open(os.path.join(FIXTURES, "image-with-origin.json"), encoding="utf-8") as f:
            letter_obj = json.load(f)
        for digits, valid in ((9, True), (10, False)):
            letter_obj["origin"]["made_at"] = "2026-01-01T00:00:00." + "1" * digits + "Z"
            self.assertEqual(validator.is_valid(letter_obj), valid, digits)
            self.assertEqual(letter.check(letter_obj) is None, valid, digits)

    def test_check_agrees_with_the_schema_on_structured_changes(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is not installed")
        with open(os.path.join(FIXTURES, "schema.json"), encoding="utf-8") as f:
            validator = Draft202012Validator(json.load(f))
        disagree = []
        for o in _structured_changes(random.Random(7), 5000):
            by_schema = validator.is_valid(o)
            if by_schema:
                made_at = o.get("origin", {}).get("made_at")
                by_schema = made_at is None or letter.real_time(made_at)
            if by_schema != (letter.check(o) is None):
                disagree.append(json.dumps(o)[:200])
        self.assertEqual(disagree, [])


if __name__ == "__main__":
    unittest.main()
