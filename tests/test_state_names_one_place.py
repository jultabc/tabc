#!/usr/bin/env python3
"""Delivery state names and doorbell ledger outcome names are written in one module each.

Contract:
- The texts INJECTED, READ and PROCESSED are written only in tabus/states.py. Other modules
  import the names (INJECTED, READ, PROCESSED, SETTLED_STATES, OPENED_STATES).
- Every doorbell ledger outcome text (the OUT_* names) is written only in tabus/doorbell_poll.py.
  doorbell.py takes its DELIVER_* names from there. OTHER_MEANINGS lists the files where the
  same text names something else, with the reason.
- The shared names keep their values, so ledger rows written before this change still match.
- The outcomes that suppress a re-ring are exactly SUCCESS, SUCCESS_LEGACY, SHADOW_ONLY and TEXT_ONLY
  plus the Codex queue notified outcomes, compared as a set (the ledger query uses SQL IN).
- The server's /ack transition table accepts exactly the opened states the CLI offers.
Reads source files only. Run directly and check the exit code."""

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tabus import bus, codex_coalesce, doorbell, doorbell_poll, states  # noqa: E402

STATE_TEXTS = {states.INJECTED, states.READ, states.PROCESSED}
STATE_OWNER = "states.py"
OUTCOME_TEXTS = {v for k, v in vars(doorbell_poll).items() if k.startswith("OUT_")}
OUTCOME_OWNER = "doorbell_poll.py"
# file -> (texts, reason): the same text naming something other than a doorbell ledger outcome.
OTHER_MEANINGS = {
    "codex_coalesce.py": ({"GONE", "UNKNOWN"}, "Codex queue item and call outcomes, owned there"),
    "mcp_server.py": ({"UNKNOWN"}, "MCP error code for a request whose result is not known"),
}

fails = []


def check(name, cond):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")
    if not cond:
        fails.append(name)


state_copies, outcome_copies = [], []
src = os.path.join(ROOT, "tabus")
for fn in sorted(os.listdir(src)):
    if not fn.endswith(".py"):
        continue
    with open(os.path.join(src, fn), encoding="utf-8") as f:
        tree = ast.parse(f.read(), fn)
    allowed = OTHER_MEANINGS.get(fn, (set(), ""))[0]
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if fn != STATE_OWNER and node.value in STATE_TEXTS:
            state_copies.append(f"{fn}:{node.lineno} {node.value}")
        if fn != OUTCOME_OWNER and node.value in OUTCOME_TEXTS - allowed:
            outcome_copies.append(f"{fn}:{node.lineno} {node.value}")

check(f"state texts written only in {STATE_OWNER} ({state_copies or 'none elsewhere'})", not state_copies)
check(f"outcome texts written only in {OUTCOME_OWNER} ({outcome_copies or 'none elsewhere'})", not outcome_copies)
check("settled = READ, PROCESSED", states.SETTLED_STATES == ("READ", "PROCESSED"))
check("opened = INJECTED, READ, PROCESSED", states.OPENED_STATES == ("INJECTED", "READ", "PROCESSED"))
deliver = {k[len("DELIVER_"):]: v for k, v in vars(doorbell).items() if k.startswith("DELIVER_")}
check(
    f"every doorbell DELIVER_* is the ledger module's OUT_* ({sorted(deliver)})",
    all(getattr(doorbell_poll, "OUT_" + k, None) is v for k, v in deliver.items()) and len(deliver) == 9,
)
check(
    "ledger outcome values unchanged",
    {k: v for k, v in vars(doorbell_poll).items() if k.startswith("OUT_")}
    == {"OUT_" + v: v for v in ("SUCCESS", "SUCCESS_LEGACY", "SHADOW_ONLY", "FAILED", "UNKNOWN", "TEXT_ONLY",
                                 "STALE", "NOT_MINE", "GONE", "COALESCED", "UNSUPPORTED")}
    and len(doorbell_poll.SUPPRESSING) == len(set(doorbell_poll.SUPPRESSING)),
)
check(
    "suppressing outcomes, as a set",
    set(doorbell_poll.SUPPRESSING)
    == {"SUCCESS", "SUCCESS_LEGACY", "SHADOW_ONLY", "TEXT_ONLY"} | set(codex_coalesce.NOTIFIED_OUTCOMES),
)
check(
    "server /ack transitions = CLI opened states",
    set(bus.ALLOWED_DELIVERY_TRANSITIONS) == set(states.OPENED_STATES),
)

print("FAIL" if fails else "OK")
sys.exit(1 if fails else 0)
