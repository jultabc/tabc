"""Check that README and GUIDE describe the same four ways a session is woken.

Reads the wake table under README "## Receiving" and the session table under
GUIDE "### Sessions without a terminal", and checks: each names the doorbell, the
Codex queue (by the route register captured), the Claude Code plugin and `tabc wait`; the three that act on the
local machine say so in both; `tabc wait` says it works from another machine in
both; and both say a wake is followed by a separate read. Exits 1 on any failure.
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAME_MACHINE = "on the machine that runs `tabd`"
OTHER_MACHINE = "also works when `tabd` runs on another machine"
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
guide = section(read("GUIDE.md"), "### Sessions without a terminal")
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
        if label == "tabc wait":
            check(f"{doc}: {label} works from another machine", OTHER_MACHINE in row)
        else:
            check(f"{doc}: {label} is limited to the tabd machine", SAME_MACHINE in row.lower())

check("README: a wake is followed by a separate read", "reading it\nis a separate step" in readme)
check(
    "GUIDE: a wake is followed by a separate read",
    "tabc read --node=<your-node>" in guide and "proves the mail was received" in guide,
)

print("ALL PASS — 0 failing" if not failures else f"FAIL — {len(failures)} failing")
sys.exit(1 if failures else 0)
