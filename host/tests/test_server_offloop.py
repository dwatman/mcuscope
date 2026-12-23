"""Work the daemon keeps off the event loop and off the default executor: match queries,
counts and time-bounded reads (SPEC 3.4)."""

from __future__ import annotations

import asyncio
import signal
import socket
import sqlite3
import threading
import time

import pytest

from mcuscope.store import Store
from tests.support import Stack, mk_app, on_loop, on_subscribe, until
from tests.test_export_lines_can import T0, _add

# -- regex isolation and /ws keepalive -------------------------------------------------


def test_match_executor_is_bounded_and_separate() -> None:
    from mcuscope.store import MATCH_WORKERS, match_executor

    pool = match_executor()
    assert pool is match_executor()          # one process-wide pool, not one per call
    assert pool._max_workers == MATCH_WORKERS
    assert pool._thread_name_prefix == "mcu-match"


async def test_match_queries_run_off_the_default_executor(tmp_path, monkeypatch) -> None:
    # A user regex must not occupy a default-executor worker: that pool is also what
    # run_in_executor(None, ...) uses to join the serial reader thread on detach.
    seen: dict[str, str] = {}
    original = Store._query_lines_threadsafe

    def spy(self, **kwargs):
        seen["thread"] = threading.current_thread().name
        return original(self, **kwargs)

    monkeypatch.setattr(Store, "_query_lines_threadsafe", spy)
    store = Store(str(tmp_path / "cap.db"))
    await store.start()
    try:
        await store.add_line(ts=time.time(), port="p", dir="rx", chan="debug", seq=None, raw="hi")
        rows, _ = await store.query_lines_safe(match="hi")
        assert len(rows) == 1
    finally:
        await store.stop()
    assert seen["thread"].startswith("mcu-match")


async def test_wait_scan_runs_off_the_default_executor(tmp_path, monkeypatch) -> None:
    # Same guarantee for the live path: /wait scans each burst on the match pool.
    from httpx import ASGITransport, AsyncClient

    from mcuscope import server as server_mod

    seen: dict[str, str] = {}
    original = server_mod._search_batch

    def spy(pattern, texts):
        seen["thread"] = threading.current_thread().name
        return original(pattern, texts)

    monkeypatch.setattr(server_mod, "_search_batch", spy)
    app = mk_app(tmp_path)
    transport = ASGITransport(app=app)
    # Loopback base_url: the same-origin guard requires a Host it can legitimately answer
    # to (an IP literal, localhost, or the configured bind name), so a synthetic "test"
    # hostname is refused before it reaches the route.
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        async with app.router.lifespan_context(app):
            store = app.state.store
            # Once the watch has subscribed, not 50 ms in: the handler compiles the pattern
            # off the loop first, and a row committed before the subscribe is never seen.
            fed = on_subscribe(monkeypatch, lambda: store.add_line(
                ts=time.time(), port="", dir="rx", chan="debug", seq=None, raw="marco polo"))
            body = await client.post("/wait", json={"match": "polo", "timeout_ms": 3000})
            # Awaited, not `fed.done()`: the writer wakes the subscriber in the same step that
            # resolves add_line, so the verdict can be answered before `fed` settles.
            fed_row = await asyncio.wait_for(asyncio.wrap_future(fed), 5)
            assert fed_row["raw"] == "marco polo"
    assert body.json()["status"] == "match"
    assert seen["thread"].startswith("mcu-live-match")   # live scans have their own pool


def _count_thread_spy(monkeypatch) -> dict[str, str]:
    # Spies on the read itself rather than on whatever offloads it, so this keeps
    # asserting the property that matters (it did not run on the loop thread) instead of
    # the mechanism that delivers it.
    seen: dict[str, str] = {}
    original = Store.count_lines

    def spy(self, **kwargs):
        seen["thread"] = threading.current_thread().name
        return original(self, **kwargs)

    monkeypatch.setattr(Store, "count_lines", spy)
    return seen


async def test_purge_dry_run_counts_off_the_loop(tmp_path, monkeypatch) -> None:
    # The dry-run count reads the whole selected range (44 ms at 1M rows, 230 ms at 3M):
    # it belongs on the read pool with the other whole-capture reads, not on the loop.
    from httpx import ASGITransport, AsyncClient

    seen = _count_thread_spy(monkeypatch)
    app = mk_app(tmp_path)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        async with app.router.lifespan_context(app):
            store = app.state.store
            for i in range(3):
                await store.add_line(
                    ts=time.time(), port="", dir="rx", chan="debug", seq=None, raw=f"l{i}"
                )
            r = await client.post("/purge", json={"all": True, "dry_run": True})
    assert r.json()["deleted"] >= 3   # plus the daemon's own start/session rows
    assert seen["thread"].startswith("mcu-read")


async def test_assert_checked_lines_counts_off_the_loop(tmp_path, monkeypatch) -> None:
    # `mcu assert --expect X` defaults to --timeout 0, so this is the default invocation:
    # the count sits beside match queries that were deliberately offloaded.
    from httpx import ASGITransport, AsyncClient

    seen = _count_thread_spy(monkeypatch)
    app = mk_app(tmp_path)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        async with app.router.lifespan_context(app):
            store = app.state.store
            await store.add_line(
                ts=time.time(), port="", dir="rx", chan="debug", seq=None, raw="marco"
            )
            r = await client.post("/assert", json={"expect": ["marco"], "timeout_ms": 0})
    body = r.json()
    assert body["status"] == "pass" and body["checked_lines"] >= 1
    assert seen["thread"].startswith("mcu-read")


@pytest.mark.parametrize("bound", [
    {"until_ts": T0 + 1}, {"since_ts": T0 - 1}, {"last_ms": 10**12},
])
def test_lines_with_a_time_bound_runs_off_the_loop(client, monkeypatch, bound) -> None:
    # Rows stamped ahead of a clock that stepped back are rejected one by one.
    _add(client, ts=T0, raw="line0")

    async def ident() -> int:
        return threading.get_ident()

    loop_thread = on_loop(client, ident())
    threads: list[int] = []
    real = Store.query_lines

    def spy(self, **kw):
        threads.append(threading.get_ident())
        return real(self, **kw)

    monkeypatch.setattr(Store, "query_lines", spy)
    r = client.get("/lines", params=bound)
    assert "line0" in [x["raw"] for x in r.json()["lines"]]
    assert threads and loop_thread not in threads, f"the {bound} read ran on the loop"
    threads.clear()
    client.get("/lines")
    assert threads == [loop_thread], "a plain poll stays inline"


# -- a read whose client left, or that a stop finds running ----------------------------

LONG_READS = [
    ("/lines?match=x", "_read_lines"),
    ("/lines?last_ms=1000", "_read_lines"),
    ("/can/frames", "query_can_frames"),
    ("/can/ids", "_can_ids_on"),
    ("/plot/series?name=t", "query_plot_series"),
    ("/sessions", "list_sessions"),
]


def _never_ends(monkeypatch, method: str) -> None:
    """Make Store.`method` a statement that takes about a minute unless it is cut."""
    def read(self, *args, **kwargs):
        conn = next(a for a in (*args, *kwargs.values()) if isinstance(a, sqlite3.Connection))
        conn.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n "
                     "LIMIT 300000000) SELECT COUNT(*) FROM n").fetchone()

    monkeypatch.setattr(Store, method, read)


def _get(stack: Stack, path: str) -> socket.socket:
    host, port = stack.base_url.removeprefix("http://").split(":")
    s = socket.create_connection((host, int(port)), timeout=20)
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    return s


async def _running(store: Store, count: int) -> None:
    await until(lambda: sum(c.busy for c in list(store._read_conns)) == count, 10)


@pytest.mark.parametrize("path, method", LONG_READS)
def test_a_read_stops_when_its_client_leaves(monkeypatch, path, method) -> None:
    stack = Stack()
    try:
        _never_ends(monkeypatch, method)
        with _get(stack, path):
            asyncio.run(_running(stack.app.state.store, 1))
        asyncio.run(_running(stack.app.state.store, 0))
    finally:
        stack.close()


def test_a_read_still_running_at_shutdown_is_a_503(monkeypatch) -> None:
    stack = Stack()
    try:
        _never_ends(monkeypatch, "_read_lines")
        with _get(stack, "/lines?match=x") as s:
            asyncio.run(_running(stack.app.state.store, 1))
            loop = stack.app.state.ports._loop
            loop.call_soon_threadsafe(stack._server.handle_exit, signal.SIGTERM, None)
            answer = b""
            while chunk := s.recv(4096):
                answer += chunk
        head, _, body = answer.partition(b"\r\n\r\n")
        assert b" 503 " in head.splitlines()[0], answer
        assert body == b'{"error":"daemon is shutting down; the read was cut short"}'
    finally:
        stack.close()
