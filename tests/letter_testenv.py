"""State folder and database settings for the letter tests.

`use(tmp)` points TABC_HOME, TABC_DB and the database path of an already imported
`tabus` at folders inside `tmp` and returns what it replaced; `restore` puts it back.
Test modules call them from setUpModule and tearDownModule so that several of them can
run in one process.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

NAMES = ("TABC_HOME", "TABC_DB", "TABC_NODE", "TABC_BUS_URL")


def use(home, db):
    """Sets the environment and `tabus` database path; returns the previous values."""
    import tabus
    from tabus import bus

    saved = {
        "env": {name: os.environ.get(name) for name in NAMES},
        "db": (bus.DB_PATH, getattr(tabus, "DB_PATH", None)),
    }
    os.environ["TABC_HOME"] = home
    os.environ["TABC_DB"] = db
    os.environ.pop("TABC_NODE", None)
    os.environ.pop("TABC_BUS_URL", None)
    bus.DB_PATH = db
    tabus.DB_PATH = db
    return saved


def restore(saved):
    """Puts back what `use` replaced."""
    import tabus
    from tabus import bus

    for name, value in saved["env"].items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    bus.DB_PATH, tabus.DB_PATH = saved["db"]
