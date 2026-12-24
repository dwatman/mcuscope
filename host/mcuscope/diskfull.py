"""When the disk holding the capture will be full, from how fast lines come in (SPEC 3.2).

I/O-free: the store samples the sizes once per maintenance tick and keeps the answer.
"""

from __future__ import annotations

import collections
from collections.abc import Sequence

WARN_S = 3 * 86400        # a disk full later than this is no news; three days covers a weekend
SWEEP_S = 3600            # between age sweeps
SWEEPS = WARN_S // SWEEP_S
_REACH = 60               # a rate is projected at most this many times the span it was seen over
_WINDOW_TICKS = 120


class DiskForecast:
    """Seconds until the disk is full, None while that is further off than is worth saying.

    The intake rate is taken over every stretch from an earlier sample to now and the soonest
    answer counts: a flood shows within a minute, and a slow stream once it has been watched
    long enough. What age retention will delete on the way is set against it.
    """

    def __init__(self) -> None:
        # (seconds watched, bytes taken in meanwhile), one per tick
        self._samples: collections.deque[tuple[float, int]] = collections.deque(
            maxlen=_WINDOW_TICKS + 1)
        self._last: tuple[float, int] | None = None   # (monotonic time, content bytes)

    def sample(self, now: float, content: int, *, deleted: bool) -> None:
        """Take one sample; `deleted` is whether lines were deleted since the last."""
        if self._last is None:
            self._samples.append((0.0, 0))
        else:
            span, growth = now - self._last[0], content - self._last[1]
            # Across a delete the growth says nothing about the intake: that tick is left out.
            if span > 0 and growth >= 0 and not deleted:
                watched, taken = self._samples[-1]
                self._samples.append((watched + span, taken + growth))
        self._last = (now, content)

    def full_in(self, room: int, *, cap: int, next_sweep_s: float, retention_s: float,
                freed: Sequence[float] = ()) -> float | None:
        """The forecast. `room` is what the capture can still grow by and `cap` its size cap
        (0 = none). `freed[k]` is how many bytes of today's content the first k+1 age sweeps
        from now delete, the first of them `next_sweep_s` away; it may stop short, the last
        entry then standing. Without it the answer is the soonest it could be."""
        if self._last is None:
            return None
        content = self._last[1]
        if cap and cap - content <= room:
            return None   # the size cap stops it first
        watched, taken = self._samples[-1]
        soonest = None
        for then, before in list(self._samples)[:-1]:
            if taken <= before:
                continue
            span = watched - then
            rate = (taken - before) / span
            limit = min(WARN_S, _REACH * span) if soonest is None else min(soonest, _REACH * span)
            left = _fills_in(rate, max(0, room), limit, next_sweep_s, freed, retention_s)
            if left is not None:
                soonest = left
        return soonest


def _fills_in(rate: float, room: float, limit: float, next_sweep_s: float,
              freed: Sequence[float], retention_s: float) -> float | None:
    """Seconds until `rate` has used up `room` and what the sweeps free, None past `limit`."""
    if room > rate * limit:
        return None
    gone, sweep_at = 0.0, next_sweep_s
    for k in range(SWEEPS + 2):
        left = (room + gone) / rate
        if left > limit:
            return None
        if left <= sweep_at:
            return left
        if freed:
            gone = freed[min(k, len(freed) - 1)]
        gone += rate * max(0.0, sweep_at - retention_s)   # lines still to come expire too
        sweep_at += SWEEP_S
    return None
