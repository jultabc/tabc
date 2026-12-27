"""Modules of Python's tabus for the comparisons. Importing tabus makes its state directory and
sets its mode, so it is imported only here, with a new temporary directory as TABC_HOME."""

import os
import sys
import tempfile

from rust_probe import ROOT

STATE = tempfile.TemporaryDirectory(prefix="tabc-compare-state-")
HOME = STATE.name
os.environ["TABC_HOME"] = HOME
sys.path.insert(0, ROOT)
from tabus import bus, codex_queue, nodekey, paths, process_argv, route_capture, tac_identity, terminal_frontend  # noqa: E402, F401
