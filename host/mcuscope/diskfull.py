"""When the disk holding the capture will be full, from how fast the capture grows (SPEC 3.2).

I/O-free: the store samples the sizes once per maintenance tick and keeps the answer.
"""

from __future__ import annotations

import collections

WARN_S = 3 * 86400        # a disk full later than this is no news; three days covers a weekend
_REACH = 60               # a rate is projected at most this many times the span it was seen over
_SWEEP_TICKS = 60         # ticks between age sweeps (store._RETENTION_TICKS)
_SWEEP_S = 3600.0
_WINDOW_TICKS = 2 * _SWEEP_TICKS


class DiskForecast:
    """Seconds until the disk is full, None while that is further off than is worth saying.

    Every stretch from an earlier sample to now is tried and the soonest answer taken: a
    flood shows within a minute, and a slow stream once it has been watched long enough.
    """

    def __init__(self) -> None:
        # (monotonic time, content bytes) per tick, oldest first
        self._samples: collections.deque[tuple[float, int]] = collections.deque(
            maxlen=_WINDOW_TICKS + 1)

    def update(self, now: float, content: int, room: int, *, cap: int, retention_s: float,
               expiring: bool) -> float | None:
        """Take one sample. `room` is what the capture can still grow by, `cap` its size cap
        (0 = none), `expiring` whether age retention has been deleting lines."""
        self._samples.append((now, content))
        if cap and cap - content <= room:
            return None   # the size cap stops it first
        # Lines saved now expire within `retention_s`, at an hourly sweep: past that the
        # capture grows no more.
        horizon = min(WARN_S, max(retention_s, _SWEEP_S))
        soonest = None
        last = len(self._samples) - 1
        for i in range(last):
            then, before = self._samples[i]
            span, growth = now - then, content - before
            if growth <= 0 or span <= 0:
                continue
            left = max(0, room) * span / growth
            limit = min(horizon, _REACH * span)
            # Between two sweeps an expiring capture always grows, though it may not on the
            # whole: only a stretch of whole sweep periods can tell, or a disk that fills
            # before the next sweep.
            if expiring and (last - i) % _SWEEP_TICKS:
                limit = min(limit, _SWEEP_S)
            if left <= limit and (soonest is None or left < soonest):
                soonest = left
        return soonest
