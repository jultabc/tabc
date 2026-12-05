"""tabc status --lean: one JSON line from a signed /status?lean=1 query, with the marker path the daemon writes for that node.

Cases: ok with a lean field, ok without one, a malformed lean field, refused, failed. The query is replaced in this process; no daemon runs.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = tempfile.mkdtemp(prefix="status_lean_")
HOME = os.path.join(WORK, "home")
os.environ["TABC_HOME"] = HOME
os.environ["TABC_DB"] = os.path.join(WORK, "unused.db")
os.environ["TABC_BUS_URL"] = "http://127.0.0.1:8765"
sys.path.insert(0, ROOT)
from tabus import cli, paths, wake_marker  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


def run(result):
    """Takes the (kind, answer, unopened) the query returns; returns (exit code, parsed JSON line, the lean flags the query saw)."""
    seen = []

    def fake(node, lean=False):
        seen.append((node, lean))
        return result

    cli._status_query = fake
    out = io.StringIO()
    code = None
    with contextlib.redirect_stdout(out):
        try:
            cli.fn_status(SimpleNamespace(node="nina", lean=True))
        except SystemExit as e:
            code = e.code
    lines = out.getvalue().splitlines()
    return code, (json.loads(lines[0]) if len(lines) == 1 else lines), seen


try:
    full = {"by_state": {"ACCEPTED": 2, "CLAIMED": 0, "INJECTED": 0}, "lean": {"boot": "b9", "seq": 41, "unread": 2}}
    code, body, seen = run(("ok", full, 2))
    expected_marker = wake_marker.marker_path(paths.home(), 8765, "nina")
    check("ok: exit 0 and one JSON line with marker, boot, seq, unread", code == 0 and body == {"status": "ok", "marker": expected_marker, "boot": "b9", "seq": 41, "unread": 2}, body)
    check("ok: the query asked for the lean field for the acting node", seen == [("nina", True)], seen)

    code, body, _ = run(("ok", {"by_state": {"ACCEPTED": 0, "CLAIMED": 0, "INJECTED": 0}}, 0))
    check("no lean field (an older daemon): exit 2, status refused", code == 2 and body == {"status": "refused", "reason": "no lean field"}, body)

    code, body, _ = run(("ok", {"lean": {"boot": "", "seq": 1, "unread": 0}}, 0))
    check("a malformed lean field is the same as none", code == 2 and body.get("reason") == "no lean field", body)

    code, body, _ = run(("refused", "HTTP 401", None))
    check("refused: exit 2 and the reason", code == 2 and body == {"status": "refused", "reason": "HTTP 401"}, body)

    code, body, _ = run(("failed", "no answer (URLError)", None))
    check("failed: exit 1 and the reason, never an unread count", code == 1 and body == {"status": "failed", "reason": "no answer (URLError)"} and "unread" not in body, body)

    check("no marker file or folder is made by the command itself", not os.path.exists(os.path.join(HOME, "wake")))
finally:
    shutil.rmtree(WORK, True)

print(f"\n{'FAIL' if FAILS else 'PASS'}: {len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
