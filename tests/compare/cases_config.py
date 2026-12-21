"""Cases for config_compare: config files, values of environment variables and state paths."""

import json
import math
import os

import harness
from python_side import paths

MANY = 5000  # more digits than Python turns into an integer
DEEP = 100_000

# (config file, or None for a directory in its place; environment; key that is wrong)
WRONG_IN_ITS_OWN_WAY = (
    (b'{"port": 0}', {}, "port"),
    (b'{"bus_url": "invalid"}', {}, "bus_url"),
    (b'{"doorbell_poll_sec": 0}', {}, "doorbell_poll_sec"),
    (b'{"attach_dirs": ["a"]}', {}, "attach_dirs"),
    (b'{"port": null}', {}, "port"),
    (b'{"bus_url": null}', {}, "bus_url"),
    (b'{"port": 1, "port": 1}', {}, "port"),
    (b'{"prot": 1}', {}, "prot"),
    (b'{"": 1}', {}, ""),
    (b"[]", {}, ""),
    (b"\xff", {}, ""),
    (None, {}, ""),
    (b"{}", {"DOORBELL_POLL_SEC": b"two"}, ""),
    (b"{}", {"TABC_BUS_URL": b"\xff"}, ""),
)


def text_of(key, value):
    return json.dumps({key: value})


def limits():
    """[(config text, word a refusal must hold)] made from the constants of paths.py."""
    top = paths.MAX_DOORBELL_POLL_SEC
    values = {
        "port": paths.DEFAULT_BUS_PORT,
        "bus_url": paths.DEFAULT_BUS_URL,
        "doorbell_poll_sec": paths.DEFAULT_DOORBELL_POLL_SEC,
        "attach_dirs": ["/a"],
    }
    if set(values) != set(paths.CONFIG_KEYS):
        raise harness.Unmeasured(f"keys without a case: {set(paths.CONFIG_KEYS) ^ set(values)}")
    found = [(text_of(key, value), key) for key, value in values.items()]
    found += [(text_of(key, None), key) for key in values]
    found += [(text_of("doorbell_poll_sec", n), "doorbell_poll_sec")
              for n in (top, int(top), math.nextafter(top, math.inf), int(top) + 1)]
    return found


def files():
    """[(config text or bytes, "")] of files that hold no JSON object, and of an empty object."""
    found = []
    for text in (
        "", "{not json", "[1]", "null", "1", '"a"', "{} x", "{}", " {} \n", "\ufeff{}",
        "{'port': 1}",
        '{"port": 01}', '{"port": 1.}', '{"port": 1,}', '{"port": +1}',
        "{" + '"port": ' + "[" * DEEP + "}",
        '{"doorbell_poll_sec": Infinity}', '{"doorbell_poll_sec": -Infinity}',
        '{"doorbell_poll_sec": NaN}',
        '{"bus_url": "http://h\n"}', b'{"bus_url": "http://\xff"}', b"\xff", b'{"port": 1}\x00',
    ):
        found.append((text, ""))
    return found


def numbers():
    """[(config text, key)] of ports and intervals."""
    found = []
    for value in ("0", "1", "65535", "65536", "-1", "-0", "1.0", "1e3", "true", '"9001"', "[]",
                  " null ",
                  "9" * 400, "9" * MANY, "[" * DEEP + "]" * DEEP):
        found.append((f'{{"port": {value}}}', "port"))
    for value in ("0", "-0.0", "-1", "5", "0.1", "1e-400", "5e-324", "1e309", "1e20", "1E1", "true",
                  '"2"', "[]",
                  "86400.000000000001", "0." + "1" * 400, "9" * 400, "-" + "9" * 400, "9" * MANY,
                  "0.30000000000000004"):
        found.append((f'{{"doorbell_poll_sec": {value}}}', "doorbell_poll_sec"))
    return found


def urls():
    """[(config text, "bus_url")] of URLs and of values that are no text."""
    found = []
    for url in (
        "", "h", "http://", "http:///", "http://:80", "ftp://h", "http:h", "http:/h", "://h",
        " http://h", "http://h ",
        "http://h", "https://h/", "HTTP://H:0080", "hTTps://h", "http://h//", "http://h/x",
        "http://h:0", "http://h:65535",
        "http://h:65536", "http://h:99999", "http://h:000080", "http://h:" + "0" * MANY + "80",
        "http://h:+8",
        "http://h:8_0", "http://h:1:2", "http://h:\u0663", "http://h:", "http://h:/", "http://h?",
        "http://h#",
        "http://h/?", "http://h:80/#", "http://h?a", "http://h#a", "http://@h", "http://u@h",
        "http://u:p@h",
        "http://h\\x", "http://%41", "http://a,b", "http://h_x", "http://h..", "http://-",
        "http://\ud55c\uae00",
        "http://\uff48", "http://h\u2100", "http://xn--bj0bj06e:80", "http://h\n", "http://h\t",
        "http://h h",
        "http://h\u007f", "http://h\u0085", "http://h\u3000", "http://[::1]", "http://[::1]:8/",
        "http://[::1]:",
        "http://[::1]x", "http://[::1", "http://::1", "http://[]", "http://[1.2.3.4]",
        "http://[::ffff:1.2.3.4]",
        "http://[::1%lo0]", "http://[v1.a]", "http://[1:2:3:4:5:6:7:8:9]", "http://[::1]]",
        "http://h]", "http://\ud800",
    ):
        found.append((text_of("bus_url", url), "bus_url"))
    for value in (8765, True, [], ["http://h"], {}):
        found.append((text_of("bus_url", value), "bus_url"))
    return found


def folders():
    """[(config text, "attach_dirs")] of folder lists and of values that are none."""
    found = []
    for dirs in (
        [], ["/"], ["/a", "/a"], ["/a b/\ud55c"], ["/a\u0085"], ["/..."], ["/.a"], ["/a/"], ["//"],
        ["//a"], ["/a//b"],
        ["/."], ["/.."], ["/a/./b"], ["/a/../b"], ["a"], [""], ["~/a"], ["/a\n"], ["/a\u0000"],
        ["/a\u007f"],
        ["/a", "b"], ["/a", 1], [None], "/a", {}, 1, ["/\ud800"],
    ):
        found.append((text_of("attach_dirs", dirs), "attach_dirs"))
    return found


def keys():
    """[(config text, key)] of unknown, doubled and escaped keys."""
    found = []
    found += [
        (text_of("prot", 1), "prot"),
        (text_of("PORT", 1), "PORT"),
        (text_of("", 1), ""),
        ('{"port": 1, "prot": 1}', "prot"),
        ('{"port": 80, "port": 9000}', "port"),
        # two wrong ones: which is named
        ('{"bus_url": "x", "port": 0}', "port"),
        ('{"attach_dirs": 1, "doorbell_poll_sec": 0, "bus_url": "x"}', "bus_url"),
        ('{"attach_dirs": 1, "doorbell_poll_sec": 0}', "doorbell_poll_sec"),
        ('{"port": 0, "bus_url": null}', "bus_url"),
        ('{"bus_url": null, "port": null}', "bus_url"),
        ('{"port": null, "prot": 1, "abc": 1}', "abc"),
        ('{"prot": 1, "prot": 1, "port": 0}', "prot"),
        ('{"port": 80, "p\\u006frt": 80}', "port"),
        ('{"p\\u006frt": 80}', "port"),
        (json.dumps({"port": 1, "bus_url": "https://h/", "doorbell_poll_sec": 3,
                     "attach_dirs": ["/a"]}), "port"),
    ]
    return found


def written():
    """[(config text or bytes, word a refusal must hold)] of all cases that are written by hand."""
    return limits() + files() + numbers() + urls() + folders() + keys()


def random_urls(rng, count):
    """[(config text, "bus_url")] of URLs put together from pieces that are nearly right."""
    schemes = ["http://"] * 6 + ["https://"] * 2 + ["HTTP://", "http:/", "ftp://", ""]
    letters = "abhz019.-_" * 4 + "[]:@/?#%\\,~ \u00e9\uff10\u2100"
    ends = [""] * 4 + [":80", ":0", ":65535", ":65536", ":007", ":", "/", ":8/", "//", "?", "/#",
                       ":8x"]
    found = []
    for _ in range(count):
        if rng.random() < 0.2:
            parts = [f"{rng.randrange(1 << 16):x}" for _ in range(rng.choice((7, 8, 8, 8, 9)))]
            if rng.random() < 0.5:
                parts[rng.randrange(len(parts))] = ""
            host = f"[{':'.join(parts)}]"
        else:
            host = "".join(rng.choice(letters) for _ in range(rng.randint(1, 6)))
        found.append((text_of("bus_url", rng.choice(schemes) + host + rng.choice(ends)), "bus_url"))
    return found


def number_texts(rng, count):
    """Texts for DOORBELL_POLL_SEC: chosen, then put together at random."""
    found = [
        "", " ", "5", " 5\t", "\x1c5\x1f", "\u30005\u0085", "\u200b5", "1_000", "\u0662", "+5",
        "-5", "0", "-0", ".5", "5.",
        "1e2", "1E+2", "0x10", "inf", "Infinity", "nan", "two", "1e20", "1e-400", "86400",
        "86400.1", "5 5", "5,0", "1__0",
    ]
    for _ in range(count):
        found.append("".join(rng.choice("0123456789..eE+-_ ") for _ in range(rng.randint(1, 6))))
    return found


def path_environments(rng, count, work):
    """[{variable: bytes}] for where the state is; HOME is not set in the first."""
    home = b"/h"
    found = [{}, {"HOME": home}, {"HOME": home, "TABC_HOME": b""}, {"HOME": home,
                                                                    "TABC_HOME": b" \t\x1c"}]
    for value in (b"", b"/", b"//", b"/h/", b"//h//", b"rel", b" /h ", b"/h/../g", b"/h\xff"):
        found.append({"HOME": value})
    link = os.path.join(work, "link")
    os.makedirs(os.path.join(work, "one", "two"))
    os.symlink(os.path.join(work, "one", "two"), link)
    for value in (b"/", b"//", b"///", b"//a", b"///a", b"a", b".", b"..", b"../..", b"a/../../b",
                  b"/a/./b//c/..", b"/../a",
                  b" /a ", b"\x1f/a\x1c", b"/a\xff ", b" \xff ", b"\xe3\x80\x80/a\xc2\x85",
                  "/\ud55c".encode(), b"~/a", b"/a b",
                  os.fsencode(link) + b"/../x", b"link/../x"):
        found.append({"HOME": home, "TABC_HOME": value})
    for _ in range(count):
        pieces = (b"/", b"/", b"//", b"a", b"b", b".", b"..", b" ", b"\xff", b"\xc3\xa9")
        value = b"".join(rng.choice(pieces) for _ in range(rng.randint(1, 8)))
        found.append({"HOME": home, rng.choice(("TABC_HOME", "HOME")): value})
    return found


def ledger_environments(work):
    """[{variable: bytes}] for where the ledger is; every state directory is inside `work`."""
    root = os.fsencode(work)
    found = []
    for state in ({"HOME": root + b"/h"}, {"HOME": root + b"/h", "TABC_HOME": root + b"/s"}):
        found.append(state)
        for value in (b"", b" ", b" /a ", b"rel", b"/a/../b", b"/a "):
            found.append({**state, "TABC_DB": value})
    return found
