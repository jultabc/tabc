"""Delivery states shared by the server and the client.

UNREAD_STATES: the states counted as unread (listing, status, doorbell).
UNOPENED_STATES: the unread states not yet opened; they block a send and wake a waiting session.
SETTLED_STATES: the states that mean read; opening one again changes nothing.
OPENED_STATES: the states a message reaches once opened; a state already in it is never lowered.
"""

INJECTED, READ, PROCESSED = "INJECTED", "READ", "PROCESSED"

UNREAD_STATES = ("ACCEPTED", "CLAIMED", INJECTED)
UNOPENED_STATES = ("ACCEPTED", "CLAIMED")
SETTLED_STATES = (READ, PROCESSED)
OPENED_STATES = (INJECTED,) + SETTLED_STATES
