"""A daemon stop while another process holds the capture's write lock (REVIEW class 103): it is
bounded, says what it gave up, and the next start tells the truth about it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import server, store
from mcuscope.store import DAEMON_STOP_ROW
from tests.support import mk_app, on_loop


def _sys_rows(client: TestClient) -> list[str]:
    return [r["raw"] for r in client.get("/lines", params={"chan": "sys"}).json()["lines"]]


async def _row_on_its_way(port) -> None:
    port._spawn_sys("a row the lock holds up")
    while port._store.db_locked_since is None:
        await asyncio.sleep(0.01)


def test_a_stop_gives_up_on_a_lock_that_stays_held(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(server, "STOP_FLUSH_S", 0.5)
    waits = []
    real_wait = asyncio.wait

    async def wait(tasks, *, timeout=None, **kw):
        waits.append(timeout)
        return await real_wait(tasks, timeout=timeout, **kw)

    monkeypatch.setattr(asyncio, "wait", wait)
    app = mk_app(tmp_path)
    con = sqlite3.connect(tmp_path / "cap.db", isolation_level=None, check_same_thread=False)
    # A stop that waits for the lock then fails the test instead of hanging the suite.
    release = threading.Timer(30.0, con.close)
    release.daemon = True
    try:
        with caplog.at_level(logging.ERROR, logger="mcuscope.store"):
            with TestClient(app, base_url="http://127.0.0.1") as c:
                for alias in ("a", "b", "c"):
                    on_loop(c, app.state.ports.attach(alias, "sim://none", held=True))
                con.execute("BEGIN IMMEDIATE")
                release.start()
                for alias in ("a", "b", "c"):
                    on_loop(c, _row_on_its_way(app.state.ports.get(alias)))
                waits.clear()
            assert con.in_transaction, "the stop outlasted the lock"
        said = [r.getMessage() for r in caplog.records if "not saved" in r.getMessage()]
        # Ports stop in turn, so each one's full 2 s for its rows would add up.
        assert waits and 2.0 not in waits, waits
        # The writer gets what the session close and the stop row left of the one allowance.
        assert waits[-1] < 0.5, waits
        assert len(said) == 1 and "is still locked by another process; stopping" in said[0], said
    finally:
        release.cancel()
        con.close()
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as c:
        rows = _sys_rows(c)
        assert any("ended without a clean stop" in r for r in rows), rows
        assert DAEMON_STOP_ROW not in rows
        sessions = c.get("/sessions").json()["sessions"]
        assert sum(s["ended_ts"] is None for s in sessions) == 1, sessions


@pytest.mark.parametrize("queue_max, rows", [(10_000, 50), (20, 60)], ids=["room", "full"])
def test_a_stop_counts_every_row_the_lock_cost(
    tmp_path, monkeypatch, caplog, queue_max, rows
) -> None:
    """The batch in the writer's hand, the queue behind it and, with the queue full, the
    callers waiting for room; there the writer is cancelled at once instead of timing out."""
    monkeypatch.setattr(server, "STOP_FLUSH_S", 0.5)
    monkeypatch.setattr(store, "_WRITE_QUEUE_MAX", queue_max)
    app = mk_app(tmp_path)
    con = sqlite3.connect(tmp_path / "cap.db", isolation_level=None, check_same_thread=False)

    async def submit() -> None:
        async def one(i: int) -> None:
            with contextlib.suppress(store.StoreError):
                await st.add_line(ts=time.time(), port="a", dir="rx", chan="data", seq=None,
                                  raw=f"row {i}")

        st = app.state.store
        writes.extend(asyncio.create_task(one(i)) for i in range(rows))
        while st._in_hand + st._queue.qsize() < min(rows, queue_max):
            await asyncio.sleep(0.01)
        while st.db_locked_since is None:
            await asyncio.sleep(0.01)

    writes: list[asyncio.Task] = []
    try:
        with caplog.at_level(logging.ERROR, logger="mcuscope.store"):
            with TestClient(app, base_url="http://127.0.0.1") as c:
                con.execute("BEGIN IMMEDIATE")
                on_loop(c, submit())
        said = [r.getMessage() for r in caplog.records if "not saved" in r.getMessage()]
        assert len(said) == 1 and "is still locked by another process" in said[0], said
        n = int(re.search(r"(\d+) rows? not saved", said[0])[1])
        # The rows and, where the queue had room for it, the stop's own row.
        assert n == rows + (queue_max > rows), said
        assert all(t.done() for t in writes)
    finally:
        con.close()


def test_a_stop_waits_for_a_lock_that_is_let_go(tmp_path) -> None:
    app = mk_app(tmp_path)
    con = sqlite3.connect(tmp_path / "cap.db", isolation_level=None, check_same_thread=False)
    release = threading.Timer(0.5, con.close)
    try:
        with TestClient(app, base_url="http://127.0.0.1"):
            con.execute("BEGIN IMMEDIATE")
            release.start()
    finally:
        release.join()
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as c:
        rows = _sys_rows(c)
        assert DAEMON_STOP_ROW in rows, rows
        assert not any("ended without a clean stop" in r for r in rows), rows
