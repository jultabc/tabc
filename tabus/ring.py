"""The doorbell text: one line built from a recipient's unread senders.

ring_text(senders) -> the line the notifier delivers and `tabc wait` prints, or None when it cannot be built
"""

from . import lang as tabuslang


def ring_text(senders):
    """Non-empty bus_unread_senders rows -> one line, one part per scope joined by " / "; None when the latest row lacks a sender or a count."""
    latest = senders[0]
    if not (isinstance(latest, dict) and latest.get("sender") and latest.get("count") is not None):
        return None
    parts = []
    seen_scopes = set()
    for item in senders:
        scope = item.get("tac_id")
        if scope in seen_scopes:
            continue
        seen_scopes.add(scope)
        key = "doorbell.ring_tac" if scope else "doorbell.ring"
        parts.append(tabuslang.t(
            key, who=item["sender"], unread=item["count"],
            tac=item.get("tac_name") or scope,
        ))
    return " / ".join(parts)
