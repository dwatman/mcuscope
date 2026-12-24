"""The forecast of when the capture fills its disk (SPEC 3.2): what it warns about, and what
looks like growth but is not."""

from __future__ import annotations

import pytest

from mcuscope.diskfull import WARN_S, DiskForecast

MB = 1_000_000
DAY = 86400


def _run(per_tick, room, *, ticks=None, cap=0, retention_s=10 * DAY, expiring=False,
         start=0):
    """Feed one sample a minute; the forecasts, one per sample. `per_tick(i)` is the growth
    in minute i."""
    forecast, content, out = DiskForecast(), start, []
    for i in range(ticks + 1):
        if i:
            content += per_tick(i)
            room -= per_tick(i)
        out.append(forecast.update(i * 60.0, content, room, cap=cap, retention_s=retention_s,
                                   expiring=expiring))
    return out


def test_a_steady_stream_is_warned_about_once_watched_long_enough() -> None:
    # 1 MB a minute into 2 days of room: seen for 48 minutes, a 60th of that.
    out = _run(lambda i: MB, 2 * 1440 * MB, ticks=60)
    first = next(i for i, left in enumerate(out) if left is not None)
    assert 45 <= first <= 49
    assert out[60] == pytest.approx((2 * 1440 - 60) * 60)


def test_more_than_three_days_of_room_is_no_warning() -> None:
    assert set(_run(lambda i: MB, 4 * 1440 * MB, ticks=130)) == {None}
    assert _run(lambda i: MB, WARN_S // 60 * MB, ticks=130)[-1] is not None


def test_a_flood_after_a_quiet_spell_shows_within_a_minute() -> None:
    out = _run(lambda i: 50 * MB if i > 100 else 0, 1000 * MB, ticks=101)
    assert out[100] is None
    assert out[101] == pytest.approx(19 * 60)   # the flood's own rate, not the average


def test_a_short_burst_into_plenty_of_room_is_no_warning() -> None:
    # At its own rate the burst would fill the disk in a day; one minute does not say that.
    out = _run(lambda i: 10 * MB if i == 5 else 0, 1440 * 10 * MB, ticks=130)
    assert set(out) == {None}


def test_a_quiet_capture_on_a_full_disk_is_not_growing() -> None:
    assert set(_run(lambda i: 0, 0, ticks=5)) == {None}


def test_no_room_left_is_zero_not_negative() -> None:
    assert _run(lambda i: MB, 0, ticks=1)[-1] == 0


@pytest.mark.parametrize(("cap", "warned"), [(500 * MB, False), (5000 * MB, True)])
def test_a_size_cap_reached_first_is_no_warning(cap, warned) -> None:
    out = _run(lambda i: MB, 1000 * MB, ticks=60, cap=cap)
    assert (out[-1] is not None) is warned


def test_retention_shorter_than_the_time_left_is_no_warning() -> None:
    room = 2 * 1440 * MB
    assert set(_run(lambda i: MB, room, ticks=130, retention_s=DAY)) == {None}
    assert _run(lambda i: MB, room, ticks=130, retention_s=3 * DAY)[-1] is not None


def _sawtooth(expired: int):
    """1 MB a minute, with an hourly age sweep that deletes `expired` MB."""
    return lambda i: MB - (expired * MB if i % 60 == 0 else 0)


def test_a_capture_that_expires_as_much_as_it_takes_in_is_not_growing() -> None:
    # Two hours of room: between sweeps the capture grows as if it would fill that.
    room = 120 * MB
    out = _run(_sawtooth(60), room, ticks=300, expiring=True, start=10_000 * MB)
    assert set(out) == {None}
    # The same samples read without the sweeps in mind do warn: the case is a real one.
    assert set(_run(_sawtooth(60), room, ticks=300, start=10_000 * MB)) != {None}


def test_an_expiring_capture_that_still_grows_is_warned_about() -> None:
    out = _run(_sawtooth(30), 1000 * MB, ticks=300, expiring=True, start=10_000 * MB)
    assert out[-1] is not None


def test_an_expiring_capture_that_fills_the_disk_before_the_next_sweep_is_warned_about() -> None:
    out = _run(lambda i: 50 * MB, 1000 * MB, ticks=2, expiring=True)
    assert out[-1] == pytest.approx(18 * 60)
