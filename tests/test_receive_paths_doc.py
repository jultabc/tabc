"""Check that README and GUIDE describe the same four ways a session is woken.

Reads the wake table under README "## Receiving" and the session table under
docs/reference.md "### Sessions without a terminal", and checks: each names the doorbell, the
Codex queue (by the route register captured), the Claude Code plugin and `tabc wait`; the two that act on the
local machine say so in both; the plugin and `tabc wait` say they work from another
machine in both; the plugin's period there, as written in the docs, equals
CHECK_MS * REMOTE_POLL_CHECKS in clients/claude-code/hooks/core.ts and the
`tabc wait` default period; and both say a wake is followed by a separate read.
Exits 1 on any failure.
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tabus import wake  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAME_MACHINE = "on the machine that runs `tabd`"
OTHER_MACHINE = "also works when `tabd` runs on another machine"
REMOTE_ASK = "every {} seconds"
failures = []


def check(name, condition):
    """Print PASS or FAIL for one named condition and remember failures."""
    print(("  PASS  " if condition else "  FAIL  ") + name)
    if not condition:
        failures.append(name)


def section(text, heading):
    """Return the text after a heading line up to the next heading of level 2 or 3."""
    start = text.index(heading + "\n") + len(heading) + 1
    nxt = re.search(r"^#{2,3} ", text[start:], re.M)
    return text[start : start + nxt.start()] if nxt else text[start:]


def rows(block):
    """Return the table rows (lines starting with '|', header and rule dropped)."""
    lines = [ln for ln in block.splitlines() if ln.startswith("|")]
    return lines[2:]


def row_for(table_rows, *words):
    """Return the one row that contains every given word, or None."""
    hits = [r for r in table_rows if all(w in r for w in words)]
    return hits[0] if len(hits) == 1 else None


def read(name):
    """Return the text of a file at the repository root."""
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


readme = section(read("README.md"), "## Receiving: pull is what guarantees delivery")
guide = section(read("docs/reference.md"), "### Sessions without a terminal")
tables = {"README": rows(readme), "GUIDE": rows(guide)}
keys = {
    "doorbell": ("iTerm2",),
    "Codex queue": ("captured a Codex queue route",),
    "plugin": ("tabc-push",),
    "tabc wait": ("`tabc wait`",),
}

for doc, table in tables.items():
    check(f"{doc}: the table has four rows", len(table) == 4)
    for label, words in keys.items():
        row = row_for(table, *words)
        check(f"{doc}: one row for the {label}", row is not None)
        if row is None:
            continue
        if label == "Codex queue":
            check(
                f"{doc}: --codex-queue is not given as the requirement",
                "--codex-queue" not in row or "`--codex-queue` only removes the terminal fallback" in row,
            )
            check(f"{doc}: the Codex row names the LIVE notifier", "`LIVE` mode" in row)
        if label in ("tabc wait", "plugin"):
            check(f"{doc}: {label} works from another machine", OTHER_MACHINE in row)
        else:
            check(f"{doc}: {label} is limited to the tabd machine", SAME_MACHINE in row.lower())

core = read("clients/claude-code/hooks/core.ts")
consts = {k: int(v.replace("_", "")) for k, v in re.findall(r"export const (\w+) = ([\d_]+);", core)}
period_ms = consts.get("CHECK_MS", 0) * consts.get("REMOTE_POLL_CHECKS", 0)
check("plugin: remote period = tabc wait default period", period_ms == wake.EVERY_DEFAULT * 1000)
ask = REMOTE_ASK.format(period_ms // 1000)
for doc, text in (
    ("README table", row_for(tables["README"], "tabc-push") or ""),
    ("GUIDE table", row_for(tables["GUIDE"], "tabc-push") or ""),
    ("plugin README", read("clients/claude-code/README.md")),
    ("CHANGELOG", read("CHANGELOG.md")),
):
    check(f"{doc}: states the plugin's remote period as {ask!r}", ask in text.replace("\n  ", " "))

# Each sentence about a plugin period, by what it says, and the period it must name.
PERIOD_SENTENCES = (
    ("README.md", r"asks (?:the bus|`tabd`) every (\d+) seconds", period_ms // 1000),
    ("docs/reference.md", r"asks\s+`tabd`[^.|]*?every (\d+) seconds", period_ms // 1000),
    ("clients/claude-code/README.md", r"asks tabd with `tabc status --lean` every (\d+) seconds", period_ms // 1000),
    ("clients/claude-code/README.md", r"then every (\d+) seconds while that lasts", period_ms // 1000),
    ("clients/claude-code/README.md", r"reads the wake\s+marker every (\d+) seconds", consts.get("CHECK_MS", 0) // 1000),
)
for name, pattern, want in PERIOD_SENTENCES:
    found = [int(n) for n in re.findall(pattern, read(name))]
    check(f"{name}: {pattern!r} names {want} s", bool(found) and set(found) == {want})

check("README: a wake is followed by a separate read", "reading it\nis a separate step" in readme)
check(
    "GUIDE: a wake is followed by a separate read",
    "tabc read --node=<your-node>" in guide and "proves the mail was received" in guide,
)

print("ALL PASS — 0 failing" if not failures else f"FAIL — {len(failures)} failing")
sys.exit(1 if failures else 0)
