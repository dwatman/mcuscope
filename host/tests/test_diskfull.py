"""The forecast of when the capture fills its disk (SPEC 3.2): what it warns about, and what
looks like growth but is not."""

from __future__ import annotations

import pytest

from mcuscope.diskfull import SWEEPS, WARN_S, DiskForecast

MB = 1_000_000
DAY = 86400


def _run(per_tick, room, *, ticks, cap=0, freed=(), retention_s=10 * DAY):
    """Feed one sample a minute; the forecasts, one per sample. `per_tick(i)` is the growth in
    minute i. No lines are deleted while it runs; `freed` is what the sweeps ahead will."""
    forecast, content, out = DiskForecast(), 0, []
    for i in range(ticks + 1):
        if i:
            content += per_tick(i)
            room -= per_tick(i)
        forecast.sample(i * 60.0, content, deleted=False)
        out.append(forecast.full_in(room, cap=cap, next_sweep_s=3600, freed=freed,
                                    retention_s=retention_s))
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


def _capture(room, *, intake=lambda i: MB, history=lambda age_min: MB, retention_min=2880,
             age_min=2880, minutes=400, late=0):
    """A capture whose stored lines came in at `history(age)` bytes a minute over the last
    `age_min` minutes, with the hourly sweep `late` minutes late the third time. The forecasts,
    one a minute, and the minute the disk filled (None if it did not)."""
    lines = [(-a, history(a)) for a in range(age_min, 0, -1)]   # (minute, bytes)
    forecast, out, full = DiskForecast(), [], None
    content, limit = sum(n for _, n in lines), sum(n for _, n in lines) + room
    sweeps = [60 * n + (late if n == 3 else 0) for n in range(1, minutes // 60 + 3)]
    for i in range(minutes + 1):
        if i:
            lines.append((i, intake(i)))
            content += intake(i)
        if full is None and content > limit:
            full = i
        gone = 0
        if i in sweeps:
            kept = [ln for ln in lines if ln[0] >= i - retention_min]
            gone, lines = content - sum(n for _, n in kept), kept
            content -= gone
        ahead = next(t for t in sweeps if t > i)
        freed, at, total = [], 0, 0
        for k in range(SWEEPS):
            while at < len(lines) and lines[at][0] < ahead + 60 * k - retention_min:
                total += lines[at][1]
                at += 1
            freed.append(total)
            if at == len(lines):
                break
        forecast.sample(i * 60.0, content, deleted=gone > 0)
        out.append(forecast.full_in(limit - content, cap=0, next_sweep_s=(ahead - i) * 60,
                                    freed=freed, retention_s=retention_min * 60))
    return out, full


@pytest.mark.parametrize("late", [0, 15, 30])
@pytest.mark.parametrize("hours", [1.75, 2, 10, 40])
@pytest.mark.parametrize("age_min", [2880, 2710, 1500])   # expiring now, in 3 hours, in a day
def test_a_capture_that_levels_off_before_the_disk_is_full_is_no_warning(
        age_min, hours, late) -> None:
    room = int(hours * 60) + 2880 - age_min   # to spare over the level it reaches
    out, full = _capture(room * MB, age_min=age_min, late=late)
    assert full is None and set(out) == {None}


def test_a_flood_into_an_expiring_capture_is_warned_about_at_once() -> None:
    # The old lines expire as before, but at a 100th of what now comes in.
    out, full = _capture(90 * 100 * MB, intake=lambda i: 100 * MB if i > 70 else MB, minutes=200)
    first = next(i for i, left in enumerate(out) if left is not None)
    assert first <= 73
    assert None not in out[first:full]
    assert out[first] == pytest.approx((full - first) * 60, abs=180)


def test_a_few_old_lines_do_not_hide_a_disk_that_fills() -> None:
    out, _ = _capture(30 * 60 * MB, age_min=2880, minutes=130,
                      history=lambda age: 1000 if age > 100 else 0)
    assert out[-1] == pytest.approx((30 * 60 - 130) * 60, rel=0.05)


def test_an_expiring_capture_that_still_grows_is_forecast_from_both_rates() -> None:
    # Half of what comes in expires: 600 MB last about 1200 minutes, not 600.
    out, _ = _capture(600 * MB, history=lambda age: MB // 2, minutes=130)
    assert out[-1] == pytest.approx((1200 - 130) * 60, rel=0.1)


def test_lines_still_to_come_expire_too() -> None:
    # A new capture kept for a day levels off at a day's worth.
    room = 2 * 1440 * MB
    assert set(_run(lambda i: MB, room, ticks=130, retention_s=DAY)) == {None}
    assert _run(lambda i: MB, room, ticks=130, retention_s=3 * DAY)[-1] is not None


def test_room_made_or_a_purge_ends_the_warning_at_once() -> None:
    forecast = DiskForecast()

    def minute(i: int, content: int, room: int) -> float | None:
        forecast.sample(i * 60.0, content, deleted=False)
        return forecast.full_in(room, cap=0, next_sweep_s=3600, retention_s=10 * DAY)

    assert minute(0, 0, 1000 * MB) is None
    assert minute(1, 50 * MB, 950 * MB) is not None
    assert minute(2, 60 * MB, 10**12) is None
    assert minute(3, 70 * MB, 950 * MB) is not None
    # 65 MB purged: the intake is still what it was, not negative, and not forgotten.
    assert minute(4, 5 * MB, 1015 * MB) == pytest.approx(1015 * 60 / (70 / 3), rel=0.01)
