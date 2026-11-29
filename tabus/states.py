"""Delivery states shared by the server and the client.

UNREAD_STATES: the states counted as unread (listing, status, doorbell).
UNOPENED_STATES: the unread states not yet opened; they block a send and wake a waiting session.
"""

UNREAD_STATES = ("ACCEPTED", "CLAIMED", "INJECTED")
UNOPENED_STATES = ("ACCEPTED", "CLAIMED")
