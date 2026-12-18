"""letter — the tabc letter JSON format v1: telling a body apart and checking it.

A letter body is a JSON object whose top-level `format` starts with "tabc.letter.".
`classify` sorts any body into plain, v1, unknown or format-error and never raises.
`parse` reads a body under the limits below and raises only LetterError.
`check` applies the v1 field rules to a parsed object.

Limits are named constants in this module. Nothing here relies on the JSON
library's own depth or integer limits: the depth is measured by `scan` before any
parsing, and numbers are measured by length before they are converted.

Exit-code table: not applicable, this module has no command line.
"""

import calendar
import json
import re
from typing import NamedTuple, Optional

from .send_refusal import MAX_BODY_BYTES

RESERVED_PREFIX = "tabc.letter."
FORMAT_V1 = "tabc.letter.v1"

KIND_PLAIN = "plain"
KIND_V1 = "v1"
KIND_UNKNOWN = "unknown"
KIND_FORMAT_ERROR = "format-error"

MAX_DEPTH = 16  # nesting of objects and arrays; the top object counts 1
MAX_NUMBER_CHARS = 32  # characters of one number token, sign, point and exponent included
MAX_SAFE_INT = 2**53 - 1  # largest integer magnitude accepted, in a number with no point or exponent
MAX_ATTACHMENTS = 16  # attachments in one letter
MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024  # largest attachment `tabc file get` will copy
MAX_NAME_CHARS = 255  # characters of an attachment name
MAX_ORIGIN_CHARS = 255  # characters of one origin value other than made_at
MAX_MIME_CHARS = 127
MAX_PATH_CHARS = 1024
MAX_MADE_AT_CHARS = 35  # characters of origin.made_at
SHA256_HEX_CHARS = 64

_CONTROL_CHARS = "\u0000-\u001f\u007f-\u009f\u2028\u2029"
CONTROL_RE = re.compile(f"[{_CONTROL_CHARS}]")
_BIDI_CHARS = "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"  # direction marks and overrides
DISPLAY_ESCAPE_RE = re.compile(f"[{_CONTROL_CHARS}{_BIDI_CHARS}]")
_NAME_BAD_RE = re.compile(f"[/{_CONTROL_CHARS}]")
MIME_RE = re.compile(r"[a-z]+/[a-z0-9.+-]+")
READ_CHUNK_BYTES = 1024 * 1024  # bytes read from a file per call
_SHA256_RE = re.compile(r"[0-9a-f]+")
_PATH_DOT_RE = re.compile(r"(^|/)\.\.?(/|$)")
_TIME_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]{1,9})?(Z|[+-]([0-9]{2}):([0-9]{2}))"
)

TOP_FIELDS = ("format", "text", "fields", "attachments", "origin", "ext")
ORIGIN_FIELDS = ("tool", "source_id", "app", "bundle_id", "made_at")
ATTACHMENT_FIELDS = ("type", "mime", "name", "sha256", "bytes", "path", "width", "height")
ATTACHMENT_REQUIRED = ("type", "mime", "name", "sha256", "bytes", "path")
ATTACHMENT_TYPES = ("image", "file")
_SHOWN_CHARS = 60  # characters of a value quoted inside an error message


class LetterError(ValueError):
    """A body that is outside the letter limits or is not a readable letter."""


class Verdict(NamedTuple):
    """What `judge` found: kind (a KIND_ value), the parsed object when there is one, the first error."""

    kind: str
    obj: Optional[dict]
    error: Optional[str]


def scan(text: str):
    """Reads `text` once, without recursion or number conversion.

    Returns (the string values of every top-level `format` key, the deepest nesting seen).
    Both are empty/zero when the text is not a JSON object; a malformed text gives what
    was read before the fault. Only keys and strings of the top-level object are decoded.
    """
    formats, depth, deepest = [], 0, 0
    i, n = 0, len(text)
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i >= n or text[i] != "{":
        return [], 0
    key, after_colon = None, False
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            raw = text[i : j + 1]
            i = j + 1
            if depth == 1:
                try:
                    s = json.loads(raw)
                except ValueError:
                    s = None
                if after_colon:
                    if key == "format" and isinstance(s, str):
                        formats.append(s)
                    key, after_colon = None, False
                else:
                    key = s
            continue
        if c in "{[":
            depth += 1
            deepest = max(deepest, depth)
            if depth == 2:
                after_colon = False
        elif c in "}]":
            depth -= 1
        elif c == ":" and depth == 1:
            after_colon = True
        elif c == "," and depth == 1:
            key, after_colon = None, False
        i += 1
    return formats, deepest


def _refuse_constant(name):
    raise LetterError(f"non-standard number {name}")


def _int(token):
    if len(token) > MAX_NUMBER_CHARS:
        raise LetterError("number too long")
    value = int(token)
    if abs(value) > MAX_SAFE_INT:
        raise LetterError("integer out of range")
    return value


def _float(token):
    if len(token) > MAX_NUMBER_CHARS:
        raise LetterError("number too long")
    value = float(token)
    if value in (float("inf"), float("-inf")):
        raise LetterError("number out of range")
    return value


def _no_duplicates(pairs):
    seen = {}
    for k, v in pairs:
        if k in seen:
            raise LetterError(f"duplicate key {_quote(k)}")
        seen[k] = v
    return seen


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for k, val in x.items():
            yield k
            yield from _strings(val)
    elif isinstance(x, list):
        for val in x:
            yield from _strings(val)


def parse(raw: bytes):
    """Reads body bytes as the top-level JSON object of a letter.

    Raises LetterError, and nothing else, for: size over MAX_BODY_BYTES, bytes that are
    not UTF-8, a top level that is not an object, nesting over MAX_DEPTH, a key that
    appears twice, NaN or Infinity, a number over the number limits, a lone surrogate,
    and text that is not JSON. Returns the dict otherwise.
    """
    if len(raw) > MAX_BODY_BYTES:
        raise LetterError("body too large")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise LetterError("not UTF-8") from None
    if not text.lstrip(" \t\r\n").startswith("{"):
        raise LetterError("top is not an object")
    if scan(text)[1] > MAX_DEPTH:
        raise LetterError("too deep")
    try:
        obj = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
            parse_int=_int,
            parse_float=_float,
        )
    except LetterError:
        raise
    except ValueError as e:
        raise LetterError(f"not JSON: {e}") from None
    for s in _strings(obj):
        try:
            s.encode("utf-8")
        except UnicodeEncodeError:
            raise LetterError("lone surrogate") from None
    return obj


def real_time(s: str) -> bool:
    """True when `s` is an RFC 3339 date-time that exists: a calendar date, hour 0-23,
    minute and second 0-59, and a zone offset of at most 23:59."""
    m = _TIME_RE.fullmatch(s)
    if not m:
        return False
    y, mo, d, h, mi, se = (int(m.group(k)) for k in range(1, 7))
    if not (
        1 <= mo <= 12
        and 1 <= d <= calendar.monthrange(y, mo)[1]
        and h <= 23
        and mi <= 59
        and se <= 59
    ):
        return False
    return m.group(8) == "Z" or (int(m.group(9)) <= 23 and int(m.group(10)) <= 59)


def _quote(value):
    """A value as it appears inside an error message: repr, cut to _SHOWN_CHARS."""
    shown = repr(value)
    return shown if len(shown) <= _SHOWN_CHARS else shown[: _SHOWN_CHARS - 3] + "..."


def _is_int(x):
    return (isinstance(x, int) and not isinstance(x, bool)) or (
        isinstance(x, float) and x.is_integer()
    )


def _string(path, value, minimum=0, maximum=None, clean=False):
    """First problem of a string field, or None: type, length range, control characters."""
    if not isinstance(value, str):
        return f"{path}: must be a string"
    if len(value) < minimum:
        return f"{path}: must not be empty" if minimum == 1 else f"{path}: too short"
    if maximum is not None and len(value) > maximum:
        return f"{path}: longer than {maximum} characters"
    if clean and CONTROL_RE.search(value):
        return f"{path}: contains a control character"
    return None


def _object(path, value, allowed, required):
    """First problem of an object's key set, or None: type, missing and unknown keys."""
    if not isinstance(value, dict):
        return f"{path}: must be an object"
    for key in required:
        if key not in value:
            return f"{path}: missing {key!r}"
    for key in value:
        if key not in allowed:
            return f"{path}: unknown field {_quote(key)}"
    return None


def _attachment_error(path, att):
    problem = _object(path, att, ATTACHMENT_FIELDS, ATTACHMENT_REQUIRED)
    if problem:
        return problem
    if att["type"] not in ATTACHMENT_TYPES or not isinstance(att["type"], str):
        return f"{path}.type: must be image or file"
    mime = att["mime"]
    problem = _string(f"{path}.mime", mime, maximum=MAX_MIME_CHARS, clean=True)
    if problem:
        return problem
    if not MIME_RE.fullmatch(mime):
        return f"{path}.mime: not a type/subtype"
    name = att["name"]
    problem = _string(f"{path}.name", name, 1, MAX_NAME_CHARS)
    if problem:
        return problem
    if _NAME_BAD_RE.search(name) or name in (".", ".."):
        return f"{path}.name: must be a file name (no slash, no control character, not . or ..)"
    sha = att["sha256"]
    problem = _string(f"{path}.sha256", sha, SHA256_HEX_CHARS, SHA256_HEX_CHARS)
    if problem:
        return problem
    if not _SHA256_RE.fullmatch(sha):
        return f"{path}.sha256: must be {SHA256_HEX_CHARS} lowercase hex characters"
    if not _is_int(att["bytes"]) or att["bytes"] < 0:
        return f"{path}.bytes: must be a non-negative integer"
    file_path = att["path"]
    problem = _string(f"{path}.path", file_path, 2, MAX_PATH_CHARS)
    if problem:
        return problem
    if (
        not file_path.startswith("/")
        or CONTROL_RE.search(file_path)
        or _PATH_DOT_RE.search(file_path)
        or "//" in file_path
        or file_path.endswith("/")
    ):
        return (
            f"{path}.path: must be absolute, with no control character, "
            "no . or .. segment and no empty segment"
        )
    for key in ("width", "height"):
        if key in att and (not _is_int(att[key]) or att[key] < 1):
            return f"{path}.{key}: must be an integer of at least 1"
    return None


def _origin_error(origin):
    problem = _object("origin", origin, ORIGIN_FIELDS, ("tool",))
    if problem:
        return problem
    for key in ORIGIN_FIELDS:
        if key not in origin:
            continue
        low = 1 if key == "tool" else 0
        high = MAX_MADE_AT_CHARS if key == "made_at" else MAX_ORIGIN_CHARS
        problem = _string(f"origin.{key}", origin[key], low, high, clean=True)
        if problem:
            return problem
    made_at = origin.get("made_at")
    if made_at is not None and not _TIME_RE.fullmatch(made_at):
        return "origin.made_at: not an RFC 3339 date-time"
    return None


def _shape_error(obj):
    """First problem in the v1 field rules, or None. Does not look at the calendar."""
    problem = _object("letter", obj, TOP_FIELDS, ("format", "text"))
    if problem:
        return problem
    if obj["format"] != FORMAT_V1:
        return f"format: must be {FORMAT_V1}"
    problem = _string("text", obj["text"], minimum=1)
    if problem:
        return problem
    if "fields" in obj:
        fields = obj["fields"]
        if not isinstance(fields, list):
            return "fields: must be a list"
        for n, item in enumerate(fields):
            where = f"fields[{n}]"
            problem = _object(where, item, ("name", "value"), ("name", "value"))
            problem = problem or _string(f"{where}.name", item["name"], minimum=1)
            problem = problem or _string(f"{where}.value", item["value"])
            if problem:
                return problem
    if "attachments" in obj:
        attachments = obj["attachments"]
        if not isinstance(attachments, list):
            return "attachments: must be a list"
        if len(attachments) > MAX_ATTACHMENTS:
            return f"attachments: more than {MAX_ATTACHMENTS}"
        for n, att in enumerate(attachments):
            problem = _attachment_error(f"attachments[{n}]", att)
            if problem:
                return problem
    if "origin" in obj:
        problem = _origin_error(obj["origin"])
        if problem:
            return problem
    if "ext" in obj:
        ext = obj["ext"]
        if not isinstance(ext, dict):
            return "ext: must be an object"
        for key, value in ext.items():
            if not isinstance(value, dict):
                return f"ext[{_quote(key)}]: must be an object"
    return None


def check(obj) -> Optional[str]:
    """First problem found in a parsed v1 letter, or None when it passes.

    The field rules come first; only a letter that passes them has its
    `origin.made_at` checked against the calendar (`real_time`).
    """
    problem = _shape_error(obj)
    if problem:
        return problem
    made_at = obj.get("origin", {}).get("made_at")
    if made_at is not None and not real_time(made_at):
        return f"origin.made_at: not a real date-time {_quote(made_at)}"
    return None


def judge(raw: bytes) -> Verdict:
    """Sorts body bytes in the order of the format's rules. Never raises.

    1. not UTF-8: plain.  2. no top-level `format` that starts with "tabc.letter.":
    plain.  3. reserved but `parse` refuses it: format-error.  4. `format` is not
    "tabc.letter.v1": unknown.  5. `check` finds a problem: format-error, else v1.
    The object is returned for unknown and v1; the error for format-error.
    """
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return Verdict(KIND_PLAIN, None, None)
    formats = scan(text)[0]
    if not any(f.startswith(RESERVED_PREFIX) for f in formats):
        return Verdict(KIND_PLAIN, None, None)
    try:
        obj = parse(raw)
    except LetterError as e:
        return Verdict(KIND_FORMAT_ERROR, None, str(e))
    if obj.get("format") != FORMAT_V1:
        return Verdict(KIND_UNKNOWN, obj, None)
    problem = check(obj)
    if problem:
        return Verdict(KIND_FORMAT_ERROR, None, problem)
    return Verdict(KIND_V1, obj, None)


def classify(raw: bytes) -> str:
    """The KIND_ of body bytes: plain, v1, unknown or format-error. Never raises."""
    return judge(raw).kind


def body_bytes(body: str) -> bytes:
    """A body string as the bytes the format rules see: UTF-8, with a lone surrogate
    kept as its three bytes so the result is not valid UTF-8 and classifies as plain."""
    return body.encode("utf-8", errors="surrogatepass")
