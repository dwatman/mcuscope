"""The store's side of the disk forecast (SPEC 3.2): `disk_full_in_s`, and its sys row."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from mcuscope import store as store_mod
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
    update = store._disk_forecast.update
    monkeypatch.setattr(store._disk_forecast, "update",
                        lambda now, *a, **k: update(clock[0], *a, **k))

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
    store = filling.store
    seen = []
    update = store._disk_forecast.update
    store._disk_forecast.update = lambda now, content, room, **k: (
        seen.append(room), update(now, content, room, **k))[1]
    await filling.minute(2000)
    await store.delete_range(1, 1500)
    freed = store._conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert freed > 0
    await store._check_disk()
    assert seen[-1] == 5 * MB + freed * store._conn.execute("PRAGMA page_size").fetchone()[0]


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
