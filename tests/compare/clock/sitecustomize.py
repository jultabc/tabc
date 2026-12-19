"""Loaded by Python at start-up: takes the wall clock from the file named by COMPARE_CLOCK.

The file holds `frozen <epoch>` or `running <epoch> <real epoch at which it started>`.
`time.monotonic` and SQLite's own 'now' are left alone.
"""

import datetime as _datetime
import os as _os
import time as _time

_path = _os.environ.get("COMPARE_CLOCK")
_real_time = _time.time


def _now():
    with open(_path, encoding="ascii") as fh:
        mode, *numbers = fh.read().split()
    if mode == "frozen":
        return float(numbers[0])
    if mode == "running":
        return float(numbers[0]) + _real_time() - float(numbers[1])
    raise ValueError(f"unknown clock mode: {mode}")


class _Datetime(_datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(_now(), tz)


if _path:
    _time.time = _now
    _datetime.datetime = _Datetime
