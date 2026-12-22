#!/usr/bin/env python3
"""Compare tabus.nodekey (Python) with the tabc-probe binary (Rust).

Covers signing bytes (G3), verification edge inputs (G3) and key file reading (G4).
All keys live in a fresh temporary directory; the real state directory is never
touched. Exit codes: 0 every sign case and every key file case match, 1 one does not, 2 the
probe is missing or its answer cannot be read.

Run: cargo build -p tabc-probe --manifest-path rust/Cargo.toml
     python3 tests/compare/sign_compare.py [--seed N] [--cases N]
"""

import argparse
import os
import random
import stat
import sys
import tempfile

from harness import Unmeasured
from python_side import HOME, nodekey
from rust_probe import PROBE, PROBE_REFUSED, run_probe

GROUP_ORDER = 2**252 + 27742317777372353535851937790883648493
NODE_COUNT = 5
EXIT_UNMEASURED = 2  # this script's exit when a probe answer cannot be read
VERIFY_ANSWERS = {"true": True, "false": False}


def probe(args):
    """Runs the probe; returns (exit code, stdout text)."""
    code, out, _ = run_probe(args)
    return code, out.strip()


def body_args(body, tmpdir):
    """Probe arguments for a body (None = no body)."""
    if body is None:
        return ["--no-body"]
    path = os.path.join(tmpdir, "body.bin")
    with open(path, "wb") as f:
        f.write(body.encode("utf-8"))
    return ["--body-file", path]


def key_file(node):
    return nodekey.key_path(node, HOME)


def rust_sign(node, method, path, body, ts, tmpdir):
    return probe(
        ["sign", "--home", HOME, "--node", node, "--method", method, "--path", path,
         "--ts", ts] + body_args(body, tmpdir)
    )


def py_sign(node, method, path, body, ts):
    canon = nodekey.canonical_request(node, method, path, body, ts)
    return nodekey.b58encode(nodekey.sign(canon, key_file(node)))


def rust_verify(pub, sig_text, canon_args, tmpdir):
    """True or False from the probe; Unmeasured for any other exit or output."""
    code, out = probe(["verify", "--pubkey", pub, "--sig", sig_text] + canon_args)
    if code != 0 or out not in VERIFY_ANSWERS:
        raise Unmeasured("verify probe: exit %d, output %r" % (code, out[:40]))
    return VERIFY_ANSWERS[out]


def py_verify(pub, sig_text, canon):
    try:
        sig = nodekey.b58decode(sig_text)
    except ValueError:
        return False
    return nodekey.verify(pub, canon, sig)


def rand_text(rng, n):
    pool = ["a", "Z", "0", " ", "/", "?", "&", "=", "\n", "\r", "\t", "한", "글", "é", "日", "😀", "👨‍👩‍👧", "\u00a0"]
    return "".join(rng.choice(pool) for _ in range(n))


def sign_cases(rng, count):
    cases = []
    for i in range(count):
        node = "n%d" % rng.randrange(NODE_COUNT)
        method = rng.choice(["GET", "POST", "PUT", "DELETE", "get", ""])
        path = "/" + rand_text(rng, rng.randrange(0, 20))
        body = None if rng.random() < 0.15 else rand_text(rng, rng.randrange(0, 60))
        ts = str(rng.randrange(0, 2**40)) if rng.random() < 0.8 else rand_text(rng, 5)
        cases.append((node, method, path, body, ts))
    big = "x한😀" * 23400  # 187,200 bytes in UTF-8
    edges = [
        ("n0", "POST", "/send", "", "1"),
        ("n0", "POST", "/send", None, "1"),
        ("n0", "POST", "/send", "한글 본문", "1"),
        ("n0", "POST", "/send", "emoji 😀👍🏽", "1"),
        ("n0", "GET", "/inbox?node=a&since=0&x=한", None, "1700000000"),
        ("n0", "POST", "/big", big, "1"),
        ("n0", "GET", "/p", None, "123"),
        ("n0", "GET", "/p", None, "0123"),
        ("n0", "GET", "/p", None, ""),
        ("n0", "", "", "", ""),
    ]
    return edges + cases


def run_sign(rng, count):
    with tempfile.TemporaryDirectory(prefix="tabc-sign-body-") as td:
        for i in range(NODE_COUNT):
            nodekey.ensure_key(key_file("n%d" % i))
        cases = sign_cases(rng, count)
        bad = []
        for c in cases:
            code, out = rust_sign(*c, td)
            want = py_sign(*c)
            if code != 0 or out != want:
                bad.append((c[:3] + (None if c[3] is None else len(c[3]),) + c[4:], code, out[:20], want[:20]))
        # same pair: 123 vs 0123 and None vs "" must be as Python has them
        a = py_sign("n0", "GET", "/p", None, "123") == py_sign("n0", "GET", "/p", None, "0123")
        b = py_sign("n0", "GET", "/p", None, "1") == py_sign("n0", "GET", "/p", "", "1")
        return len(cases), bad, (a, b)


def small_order_cases():
    ident = bytes([1]) + bytes(31)  # y=1, the identity point (order 1)
    return ident


def on_curve(y_bytes):
    """Whether 32 bytes decode to a curve25519 point (Python reference check)."""
    p = 2**255 - 19
    d = (-121665 * pow(121666, p - 2, p)) % p
    v = int.from_bytes(y_bytes, "little")
    y = v & ((1 << 255) - 1)
    if y >= p:
        return False
    u = (y * y - 1) % p
    w = (d * y * y + 1) % p
    x2 = u * pow(w, p - 2, p) % p
    return x2 == 0 or pow(x2, (p - 1) // 2, p) == 1


def find_off_curve():
    for y in range(2, 1000):
        b = y.to_bytes(32, "little")
        if not on_curve(b):
            return b
    raise RuntimeError("no off-curve candidate")


# Verify edges where the two builds are expected to differ, by row name:
# {name: (contract difference row, Python answer, Rust answer)}.
EXPECTED_VERIFY_DIFFERENCES = {
    "small-order public key (identity, R=identity, S=0)": ("S1-D2", True, False),
}


def run_verify_edges():
    node, method, path, ts = "n0", "GET", "/edge", "42"
    body = None
    canon = nodekey.canonical_request(node, method, path, body, ts)
    pub = nodekey.public_key_b58(key_file(node))
    sig = nodekey.sign(canon, key_file(node))
    s_int = int.from_bytes(sig[32:], "little")
    ident = small_order_cases()
    flipped = bytearray(sig)
    flipped[10] ^= 1
    non_canon = sig[:32] + (s_int + GROUP_ORDER).to_bytes(32, "little")
    off = find_off_curve()
    b58 = nodekey.b58encode
    rows = [
        ("baseline valid", pub, b58(sig)),
        ("flipped byte sig", pub, b58(bytes(flipped))),
        ("non-canonical S (S+L)", pub, b58(non_canon)),
        ("small-order public key (identity, R=identity, S=0)", b58(ident), b58(ident + bytes(32))),
        ("small-order R (valid key, R=identity)", pub, b58(ident + sig[32:])),
        ("public key bytes not on curve", b58(off), b58(sig)),
        ("sig length 63", pub, b58(sig[:63])),
        ("sig length 65", pub, b58(sig + b"\x00")),
        ("sig text char outside alphabet", pub, "0" + b58(sig)[1:]),
        ("public key char outside alphabet", "0" + pub[1:], b58(sig)),
        ("empty public key", "", b58(sig)),
        ("empty sig", pub, ""),
    ]
    out = []
    with tempfile.TemporaryDirectory(prefix="tabc-verify-body-") as td:
        args = ["--node", node, "--method", method, "--path", path, "--ts", ts, "--no-body"]
        for name, p, s in rows:
            out.append((name, py_verify(p, s, canon), rust_verify(p, s, args, td)))
    return out


def run_key_files():
    results = []
    node = "kmode"
    path = key_file(node)
    nodekey.ensure_key(path)
    want = nodekey.public_key_b58(path)
    for mode in (0o600, 0o644, 0o400):
        os.chmod(path, mode)
        code, out = probe(["pubkey", "--home", HOME, "--node", node])
        results.append(("pubkey mode %04o" % mode, code == 0 and out == want, out[:16]))
    os.chmod(path, 0o600)
    # wrong length key files: both must refuse
    for n in (0, 31, 33):
        bad = key_file("klen%d" % n)
        with open(bad, "wb") as f:
            f.write(b"\x01" * n)
        try:
            nodekey.public_key_b58(bad)
            py = "accepted"
        except ValueError:
            py = "refused"
        code, _ = probe(["pubkey", "--home", HOME, "--node", "klen%d" % n])
        results.append(("key length %d: python %s, rust exit %d" % (n, py, code), py == "refused" and code == PROBE_REFUSED, ""))
    # unsafe node id: both must refuse
    code, _ = probe(["pubkey", "--home", HOME, "--node", "../x"])
    try:
        nodekey.key_path("../x", HOME)
        py = "accepted"
    except ValueError:
        py = "refused"
    results.append(("unsafe node id: python %s, rust exit %d" % (py, code), py == "refused" and code == PROBE_REFUSED, ""))
    # missing key (S1-D1): Rust refuses and creates nothing; Python creates
    miss = "kmissing"
    mpath = key_file(miss)
    code, _ = probe(["pubkey", "--home", HOME, "--node", miss])
    rust_created = os.path.exists(mpath)
    results.append(("S1-D1 rust missing key: exit %d, file created=%s" % (code, rust_created),
                    code == PROBE_REFUSED and not rust_created, ""))
    pub = nodekey.public_key_b58(mpath)
    py_created = os.path.exists(mpath)
    mode = stat.S_IMODE(os.stat(mpath).st_mode)
    results.append(("S1-D1 python missing key: created=%s mode %04o (recorded difference)" % (py_created, mode),
                    py_created, ""))
    code, out = probe(["pubkey", "--home", HOME, "--node", miss])
    results.append(("rust reads the key python just created", code == 0 and out == pub, out[:16]))
    # paths that are not UTF-8 are paths: nothing is there, so the probe refuses
    nowhere = os.fsencode(HOME) + b"/n\xff"
    code, _ = probe(["pubkey", "--home", nowhere, "--node", miss])
    results.append(("missing --home, name not UTF-8: exit %d" % code, code == PROBE_REFUSED, ""))
    code, _ = probe(["sign", "--home", HOME, "--node", miss, "--method", "GET", "--path", "/", "--ts", "1",
                     "--body-file", nowhere])
    results.append(("missing --body-file, name not UTF-8: exit %d" % code, code == PROBE_REFUSED, ""))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261219)
    ap.add_argument("--cases", type=int, default=1000)
    a = ap.parse_args()
    if not os.path.exists(PROBE):
        print("probe binary missing: " + PROBE)
        return EXIT_UNMEASURED
    rng = random.Random(a.seed)
    print("seed %d, home %s (temporary)" % (a.seed, HOME))
    total, bad, (ts_same, none_same) = run_sign(rng, a.cases)
    print("G3 sign: %d cases (%d random + edges), mismatches %d" % (total, a.cases, len(bad)))
    for b in bad[:10]:
        print("  MISMATCH", b)
    print("  python: ts '123' vs '0123' same signature? %s ; None vs '' body same signature? %s" % (ts_same, none_same))
    print("G3 verify edges (python | rust):")
    rows = run_verify_edges()
    print("  %-52s %-8s %-8s %s" % ("case", "python", "rust", "result"))
    for name, py, rs in rows:
        print("  %-52s %-8s %-8s %s" % (name, py, rs, "same" if py == rs else "different"))
    seen = {name: (py, rs) for name, py, rs in rows if py != rs}
    differ = set(seen)
    unexpected = sorted(
        n for n in differ
        if n not in EXPECTED_VERIFY_DIFFERENCES or EXPECTED_VERIFY_DIFFERENCES[n][1:] != seen[n]
    )
    vanished = sorted(set(EXPECTED_VERIFY_DIFFERENCES) - differ)
    for name in unexpected:
        print("  UNEXPECTED difference: %s (python %s, rust %s)" % ((name,) + seen[name]))
    for name in vanished:
        print("  EXPECTED difference missing (%s): %s" % (EXPECTED_VERIFY_DIFFERENCES[name][0], name))
    print("G4 key files:")
    g4 = run_key_files()
    for name, ok, extra in g4:
        print("  [%s] %s %s" % ("ok" if ok else "FAIL", name, extra))
    g4_ok = all(ok for _, ok, _ in g4)
    ok = not bad and g4_ok and not unexpected and not vanished
    print("RESULT: sign mismatches=%d, key file failures=%d, verify differences=%d"
          " (expected %d, unexpected %d, missing %d)"
          % (len(bad), sum(1 for _, o, _ in g4 if not o), len(differ),
             len(EXPECTED_VERIFY_DIFFERENCES), len(unexpected), len(vanished)))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        code = main()
    except Unmeasured as e:
        print("NOT MEASURED: %s" % e)
        code = EXIT_UNMEASURED
    sys.exit(code)
