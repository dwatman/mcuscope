"""The time in front of every printed line (`render.fmt_ts`)."""

from __future__ import annotations

import time

from mcuscope import render


def test_the_milliseconds_are_cut_to_three_digits_of_the_same_second() -> None:
    """Rounded, the last half millisecond of a second prints `.1000`, or moves the line past
    one stamped after it."""
    second = time.strftime("%H:%M:%S", time.localtime(1_700_000_000))
    assert render.fmt_ts(1_700_000_000.9996) == f"{second}.999"
    assert render.fmt_ts(1_700_000_000.0625) == f"{second}.062"
    assert render.fmt_ts(1_700_000_000.0) == f"{second}.000"
