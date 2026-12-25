"""Does the comparison itself work? Run before it is trusted with another build.

1. The same source twice: no case may differ.
2. Builds that cannot be run: each must be reported as not measured.
3. Copies changed on purpose: each must differ, and at the place it was changed.

Exit codes: 0 all hold, 1 one of them does not, 2 something could not be run.
"""

import dataclasses
import os
import shutil
import sqlite3
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import harness
from cases_send import CASES, PREPARATION, WAITING_CASES

ROOT = os.path.dirname(os.path.dirname(harness.HERE))
EXIT_OK, EXIT_WRONG, EXIT_UNMEASURED = 0, 1, 2
SHORT_SEC = 5
COPIES_AT_ONCE = 4

# (what is changed, file, old text, new text, start of the place that must differ)
CHANGES = (
    (
        "exit code",
        "cli.py",
        'print(f"  {line}")\n        sys.exit(1)\n    print(f"stored id',
        'print(f"  {line}")\n        sys.exit(4)\n    print(f"stored id',
        "step 1 exit",
    ),
    (
        "one letter of output",
        "cli.py",
        "print(f\"stored id={r['id']}\")",
        "print(f\"Stored id={r['id']}\")",
        "step 1 stdout",
    ),
    (
        "delivery state",
        "bus.py",
        "VALUES (?,?, 'ACCEPTED', ?, ?)",
        "VALUES (?,?, 'CLAIMED', ?, ?)",
        "rows deliveries",
    ),
    (
        "a delivery row missing",
        "bus.py",
        "            for rid in valid:\n                con.execute(",
        "            for rid in valid[1:]:\n                con.execute(",
        "rows deliveries",
    ),
    (
        "search table not written",
        "bus.py",
        "(rowid, subject, body),\n            )\n            for rid",
        "(rowid, '', ''),\n            )\n            for rid",
        "search messages_fts",
    ),
    (
        "body hash",
        "bus.py",
        "                    hashlib.sha256(body.encode()).hexdigest(),\n                    reply_to,",
        "                    hashlib.sha1(body.encode()).hexdigest(),\n                    reply_to,",
        "rows messages",
    ),
    (
        "doorbell line not written",
        "bus.py",
        '        f.write(payload + "\\n")',
        "        pass",
        "rings",
    ),
    (
        "edge of the time window",
        "daemon.py",
        "> REQUEST_AUTH_WINDOW_SEC",
        ">= REQUEST_AUTH_WINDOW_SEC",
        "step 1 exit",
    ),
    (
        "one side of the time window",
        "daemon.py",
        "abs(int(ts) - int(time.time()))",
        "(int(ts) - int(time.time()))",
        "step 4 exit",
    ),
    (
        "reply to another message",
        "bus.py",
        "                    reply_to,\n                    thread,\n",
        "                    reply_to and mid,\n                    thread,\n",
        "rows messages",
    ),
    (
        "key file mode",
        "cli.py",
        "def main():\n",
        "def main():\n    import glob\n    for f in glob.glob(os.path.join(paths.home(), '.node_key.*')): os.chmod(f, 0o644)\n",
        "home files",
    ),
    (
        "mailbox time not written",
        "daemon.py",
        '            stamp_mailbox_open(con, node)\n            con.close()\n            return self._json(\n                200,\n                {\n                    "messages": [wire',
        '            con.close()\n            return self._json(\n                200,\n                {\n                    "messages": [wire',
        "rows mailbox_opens",
    ),
    (
        "update time kept on ack",
        "bus.py",
        "{col}=?, updated_at=?\n             WHERE recipient_id",
        "{col}=?, updated_at=COALESCE(updated_at, ?)\n             WHERE recipient_id",
        "rows deliveries",
    ),
    (
        "another sender accepted",
        "daemon.py",
        """if data.get("from", "") != self._acting():
                return self._json(403, {"error": "a node may send only as itself"})""",
        """if False:
                pass""",
        "step 1 status",
    ),
    (
        "size limit one byte lower",
        "send_refusal.py",
        "MAX_BODY_BYTES = 65536\n",
        "MAX_BODY_BYTES = 65535\n",
        "step 2 exit",
    ),
    (
        "a unique rule missing",
        "bus.py",
        "    updated_at   TEXT NOT NULL,\n    UNIQUE (message_id, recipient_id)\n",
        "    updated_at   TEXT NOT NULL\n",
        "structure deliveries",
    ),
    (
        "a trigger added",
        "bus.py",
        '    UNIQUE (message_id, recipient_id)\n);"""',
        '    UNIQUE (message_id, recipient_id)\n);\n'
        'CREATE TRIGGER IF NOT EXISTS added AFTER INSERT ON deliveries BEGIN SELECT 1; END;"""',
        "triggers",
    ),
)


CLIENT_CHANGE, SERVER_CHANGE = "one letter of output", "delivery state"


def copy_source(directory, change=None):
    root = os.path.join(directory, "source")
    shutil.copytree(
        os.path.join(ROOT, "tabus"),
        os.path.join(root, "tabus"),
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    if change:
        _, name, old, new, _ = change
        path = os.path.join(root, "tabus", name)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if text.count(old) != 1:
            raise harness.Unmeasured(f"{change[0]}: text found {text.count(old)} times in {name}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.replace(old, new))
    return root


def compare_all(directory, one, two, prepared, cases=CASES):
    """[(case name, differences)] for every case that differs."""
    found = []
    for n, case in enumerate(cases):
        views = [
            harness.observe(case, prepared, os.path.join(directory, f"{n}-{side}"), build, build)
            for side, build in (("one", one), ("two", two))
        ]
        diff = harness.differences(*views)
        if diff:
            found.append((case.name, diff))
    return found


# (what is broken, server or client, the program run in its place)
BROKEN = (
    ("server ends at once", "tabd", "pass"),
    ("server never says it is ready", "tabd", "import time; time.sleep(600)"),
    ("client never ends", "tabc", "import time; time.sleep(600)"),
)
# Executables that do not exist: (what, part).
MISSING = (("server program missing", "tabd"), ("client program missing", "tabc"))


def unmeasured(directory, base, prepared):
    """Names of the BROKEN builds that were compared as if they had run."""
    wrong = []
    limits = harness.COMMAND_TIMEOUT_SEC, harness.START_TIMEOUT_SEC
    harness.COMMAND_TIMEOUT_SEC, harness.START_TIMEOUT_SEC = SHORT_SEC, SHORT_SEC
    try:
        for n, (name, part, program) in enumerate(BROKEN):
            broken = dataclasses.replace(base, **{part: (sys.executable, "-c", program)})
            try:
                harness.observe(
                    CASES[1], prepared, os.path.join(directory, f"broken{n}"), broken, broken
                )
                wrong.append(name)
            except harness.Unmeasured:
                pass
        for n, (name, part) in enumerate(MISSING):
            gone = os.path.join(directory, f"missing{n}", "no-such-program")
            broken = dataclasses.replace(base, **{part: (gone,)})
            try:
                harness.observe(
                    CASES[1], prepared, os.path.join(directory, f"missing{n}"), broken, broken
                )
                wrong.append(name)
            except harness.Unmeasured:
                pass
    finally:
        harness.COMMAND_TIMEOUT_SEC, harness.START_TIMEOUT_SEC = limits
    return wrong


def unreadable(directory):
    """Names of the spoilt ledgers that were read as if nothing was wrong with them."""
    wrong = []
    for name, content in (("not a ledger", b"text " * 1000), ("no file", None), ("empty file", b"")):
        path = os.path.join(directory, name.replace(" ", "-"))
        if content is not None:
            with open(path, "wb") as fh:
                fh.write(content)
        try:
            harness.read_ledger(path, lambda v: v, 0, 0)
            wrong.append(name)
        except harness.Unmeasured:
            pass
    return wrong


def plain_table_rows(directory):
    """True when two ledgers that differ only in a plain table named like a search table differ."""
    observed = []
    for value in (1, 2):
        path = os.path.join(directory, f"extra{value}.db")
        con = sqlite3.connect(path)
        con.executescript(
            "CREATE TABLE messages(id TEXT, body TEXT);"
            "CREATE VIRTUAL TABLE messages_fts USING fts5(body);"
            "CREATE TABLE messages_fts_extra(x TEXT);"
        )
        con.execute("INSERT INTO messages_fts_extra VALUES (?)", (str(value),))
        con.commit()
        con.close()
        observed.append(harness.Observation(harness.read_ledger(path, lambda v: v, 0, 0)))
    return bool(harness.differences(*observed))


def mixes(directory, base, prepared):
    """Faults of the comparison of mixed builds, with one change made on purpose per part."""
    case = next(c for c in CASES if c.name.startswith("S1 "))
    say, keep = (next(c for c in CHANGES if c[0] == n) for n in (CLIENT_CHANGE, SERVER_CHANGE))
    faults = []
    for change, server in ((say, False), (keep, True)):
        made = os.path.join(directory, f"mix-{server}")
        os.makedirs(made)
        new = harness.python_build("new", copy_source(made, change))
        plain = harness.compare(case, prepared, made, base, new)
        differs = {mix for mix, diff in plain.items() if diff}
        part = 0 if server else 1
        if differs != {mix for mix in plain if mix[part] == "new"}:
            faults.append(f"{change[0]}: seen in {sorted(differs)}")
        intended = tuple(
            harness.Intended("D0", place, value, server)
            for place, _, value in plain[("new", "new")]
        )
        marked = os.path.join(made, "marked")
        os.makedirs(marked)
        for given, build, want in (
            (intended, new, False),  # the difference that was promised
            (intended, dataclasses.replace(base, name="new"), True),  # promised, not made
        ):
            where = os.path.join(marked, str(want))
            os.makedirs(where)
            told = harness.compare(
                dataclasses.replace(case, intended=given), prepared, where, base, build
            )
            if any(told.values()) != want:
                faults.append(f"{change[0]}: intended difference, {told}")
    return faults


def main():
    wrong = 0
    with tempfile.TemporaryDirectory(prefix="tabc-compare-") as top:
        base = harness.python_build("as released", ROOT)
        prepared = harness.prepare(os.path.join(top, "prepared"), base, PREPARATION)

        def against(number, change, cases=CASES):
            directory = os.path.join(top, f"run{number}")
            os.makedirs(directory)
            other = harness.python_build("copy", copy_source(directory, change))
            return compare_all(directory, base, other, prepared, cases)

        every = CASES + WAITING_CASES
        same = against(0, None, every)
        for name, diff in same:
            print(f"DIFFERS with itself: {name}")
            for place, a, b in diff:
                print(f"  {place}\n    {a!r:.300}\n    {b!r:.300}")
        print(f"same source: {len(every) - len(same)} of {len(every)} cases equal")
        if same:
            print(f"RESULT: {len(same)} cases differ with themselves, the rest was not run")
            return EXIT_WRONG
        for name in unmeasured(top, base, prepared):
            wrong += 1
            print(f"MISSED  {name}: not reported as unmeasured")
        print(f"builds that cannot run: {len(BROKEN) + len(MISSING) - wrong} of {len(BROKEN) + len(MISSING)} reported")
        for name in unreadable(top):
            wrong += 1
            print(f"MISSED  {name}: read as a ledger")
        if not plain_table_rows(top):
            wrong += 1
            print("MISSED  a plain table named like a search table: rows not compared")
        faults = mixes(top, base, prepared)
        wrong += len(faults)
        for fault in faults:
            print(f"WRONG  mixed builds: {fault}")
        print(f"mixed builds and intended differences: {'wrong' if faults else 'as expected'}")
        missed = 0
        with ThreadPoolExecutor(COPIES_AT_ONCE) as pool:
            all_found = list(pool.map(against, range(1, len(CHANGES) + 1), CHANGES))
        for change, found in zip(CHANGES, all_found):
            hits = [c for c, diff in found if any(p.startswith(change[4]) for p, _, _ in diff)]
            missed += not hits
            print(
                f"{'caught' if hits else 'MISSED'}  {change[0]}  ({change[4]}; {len(hits)} case(s))"
            )
    print(f"changed copies: {len(CHANGES) - missed} of {len(CHANGES)} caught")
    print(f"RESULT: {wrong + missed} wrong")
    return EXIT_WRONG if wrong or missed else EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except harness.Unmeasured as e:
        print(f"UNMEASURED: {e}")
        sys.exit(EXIT_UNMEASURED)
