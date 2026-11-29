"""Waiting for new unopened mail: the decision, the /status answer check, and the printed line.

decide(base, unopened) -> (wake, new_base)
unopened(by_state) -> ACCEPTED + CLAIMED, missing states as 0 (the count tabc status shows)
unopened_count(answer) -> the same count after checking the answer, or None when it is malformed
wake_line(node, count, base, answer) -> the one line printed when waking; no subject, no body
"""

import re

from .states import UNOPENED_STATES, UNREAD_STATES

ID_SHOWN = 8  # id characters shown in the wake line
EVERY_DEFAULT, EVERY_MIN, EVERY_MAX = 10.0, 2.0, 600.0
FAILURES_DEFAULT, FAILURES_MIN, FAILURES_MAX = 5, 1, 100
_ID_RE = re.compile(r"[0-9a-f-]+")
NODE_SHOWN_MAX = 64


def decide(base, unopened):
    """Base and current unopened counts -> (wake, new base). Wake only when the count rose; the base follows the count down."""
    return unopened > base, unopened


def unopened(by_state):
    """A /status by_state -> ACCEPTED + CLAIMED, a missing state counted as 0."""
    return sum(by_state.get(s, 0) for s in UNOPENED_STATES)


def unopened_count(answer):
    """A /status answer -> unopened(by_state), or None unless by_state holds all three states as non-negative integers."""
    if not isinstance(answer, dict):
        return None
    by_state = answer.get("by_state")
    if not isinstance(by_state, dict):
        return None
    for state in UNREAD_STATES:
        v = by_state.get(state)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
    return unopened(by_state)


def clean_id(value):
    """A message id -> its first ID_SHOWN characters when it is only 0-9, a-f and -, else "?"."""
    if isinstance(value, str) and _ID_RE.fullmatch(value):
        return value[:ID_SHOWN]
    return "?"


def clean_node(value):
    """A node name -> itself when nodekey.is_safe_node_id accepts it and it is at most NODE_SHOWN_MAX characters, else "?"."""
    from .nodekey import is_safe_node_id

    if isinstance(value, str) and len(value) <= NODE_SHOWN_MAX and is_safe_node_id(value):
        return value
    return "?"


def wake_line(node, count, base, answer):
    """Node, counts and the /status answer -> the wake line: counts, the oldest unopened id prefix and sender, the read command."""
    oldest = answer.get("oldest") if isinstance(answer, dict) else None
    first = oldest.get("unopened") if isinstance(oldest, dict) else None
    if isinstance(first, dict):
        where = f" oldest {clean_id(first.get('id'))} from {clean_node(first.get('from'))}."
    else:
        where = ""
    return (
        f"tabc: {node} has new mail (unopened {count}, was {base}).{where}"
        f" Read with: tabc read --node {node}"
    )
