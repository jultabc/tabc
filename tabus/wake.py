"""Waiting for new unopened mail: the decision, the /status answer check, and the printed line.

decide(base, unopened) -> (wake, new_base)
unopened(by_state) -> ACCEPTED + CLAIMED, missing states as 0 (the count tabc status shows)
unopened_count(answer) -> the same count after checking the answer, or None when it is malformed
shown_ring(value) -> the server's doorbell line when it is safe to print, else None
wake_line(count, answer) -> the one line printed when waking: the doorbell line, or the fallback line
"""

import re

from . import lang as tabuslang
from .states import UNOPENED_STATES, UNREAD_STATES

EVERY_DEFAULT, EVERY_MIN, EVERY_MAX = 10.0, 2.0, 600.0
FAILURES_DEFAULT, FAILURES_MIN, FAILURES_MAX = 5, 1, 100
RING_SHOWN_MAX = 500
_BLOCKED = re.compile(
    "[\\u0000-\\u001f\\u007f-\\u009f\\u2028\\u2029\\u061c\\u200e\\u200f\\u202a-\\u202e\\u2066-\\u2069\\ud800-\\udfff]"
)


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


def shown_ring(value):
    """A /status "ring" value -> itself when it is a non-blank string of at most RING_SHOWN_MAX characters with no blocked character, else None."""
    if not isinstance(value, str) or not value.strip() or len(value) > RING_SHOWN_MAX:
        return None
    if _BLOCKED.search(value):
        return None
    return value


def fallback_line(count):
    """An unopened count -> the line printed when the server's doorbell line cannot be shown."""
    return tabuslang.t("wait.ring_fallback", unread=count)


def wake_line(count, answer):
    """The unopened count and the /status answer -> the server's doorbell line when it can be shown, else the fallback line."""
    ring = shown_ring(answer.get("ring")) if isinstance(answer, dict) else None
    return ring if ring is not None else fallback_line(count)
