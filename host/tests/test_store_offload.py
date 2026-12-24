"""Reads run on worker threads (Store._offload): cut at a stop, a capture failure or a
cancelled caller, and never closed under the worker that runs them.

A connection closed while a statement runs on it is a use after free, so a regression in the
closing order is pinned with the worker parked in Python between two statements, where it
shows as a ProgrammingError rather than as a dead test run.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest

from mcuscope import store as store_mod
from mcuscope.store import MATCH_WORKERS, READ_WORKERS, ReadStopped, Store, match_executor
from tests.support import add_row, started_store, until

# One statement, so a cut has to reach inside it, and about a minute long if none does.
_ENDLESS = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n LIMIT 300000000) "
            "SELECT COUNT(*) FROM n")


class Parked:
    """A reader that parks between two statements until released, then runs _ENDLESS."""

    def __init__(self) -> None:
        self.entered, self.release, self.ended = (threading.Event() for _ in range(3))
        self.conn: sqlite3.Connection | None = None
        self.usable: list[int] = []

    def __call__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.entered.set()
        try:
            self.release.wait(20)
            self.usable.append(conn.execute("SELECT 1").fetchone()[0])
            conn.execute(_ENDLESS).fetchone()
        finally:
            self.ended.set()


def endless(conn: sqlite3.Connection) -> None:
    conn.execute(_ENDLESS).fetchone()


def _busy(store: Store) -> int:
    with store._read_conns_lock:
        return sum(conn.busy for conn in store._read_conns)


async def test_a_stop_cuts_a_running_read_and_closes_its_connection(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    read = asyncio.create_task(store._offload(endless))
    await until(lambda: _busy(store))
    conn = next(iter(store._read_conns))
    await store.stop()
    with pytest.raises(ReadStopped, match="^daemon is shutting down"):
        await read
    assert not store._read_conns
    # SQLite removes the -wal with the last connection, so every one is really gone.
    assert not (tmp_path / "c.db-wal").exists()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    with pytest.raises(ReadStopped, match="^daemon is shutting down"):
        await store.count_lines_safe()        # and none reopens the capture afterwards


async def test_a_stop_leaves_a_busy_connection_to_its_worker(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "_READ_STOP_WAIT_S", 0.02)
    store = await started_store(tmp_path / "c.db")
    reader = Parked()
    read = asyncio.create_task(store._offload(reader))
    try:
        await until(reader.entered.is_set)
        await store.stop()                    # returns although the read has not
        assert not reader.ended.is_set()
    finally:
        reader.release.set()
    # The interrupt came between two statements and was lost; the flag ends the next one.
    with pytest.raises(ReadStopped, match="^daemon is shutting down"):
        await read
    assert reader.usable == [1], "the connection was closed under the running read"
    with pytest.raises(sqlite3.ProgrammingError):
        reader.conn.execute("SELECT 1")


async def test_a_failed_capture_cuts_a_running_read_with_its_reason(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    try:
        read = asyncio.create_task(store._offload(endless))
        await until(lambda: _busy(store))
        await store._fail_capture("capture gone")
        with pytest.raises(ReadStopped, match="capture gone"):
            await read
        await until(lambda: not store._read_conns)
    finally:
        await store.stop()


@pytest.mark.parametrize("read", ["a regex scan", "the CAN id count"])
async def test_a_cut_reaches(tmp_path, read) -> None:
    store = await started_store(tmp_path / "c.db")
    conn = store._open_read_conn()
    conn.cut = True                           # the flag alone, as if the interrupt was lost
    try:
        if read == "a regex scan":
            await add_row(store, time.time(), "hello")
            scan, found = (lambda: store._query_lines_on(conn, match="hello")[0]), 1
        else:
            first = store._next_id          # enough frames for the progress handler to run
            store._conn.executemany(
                "INSERT INTO lines(id, ts, port, dir, chan, seq, raw) VALUES(?,?,'b','rx',"
                "'event',NULL,'!can')", [(first + i, time.time()) for i in range(20_000)])
            store._conn.executemany(
                "INSERT INTO can_frames(line_id, tick_ms, bus, can_id, ext, rtr, dlc, data) "
                "VALUES(?,?,1,?,0,0,0,x'')", [(first + i, i, i % 7) for i in range(20_000)])
            store._conn.commit()
            store._next_id += 20_000
            scan, found = (lambda: store.query_can_ids(conn=conn)[0]), 7
        with pytest.raises(sqlite3.OperationalError):
            scan()
        conn.cut = False
        assert len(scan()) == found
    finally:
        conn.close()
        await store.stop()


async def test_a_cancelled_read_frees_its_worker(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    try:
        reads = [asyncio.create_task(store._offload(endless)) for _ in range(READ_WORKERS + 1)]
        await until(lambda: _busy(store) == READ_WORKERS)   # and one queued behind them
        for read in reads:
            read.cancel()
        done = await asyncio.gather(*reads, return_exceptions=True)
        assert all(isinstance(exc, asyncio.CancelledError) for exc in done)
        assert await asyncio.wait_for(store.count_lines_safe(), 10) == 0
        await until(lambda: not _busy(store))
    finally:
        await store.stop()


async def test_a_read_cancelled_before_its_worker_took_a_connection_does_not_run(
    tmp_path
) -> None:
    store = await started_store(tmp_path / "c.db")
    try:
        call = store_mod._ReadCall()
        call.stopped = True
        ran: list[int] = []
        with pytest.raises(ReadStopped):
            store._on_read_conn(lambda conn: ran.append(1), call)
        assert not ran and not _busy(store)
    finally:
        await store.stop()


async def test_a_read_without_a_pattern_does_not_queue_behind_regex_scans(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    release = threading.Event()
    busy = [match_executor().submit(release.wait, 20) for _ in range(MATCH_WORKERS)]
    try:
        await add_row(store, time.time(), "hello")
        assert await asyncio.wait_for(store.count_lines_safe(), 10) == 1
        rows, _ = await asyncio.wait_for(store.query_lines_safe(until_ts=time.time() + 1), 10)
        assert len(rows) == 1
        assert await store._run_tick_checks()   # the size cap's tick waits for these
    finally:
        release.set()
        for f in busy:
            f.result(5)
        await store.stop()


# -- streaming exports ------------------------------------------------------------------------


async def test_a_stop_cuts_a_page_of_an_export_being_read(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    conn = store._open_export_conn()

    def page() -> None:
        with store._export_read(conn):
            endless(conn)

    read = asyncio.create_task(asyncio.to_thread(page))
    await until(lambda: _busy(store))
    store.stop_subscribers()
    with pytest.raises(ReadStopped, match="^daemon is shutting down"):
        await read
    assert not store._read_conns   # its generator closes it, not the store
    conn.close()
    await store.stop()
    assert not (tmp_path / "c.db-wal").exists()


@pytest.mark.parametrize("read", ["iter_lines_export", "iter_can_export", "iter_plot_export"])
async def test_an_export_reads_no_page_after_a_stop(tmp_path, monkeypatch, read) -> None:
    monkeypatch.setattr(store_mod, "_EXPORT_PAGE", 2)
    monkeypatch.setattr(store_mod, "_EXPORT_CHUNK", 2)
    store = await started_store(tmp_path / "c.db")
    for i in range(6):
        await store.add_line(
            ts=1000.0 + i, port="p", dir="rx", chan="event", seq=None, raw=f"x{i}",
            can={"tick_ms": i, "bus": 1, "can_id": 1, "ext": False, "rtr": False, "dlc": 0,
                 "data": b""},
            plot=[(i, None, "v", 1.0)])
    kwargs = {"names": None} if read == "iter_plot_export" else {}
    assert len(list(getattr(store, read)(**kwargs))) >= 6   # positive control
    rows, late = getattr(store, read)(**kwargs), getattr(store, read)(**kwargs)
    next(rows)
    store.stop_subscribers()
    with pytest.raises(ReadStopped, match="^daemon is shutting down"):
        list(rows)
    with pytest.raises(ReadStopped, match="^daemon is shutting down"):
        next(late)   # one not started opens no connection
    await store.stop()
    assert not (tmp_path / "c.db-wal").exists()
