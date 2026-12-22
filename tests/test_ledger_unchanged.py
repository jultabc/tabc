#!/usr/bin/env python3
"""ledger_compare.unchanged: which (ledger, -wal) sha256 pairs before and after a reading count as no change."""
import os
import sys
import unittest

COMPARE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "compare")
sys.path.insert(0, COMPARE)

from ledger_compare import EMPTY, unchanged  # noqa: E402

LEDGER, OTHER_LEDGER, ROWS, OTHER_ROWS = "ledger", "other ledger", "rows", "other rows"


class Unchanged(unittest.TestCase):
    def test_cases(self):
        for name, before, after, expected in (
            ("same bytes", (LEDGER, ROWS), (LEDGER, ROWS), True),
            ("no -wal before or after", (LEDGER, None), (LEDGER, None), True),
            ("an empty -wal appears", (LEDGER, None), (LEDGER, EMPTY), True),
            ("a -wal with rows appears", (LEDGER, None), (LEDGER, ROWS), False),
            ("an empty -wal gets rows", (LEDGER, EMPTY), (LEDGER, ROWS), False),
            ("the -wal changes", (LEDGER, ROWS), (LEDGER, OTHER_ROWS), False),
            ("the -wal is emptied", (LEDGER, ROWS), (LEDGER, EMPTY), False),
            ("the -wal goes away", (LEDGER, ROWS), (LEDGER, None), False),
            ("the ledger changes, the -wal appears empty", (LEDGER, None), (OTHER_LEDGER, EMPTY), False),
            ("the ledger changes", (LEDGER, ROWS), (OTHER_LEDGER, ROWS), False),
        ):
            with self.subTest(name):
                self.assertIs(unchanged(before, after), expected)


if __name__ == "__main__":
    unittest.main()
