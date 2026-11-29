"""Waiting for new unopened mail: the decision, the /status answer check, and the printed line.

decide(base, unopened) -> (wake, new_base)
unopened_count(answer) -> the unopened count of a /status answer, or None when the answer is malformed
wake_line(node, unopened, base, answer) -> the one line printed when waking; no subject, no body
"""

import re

UNREAD_STATES = ("ACCEPTED", "CLAIMED", "INJECTED")
UNOPENED_STATES = ("ACCEPTED", "CLAIMED")
EVERY_DEFAULT, EVERY_MIN, EVERY_MAX = 10.0, 2.0, 600.0
FAILURES_DEFAULT, FAILURES_MIN, FAILURES_MAX = 5, 1, 100
ID_SHOWN = 8
_ID_RE = re.compile(r"[0-9a-f-]+")
_NODE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def decide(base, unopened):
    """Base and current unopened counts -> (wake, new base). Wake only when the count rose; the base follows the count down."""
    return unopened > base, unopened


def unopened_count(answer):
    """A /status answer -> ACCEPTED + CLAIMED, or None unless by_state holds all three states as non-negative integers."""
    if not isinstance(answer, dict):
        return None
    by_state = answer.get("by_state")
    if not isinstance(by_state, dict):
        return None
    for state in UNREAD_STATES:
        v = by_state.get(state)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
    return sum(by_state[s] for s in UNOPENED_STATES)


def clean_id(value):
    """A message id -> its first ID_SHOWN characters when it is only 0-9, a-f and -, else "?"."""
    if isinstance(value, str) and _ID_RE.fullmatch(value):
        return value[:ID_SHOWN]
    return "?"


def clean_node(value):
    """A node name -> itself when it is 1 to 64 of A-Z, a-z, 0-9, ., _ and -, else "?"."""
    if isinstance(value, str) and _NODE_RE.fullmatch(value):
        return value
    return "?"


def wake_line(node, unopened, base, answer):
    """Node, counts and the /status answer -> the wake line: counts, the oldest unopened id prefix and sender, the read command."""
    oldest = answer.get("oldest") if isinstance(answer, dict) else None
    first = oldest.get("unopened") if isinstance(oldest, dict) else None
    if isinstance(first, dict):
        where = f" oldest {clean_id(first.get('id'))} from {clean_node(first.get('from'))}."
    else:
        where = ""
    return (
        f"tabc: {node} has new mail (unopened {unopened}, was {base}).{where}"
        f" Read with: tabc read --node {node}"
    )
