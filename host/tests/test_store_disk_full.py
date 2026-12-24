"""The store's side of the disk forecast (SPEC 3.2): `disk_full_in_s`, and its sys row."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from mcuscope import store as store_mod
from mcuscope.diskfull import SWEEPS
from mcuscope.store import Store

MB = 1 << 20


@pytest.fixture
async def filling(tmp_path, monkeypatch):
    """A store on a disk with 5 MB free, and `minute(n)`, a maintenance tick a minute after the
    last with `n` more lines of about 1 kB stored."""
    clock = [1000.0]
    disk = SimpleNamespace(free=5 * MB)
    monkeypatch.setattr(store_mod.shutil, "disk_usage", lambda path: disk)
    store = Store(str(tmp_path / "cap.db"))
    await store.start()
    await store._initial_sweep_task
    # Only the forecast's own clock moves: patching time.monotonic would move the loop's too.
    sample = store._disk_forecast.sample
    monkeypatch.setattr(store._disk_forecast, "sample",
                        lambda now, *a, **k: sample(clock[0], *a, **k))

    async def minute(lines: int) -> float | None:
        clock[0] += 60
        for i in range(lines):
            await store.submit_line(ts=time.time(), port="b", dir="rx", chan="debug", seq=None,
                                    raw=f"{i} " + "x" * 1000)
        await store.drain_writes()
        await store.sweep_tick(1)
        return store.disk_full_in_s

    try:
        yield SimpleNamespace(store=store, minute=minute, disk=disk)
    finally:
        await store.stop()


def _rows(store: Store) -> list[str]:
    return [r["raw"] for r in store.query_lines(chans=["sys"], limit=50)[0]
            if "disk" in r["raw"]]


async def test_a_filling_disk_is_forecast_and_recorded_once(filling) -> None:
    assert await filling.minute(0) is None
    left = await filling.minute(500)   # about 0.5 MB in a minute, 5 MB free
    assert left is not None and 200 < left < 1200
    assert await filling.minute(500) is not None
    rows = _rows(filling.store)
    assert len(rows) == 1, rows
    assert rows[0].startswith("storage: the disk holding the capture will be full in about ")
    assert rows[0].endswith("at the rate the capture is growing (5 MB free)")
    filling.store._disk_row_at -= store_mod._DISK_ROW_S   # a day later, still filling
    await filling.minute(500)
    assert len(_rows(filling.store)) == 2


async def test_room_made_ends_the_warning(filling) -> None:
    await filling.minute(0)
    assert await filling.minute(500) is not None
    filling.disk.free = 500_000 * MB
    assert await filling.minute(500) is None


async def test_pages_freed_in_the_file_count_as_room(filling, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "_reclaim_pages", lambda conn: None)   # they stay in the file
    store, rooms = filling.store, []
    full_in = store._disk_forecast.full_in
    monkeypatch.setattr(store._disk_forecast, "full_in",
                        lambda room, **k: (rooms.append(room), full_in(room, **k))[1])
    await filling.minute(2000)
    await store.delete_range(1, 1500)
    freed = store._conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert freed > 0
    await store._check_disk(3600)
    assert rooms[-1] == 5 * MB + freed * store._conn.execute("PRAGMA page_size").fetchone()[0]


async def test_a_disk_that_cannot_be_read_is_no_forecast(filling, monkeypatch) -> None:
    await filling.minute(0)
    assert await filling.minute(500) is not None

    def gone(path):
        raise OSError("no such device")

    monkeypatch.setattr(store_mod.shutil, "disk_usage", gone)
    assert await filling.minute(500) is None
    assert filling.store.disk_free_bytes() is None


async def test_a_stopped_capture_forecasts_nothing(filling) -> None:
    await filling.minute(0)
    assert await filling.minute(500) is not None

    def replaced():
        raise RuntimeError("the capture file was replaced")

    filling.store.add_tick_check(replaced)
    await filling.store.sweep_tick(1)
    assert filling.store.capture_error is not None
    assert filling.store.disk_full_in_s is None


async def test_what_the_sweeps_ahead_delete_is_counted_in_rows(filling) -> None:
    store, now = filling.store, time.time()

    async def ahead(protected=(0, -1), days=10) -> list[float]:
        return await store._offload(store._expiry_ahead, cutoff=now + 1800 - days * 86400,
                                    protected=protected, content=5000)

    await store.delete_range(1, 10**9)
    assert await ahead() == [0.0] * SWEEPS
    ids = []
    for left in (0.2, 2.2, 2.3, 50, 200):   # hours until the line is 10 days old
        for spare in range(1 if left == 0.2 else 40):   # ids with a gap after the first line
            row = await store.add_line(ts=now - 10 * 86400 + left * 3600, port="b", dir="rx",
                                       chan="debug", seq=None, raw="x")
            if spare:
                await store.delete_range(row["id"], row["id"])
            else:
                ids.append(row["id"])
    # Sweeps at 0.5 h, 1.5 h, ...: one line of five gone at the first, three from the third.
    freed = await ahead()
    assert len(freed) == SWEEPS
    assert freed[:3] == [1000, 1000, 3000]
    assert (freed[49], freed[50], freed[-1]) == (3000, 4000, 4000)
    assert (await ahead(protected=(ids[1], ids[2])))[:3] == [1000, 1000, 1000]
    assert (await ahead(days=1))[0] == 5000   # all of it overdue


async def test_lines_that_expire_first_put_the_time_off(filling) -> None:
    store = filling.store
    await filling.minute(0)
    await filling.minute(500)
    store._conn.execute("UPDATE lines SET ts = ts - 11 * 86400")   # overdue: the next sweep's
    store._conn.commit()
    await store._check_disk(3600)   # full before that sweep
    late = store.disk_full_in_s
    await store._check_disk(60)
    assert store.disk_full_in_s > late * 1.05   # about 0.5 MB more, on 5 MB


async def test_a_tick_whose_sweep_fails_still_takes_its_sample(filling, monkeypatch) -> None:
    async def refused():
        raise RuntimeError("no")

    await filling.minute(0)
    monkeypatch.setattr(filling.store, "_sweep_size_reported", refused)
    assert await filling.minute(500) is not None


async def test_a_row_that_could_not_be_stored_is_tried_again(filling, monkeypatch) -> None:
    async def failing(**kw):
        raise store_mod.StoreError("disk full")

    await filling.minute(0)
    with monkeypatch.context() as m:
        m.setattr(filling.store, "add_line", failing)
        assert await filling.minute(500) is not None
    await filling.minute(500)
    assert len(_rows(filling.store)) == 1


async def test_the_disk_asked_about_is_the_one_a_link_points_to(tmp_path, monkeypatch) -> None:
    (tmp_path / "big").mkdir()
    link = tmp_path / "cap.db"
    try:
        link.symlink_to(tmp_path / "big" / "cap.db")
    except OSError:
        pytest.skip("no right to make symlinks here")
    asked = []
    monkeypatch.setattr(store_mod.shutil, "disk_usage",
                        lambda path: asked.append(str(path)) or SimpleNamespace(free=7))
    assert Store(str(link)).disk_free_bytes() == 7
    assert asked == [str((tmp_path / "big").resolve())]
