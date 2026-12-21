"""What a refused config file or environment variable is refused for, as Python and Rust write it,
and which refusal Rust owes for what Python answers."""

import ipaddress
import os
import re

from python_side import paths

VARIABLES = ("TABC_HOME", "TABC_DB", "TABC_BUS_URL", "DOORBELL_POLL_SEC", "HOME")

# The bus_url Rust takes from a config file; is_ipv6() checks the address in brackets.
ORIGIN = re.compile(r"(?i:https?)://(?:[A-Za-z0-9._-]+|\[(?P<six>[0-9A-Fa-f:.]+)\])(?::[0-9]{1,5})?/?")
SURROGATE = re.compile("[\ud800-\udfff]")
# What a refusal of a config file is about: (kind, how Python or Rust writes it after the path).
KEY = "(" + "|".join(paths.CONFIG_KEYS) + ")"
REFUSALS = (
    ("null", re.compile(rf"{KEY} is null;")),
    ("value", re.compile(rf"{KEY} (?:must|is not) ")),
    ("unknown", re.compile(r"""unknown key ["'](.*?)["'] """)),
    ("twice", re.compile(r"""not (?:JSON|a JSON object) \(key ["'](.*?)["'] appears twice""")),
    ("json", re.compile(r"(?:not JSON|not a JSON object|must be a JSON object)()")),
    ("utf-8", re.compile(r"not UTF-8()")),
    ("unreadable", re.compile(r"cannot read()")),
)
# Python stops at these before it looks at the value; Rust has no such limit.
PYTHON_LIMITS = re.compile(r"RecursionError|.*Exceeds the limit \(\d+ digits\)")


def message(python):
    """The text of a ConfigError as python_answer() gives it, with bytes that are not UTF-8
    written as the probe writes them."""
    return os.fsencode(python.split(": ", 1)[1]).decode(errors="replace")


def subject(text, config):
    """(kind, name) of what the refusal `text` is about: ("variable", its name) or one of
    REFUSALS with the key; ("unclear", text) when it is neither."""
    variable = re.match(r"(\w+)[ =]", text)
    if variable and variable[1] in VARIABLES:
        return "variable", variable[1]
    start = os.fsencode(config).decode(errors="replace") + ": "
    if text.startswith(start):
        for kind, pattern in REFUSALS:
            found = pattern.match(text[len(start) :])
            if found:
                return kind, found[1]
    return "unclear", text


def expected_refusal(python, changes, word, config):
    """(why, what it is about) of what Rust must refuse, or ("", None) when it must read the
    values. `why` is "refused" for what Python refuses too, else the number of the known
    difference; the second is as subject() gives it. `word` is the key that is wrong in the file
    when Python refuses the file. The file goes before the environment."""
    if isinstance(python, str):
        if PYTHON_LIMITS.match(python):
            return "refused", ("value", word) if word else ("json", "")
        return "refused", (subject(message(python), config)[0], word)
    url, dirs = python["file"]["bus_url"], python["file"]["attach_dirs"]
    if SURROGATE.search(url or ""):
        return "D4", ("value", "bus_url")
    if SURROGATE.search("".join(dirs or [])):
        return "D4", ("value", "attach_dirs")
    if url is not None and not is_origin(url):
        return "D3", ("value", "bus_url")
    if isinstance(python["used"], str):
        return "refused", subject(message(python["used"]), config)
    if SURROGATE.search(python["used"]["bus_url"]):
        return "D4", ("variable", "TABC_BUS_URL")
    seconds = changes.get("DOORBELL_POLL_SEC", b"").decode().strip()
    if "_" in seconds or not seconds.isascii():
        return "D5", ("variable", "DOORBELL_POLL_SEC")
    return "", None


def is_origin(url):
    shape = ORIGIN.fullmatch(url)
    return bool(shape) and (shape["six"] is None or is_ipv6(shape["six"]))


def is_ipv6(text):
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False
