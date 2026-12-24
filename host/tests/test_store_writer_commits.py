"""Commit coalescing: at most one commit per interval for rows nobody waits for.

Each commit rewrites the hot tail page of every index, so a commit per small batch wrote
the WAL at about 20x the captured bytes and a commit per line at about 350x (owner ruling:
at most one commit per 100 ms for a board's own lines, at any rate).
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

from mcuscope import store as store_mod
from mcuscope.store import Store, StoreError, _commit_hold


def test_the_hold_policy() -> None:
    interval = store_mod._COMMIT_INTERVAL_S
    assert abs(_commit_hold(0.03, 1) - (interval - 0.03)) < 1e-9
    assert _commit_hold(interval + 0.01, 1) == 0.0, "the first row after a quiet spell"
    assert _commit_hold(0.0, store_mod._MAX_BATCH_ROWS) == 0.0, \
        "a full batch waiting is a backlog, and holding it caps throughput"
    assert _commit_hold(0.0, 1, live=True) == store_mod._LIVE_INTERVAL_S
    assert _commit_hold(0.0, store_mod._MAX_BATCH_ROWS, live=True) == 0.0


async def test_the_first_row_is_not_held_on_a_machine_that_just_booted(
    tmp_path, monkeypatch
) -> None:
    # The monotonic clock starts near 0 at boot, inside any interval counted from 0.
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", time.monotonic() + 3600)
    store = Store(str(tmp_path / "boot.db"))
    await store.start()
    try:
        await asyncio.wait_for(_line(store, "first"), 5)
    finally:
        await store.stop()


async def _counted(store: Store, run) -> tuple[int, float]:
    commits: list[str] = []
    store._conn.set_trace_callback(
        lambda s: commits.append(s) if s.strip().upper() == "COMMIT" else None
    )
    t0 = time.monotonic()
    try:
        await run()
        await store.drain_writes()
    finally:
        store._conn.set_trace_callback(None)
    return len(commits), time.monotonic() - t0


def _line(store: Store, raw: str) -> asyncio.Future:
    return store.submit_line_nowait(ts=time.time(), port="p", dir="rx", chan="debug",
                                    seq=None, raw=raw)


async def _stream(store: Store, bursts: int, lines: int, gap: float) -> None:
    for burst in range(bursts):
        for i in range(lines):
            _line(store, f"{burst}.{i}")
        await asyncio.sleep(gap)


@pytest.mark.parametrize(("bursts", "lines", "gap"), [(30, 20, 0.02), (40, 1, 0.02)],
                         ids=["1000 lines/s", "50 lines/s"])
async def test_a_stream_commits_at_most_once_per_interval(tmp_path, bursts, lines, gap) -> None:
    store = Store(str(tmp_path / "stream.db"))
    await store.start()
    try:
        commits, elapsed = await _counted(store, lambda: _stream(store, bursts, lines, gap))
        assert store.count_lines() == bursts * lines
        # Far from both the limit (one per interval) and the fault (one per burst), so that a
        # loaded machine passes and a hold that does not hold fails.
        assert commits <= elapsed / store_mod._COMMIT_INTERVAL_S * 1.5 + 4, (commits, elapsed)
    finally:
        await store.stop()


@contextlib.asynccontextmanager
async def _holding(tmp_path, monkeypatch):
    """A store whose writer has one row in hand, held for longer than any test waits."""
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    store = Store(str(tmp_path / "held.db"))
    await store.start()
    try:
        await _line(store, "first")          # after a quiet spell: at once
        held = _line(store, "held")
        await asyncio.sleep(0.05)
        assert not held.done() and store._queue.qsize() == 0, "the writer is holding it"
        yield store, held
    finally:
        await store.stop()


async def test_the_first_row_after_a_quiet_spell_is_not_held(tmp_path, monkeypatch) -> None:
    async with _holding(tmp_path, monkeypatch):
        pass    # its first row committed with a 30 s interval in force


async def test_an_awaited_row_ends_a_running_hold(tmp_path, monkeypatch) -> None:
    async with _holding(tmp_path, monkeypatch) as (store, held):
        row = await asyncio.wait_for(
            store.add_line(ts=time.time(), port="", dir="-", chan="marker", seq=None,
                           raw="m"), 5)
        assert held.done() and held.result()["id"] == row["id"] - 1, "one commit took both"
        # And it is not held when the writer finds it first.
        await asyncio.wait_for(
            store.add_line(ts=time.time(), port="p", dir="tx", chan="cmd", seq=1, raw=">1 x"),
            5)


async def test_a_drain_ends_a_running_hold(tmp_path, monkeypatch) -> None:
    async with _holding(tmp_path, monkeypatch) as (store, held):
        await asyncio.wait_for(store.drain_writes(), 5)
        assert held.done()


async def test_a_stop_ends_a_running_hold_and_stores_its_row(tmp_path, monkeypatch) -> None:
    async with _holding(tmp_path, monkeypatch) as (store, held):
        await asyncio.wait_for(store.stop(), 5)
        assert held.result()["raw"] == "held" and store.write_errors == 0


async def test_no_commit_is_held_inside_no_hold(tmp_path, monkeypatch) -> None:
    async with _holding(tmp_path, monkeypatch) as (store, held):
        with store.no_hold():
            await asyncio.wait_for(held, 5)                     # ends the running hold
            await asyncio.wait_for(_line(store, "inside"), 5)   # and starts none
        after = _line(store, "after")
        await asyncio.sleep(0.05)
        assert not after.done(), "holds resume when the last no_hold is left"


async def _held_count(tmp_path, monkeypatch, during_hold) -> tuple[int, float]:
    """Holds started while one caller awaits each of 40 rows in turn."""
    held: list[float] = []
    real = store_mod._commit_hold
    monkeypatch.setattr(store_mod, "_commit_hold",
                        lambda *a: (h := real(*a)) and held.append(h) or h)
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 0.02)
    store = Store(str(tmp_path / "awaiter.db"))
    await store.start()
    try:
        t0 = time.monotonic()
        for i in range(40):
            fut = _line(store, f"row {i}")
            during_hold(store)
            await fut
        return len(held), time.monotonic() - t0
    finally:
        await store.stop()


async def test_a_caller_awaiting_each_row_is_not_held_for_rows_that_never_come(
    tmp_path, monkeypatch
) -> None:
    held, elapsed = await _held_count(tmp_path, monkeypatch, lambda store: None)
    assert held <= 1 + elapsed / store_mod._HOLD_BACKOFF_S, (held, elapsed)


async def test_holds_go_on_while_a_port_receives_lines_behind_its_batch(
    tmp_path, monkeypatch
) -> None:
    # A port hands over one batch and waits for it: what a hold collects is in the port's
    # queue, not the store's. Read as "collected nothing", it switched the holds off.
    def receives(store: Store) -> None:
        asyncio.get_running_loop().call_later(
            0.005, lambda: setattr(store, "rx_waiting", True))

    held, _ = await _held_count(tmp_path, monkeypatch, receives)
    assert held == 39, held


async def test_a_writer_cancelled_during_a_hold_fails_the_row_it_took(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(store_mod, "_commit_hold", lambda *a: 5.0)
    store = Store(str(tmp_path / "held.db"))
    await store.start()
    try:
        fut = store.submit_line_nowait(ts=time.time(), port="p", dir="rx", chan="debug",
                                       seq=None, raw="in hand")
        await asyncio.sleep(0.05)
        assert store._queue.qsize() == 0, "the writer took the row and is holding"
        store._writer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await store._writer_task
        store._fail_queued("store stopped")
        assert fut.done(), "the held row's future was left pending"
        with pytest.raises(StoreError, match="writer exited"):
            fut.result()
        assert store.write_errors == 1
    finally:
        await store.stop()
