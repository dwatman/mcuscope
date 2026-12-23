"""The hourly age sweep starts its walk at the previous sweep's cutoff while the session floor
has not risen (REVIEW class 20): with a floor protecting a long expired run, every sweep read
and rejected each protected row, on the event loop."""

from __future__ import annotations

import time

from mcuscope import store as store_mod
from mcuscope.store import Store

DAY = 86400.0


async def _store(tmp_path, name: str) -> Store:
    store = Store(str(tmp_path / name))
    await store.start(retention_days=1, min_sessions=1)
    await store._initial_sweep_task
    return store


async def _old(store: Store, raw: str, days: float) -> dict:
    return await store.add_line(ts=time.time() - days * DAY, port="b", dir="rx", chan="debug",
                                seq=None, raw=raw)


def _raws(store: Store) -> set[str]:
    return {r["raw"] for r in store.query_lines(limit=10_000, order="asc")[0]}


async def _swept_steps(store: Store) -> int:
    count = [0]

    def tick() -> int:
        count[0] += 1
        return 0

    store._conn.set_progress_handler(tick, 1)
    try:
        await store._sweep_retention_async()
    finally:
        store._conn.set_progress_handler(None, 1)
    return count[0]


async def test_a_protected_expired_run_is_walked_once_not_every_sweep(tmp_path) -> None:
    store = await _store(tmp_path, "walk.db")
    try:
        await store.start_session("protected")
        for i in range(2000):
            await _old(store, f"p{i}", days=30)
        await store.stop_session()   # only an ended session is protected
        first = await _swept_steps(store)    # the writer saw old rows: a full walk
        second = await _swept_steps(store)
        kept = store._conn.execute("SELECT COUNT(*) FROM lines WHERE raw GLOB 'p*'").fetchone()
        assert kept[0] == 2000, "the floor held"
        assert first > 2000, first            # positive control: the full walk is visible
        assert second < 200, (first, second)
    finally:
        await store.stop()


async def test_a_risen_floor_walks_everything_again(tmp_path) -> None:
    store = await _store(tmp_path, "rise.db")
    try:
        await store.start_session("old-run")
        await _old(store, "old-run row", days=30)
        await store.stop_session()
        await store._sweep_retention_async()
        assert "old-run row" in _raws(store)
        await store.start_session("new-run")
        await store.stop_session()   # ended, so the floor rises past the old run
        await store._sweep_retention_async()
        assert "old-run row" not in _raws(store)
    finally:
        await store.stop()


async def test_an_old_row_committed_after_a_sweep_is_still_found(tmp_path) -> None:
    store = await _store(tmp_path, "late.db")
    try:
        await store.start_session("run")
        await store._sweep_retention_async()
        assert store._last_age_sweep is not None   # the next sweep would start at its cutoff
        store.set_min_sessions(0)                  # the floor rises: pure age from here
        await store._sweep_retention_async()
        await _old(store, "stamped long ago", days=30)   # a clock stepped back, say
        await store._sweep_retention_async()
        assert "stamped long ago" not in _raws(store)
    finally:
        await store.stop()


async def test_an_old_row_landing_mid_sweep_leaves_no_bound_behind(tmp_path) -> None:
    store = await _store(tmp_path, "mid.db")
    try:
        await store._sweep_retention_async()
        assert store._last_age_sweep is not None
        real = store._delete_expired_chunk

        def chunk(*args):
            store._last_age_sweep = None   # what the writer does for a row below the cutoff
            return real(*args)

        store._delete_expired_chunk = chunk
        await store._sweep_retention_async()
        assert store._last_age_sweep is None
    finally:
        await store.stop()


async def test_a_delete_chunk_is_sized_by_the_time_the_last_one_took(tmp_path, monkeypatch) -> None:
    # A chunk runs on the loop, and a fixed row count took 0.3 s of it at 32 points a line.
    monkeypatch.setattr(store_mod, "_RETENTION_CHUNK", 40)
    monkeypatch.setattr(store_mod, "_RETENTION_CHUNK_MIN", 10)
    store = await _store(tmp_path, "c.db")
    try:
        for i in range(200):
            store.submit_line_nowait(ts=time.time(), port="b", dir="rx", chan="debug", seq=None,
                                     raw=f"l{i}")
        await store.drain_writes()
        limits: list[int] = []
        real = store._delete_range_chunk

        def chunk(id_from: int, id_to: int, limit: int) -> int:
            limits.append(limit)
            return real(id_from, id_to, limit)

        store._delete_range_chunk = chunk
        monkeypatch.setattr(store_mod, "_RETENTION_CHUNK_S", 1e-12)   # every chunk is too slow
        assert await store.delete_range(1, 100) == 100
        assert limits == [40, 10, 10, 10, 10, 10, 10, 10], limits
        limits.clear()
        monkeypatch.setattr(store_mod, "_RETENTION_CHUNK_S", 1e6)     # and now none is
        assert await store.delete_range(101, 200) == 100
        assert limits == [10, 40, 40, 40, 40], limits
    finally:
        await store.stop()
