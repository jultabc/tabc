"""Cases for sending one message, and the state they start from."""

from harness import SHARED, Case, Request, Step

OLD_TO_B = "11111111-1111-4111-8111-111111111111"
OLD_TO_A = "22222222-2222-4222-8222-222222222222"
NEW = "33333333-3333-4333-8333-333333333333"
SECOND = NEW[:-1] + "9"
MOST_BODY_BYTES = 65_536  # the documented limit of one message


def send(sender, to, body="hello", mid=NEW, *more, subject="subject"):
    return Step(
        ("send", "--sender", sender, *to, "--subject", subject, "--body", body, "--id", mid, *more)
    )


def send_file(name, mid):
    """a to b, the body taken from a file of the case."""
    return Step(
        ("send", "--sender", "a", "--to", "b", "--subject", "subject", "--id", mid)
        + ("--body-file", name)
    )


def send_letter(name, mid=NEW):
    """a to b, a tabc letter v1 taken byte for byte from a file of the case."""
    return Step(
        ("send", "--sender", "a", "--to", "b", "--subject", "subject", "--id", mid)
        + ("--letter-file", name)
    )


def send_request(signer, sender, skew=0):
    """The request `tabc send` makes, signed by `signer`."""
    payload = {
        "from": sender,
        "to": "b",
        "subject": "subject",
        "body": "hello",
        "priority": "next",
        "message_id": NEW,
    }
    return Request(signer, "/send", payload, skew)


TO_B = ("--to", "b")
LETTER = '{"format": "tabc.letter.v1", "text": "hello"}'


def open_b(mid=NEW):
    return Step(("open", "--node", "b", "--id", mid))

# a, b and c are ordinary nodes, d owes nobody an answer, p only sends events,
# x was removed.
PREPARATION = (
    *(Step(("register", "--node", n, "--kind", "claude")) for n in "abcdx"),
    Step(("register", "--node", "p", "--kind", "script", "--program")),
    Request("a", "/remove", {"node": "x", "by": "a"}),
    Step(("tac", "create", "topic", "--node", "a")),
    Step(("tac", "add", "topic", "a", "--node", "a")),
    Step(("tac", "add", "topic", "b", "--node", "a")),
    send("a", TO_B, "first hello", OLD_TO_B),
    send("c", ("--to", "a"), "unread by a", OLD_TO_A),
)

CASES = (
    Case("S0 from an empty directory", PREPARATION, (OLD_TO_A, OLD_TO_B), fresh=True),
    Case("S1 one message", (send("a", TO_B),), (NEW,)),
    Case("S2 same id and text again", (send("a", TO_B), send("a", TO_B)), (NEW,)),
    Case("S3 same id, other text", (send("a", TO_B), send("a", TO_B, "other")), (NEW,)),
    Case("S4 unread mail from the recipient", (send("a", ("--to", "c")),), (NEW,)),
    Case("S5 no recipient", (send("a", ()),), (NEW,)),
    Case("S6 a program node among them", (send("a", ("--to", "b,p")),), (NEW,)),
    Case("S7 a removed node alone", (send("a", ("--to", "x")),), (NEW,)),
    Case("S8 a removed node among them", (send("a", ("--to", "b,x")),), (NEW,)),
    Case("S8 an unregistered name among them", (send("a", ("--to", "b,nobody")),), (NEW,)),
    Case(
        "S9 reply by short id",
        (send("b", ("--to", "d"), "re hello", NEW, "--re", OLD_TO_B[:12]),),
        (NEW,),
    ),
    Case("S10 a member to a tac", (send("a", ("--tac", "topic")),), (NEW,)),
    Case("S11 not a member, to a tac", (send("d", ("--tac", "topic")),), (NEW,)),
    Case(
        "S12 a closed tac",
        (
            Step(("tac", "close", "topic", "--node", "a", "--summary", "done")),
            send("a", ("--tac", "topic")),
        ),
        (NEW,),
    ),
    Case(
        "S13 check only",
        (
            send("a", TO_B, "hello", NEW, "--check"),
            send("a", ("--to", "c"), "hello", NEW, "--check"),
        ),
        (NEW,),
    ),
    Case(
        "S15 clock edges",
        tuple(
            Step(send("a", TO_B, mid=NEW[:-1] + str(n)).args, skew=s)
            for n, s in enumerate((300, 301, -300, -301))
        ),
        tuple(NEW[:-1] + str(n) for n in range(4)),
    ),
    Case("S14 signed by one node, sent as another", (send_request("a", "c"),), (NEW,)),
    Case("S14 signed and sent by the same node", (send_request("a", "a"),), (NEW,)),
    Case("S16 the doorbell fails", (send("a", TO_B),), (NEW,), {"TABC_DOORBELL_FAIL": "1"}),
    Case(
        "S16 the doorbell fails, seen in the answer",
        (send_request("a", "a"),),
        (NEW,),
        {"TABC_DOORBELL_FAIL": "1"},
    ),
    Case(
        "S18 the size limit",
        (send_file("over.txt", NEW), send_file("most.txt", SECOND)),
        (NEW, SECOND),
        files={"most.txt": "m" * MOST_BODY_BYTES, "over.txt": "m" * (MOST_BODY_BYTES + 1)},
    ),
    Case(
        "S19 the recipient reads it",
        (
            send("a", TO_B),
            Step(("pull", "--node", "b")),
            Step(("open", "--node", "b", "--id", NEW)),
            Step(("ack", "--node", "b", "--id", NEW, "--state", "READ")),
        ),
        (NEW,),
    ),
    Case(
        "S17 text kinds",
        (send("a", TO_B, "안녕 🐳\n둘째 줄"), send("a", TO_B, "", NEW[:-1] + "9")),
        (NEW, SECOND),
    ),
    Case(
        "S20 a JSON letter, sent byte for byte",
        (send_letter("letter.json"), open_b()),
        (NEW,),
        files={"letter.json": LETTER},
    ),
    Case(
        "S21 a letter with an attachment",
        (send("a", TO_B, "hello", NEW, "--file", SHARED + "note.txt"), open_b()),
        (NEW,),
        shared_files={"note.txt": "note"},
    ),
)

# Cases that wait for real time to pass. They are left out where the set is run many times.
WAITING_CASES = (
    Case("W1 pull from an empty mailbox", (Step(("pull", "--node", "d")),), running=True),
)
