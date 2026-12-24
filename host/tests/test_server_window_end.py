"""The end of a live /wait or /assert window (SPEC 3.4): what the ports had received by then is
judged, stored or not, and nothing received later. The store is held back by another
connection's write lock, which is where a line waits longest."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import serial_link
from mcuscope import server as server_mod
from mcuscope import store as store_mod
from mcuscope.serial_link import RX_SAFETY_CAP
from mcuscope.store import StoreError
from tests.support import attach_quiet, mk_app, on_loop, on_subscribe


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        attach_quiet(client, "b", "other")
        yield client


@pytest.fixture
def lock(c, tmp_path, monkeypatch):
    """Another program's write lock on the capture, taken by `lock.execute("BEGIN IMMEDIATE")`."""
    # The writer pauses up to 0.5 s between its tries, as long as the product waits for a line.
    monkeypatch.setattr(server_mod, "WINDOW_SETTLE_S", 5.0)
    conn = sqlite3.connect(tmp_path / "cap.db", timeout=5, isolation_level=None,
                           check_same_thread=False)
    yield conn
    if conn.in_transaction:
        conn.rollback()
    conn.close()


def _feed(c: TestClient, data: bytes, alias: str = "b") -> None:
    c.app.state.ports.get(alias)._on_bytes(time.time(), data)


def _at_the_end(monkeypatch, fn) -> list:
    """Run `fn` as the window ends, once what was received by then is marked."""
    real, ended = server_mod.CaptureWatch._fix_end, []

    def fix_end(self) -> None:
        real(self)
        ended.append(self.end)
        fn()

    monkeypatch.setattr(server_mod.CaptureWatch, "_fix_end", fix_end)
    return ended


def _held_back(c, monkeypatch, lock, data: bytes):
    """`data` arrives in the window, behind another program's write lock."""
    def arrive() -> None:
        lock.execute("BEGIN IMMEDIATE")
        _feed(c, data)
    return on_subscribe(monkeypatch, arrive)


def _post(c: TestClient, path: str, **body) -> dict:
    r = c.post(path, json={"port": "b", "timeout_ms": 150, **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_line_received_in_the_window_and_stored_after_it_is_judged(c, monkeypatch, lock) -> None:
    fed = _held_back(c, monkeypatch, lock, b"fine\nPANIC\n")
    ended = _at_the_end(monkeypatch, lock.rollback)
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert ended[0].marks["b"].behind == 2, "precondition: neither was stored at the end"
    assert (out["status"], out["checked_lines"], out["gaps"]) == ("fail", 2, []), out


def test_a_wait_matches_a_line_stored_after_its_timeout(c, monkeypatch, lock) -> None:
    fed = _held_back(c, monkeypatch, lock, b"fine\nready\n")
    _at_the_end(monkeypatch, lock.rollback)
    out = _post(c, "/wait", match="ready")
    fed.result(5)
    assert (out["status"], out["dropped"]) == ("match", 0), out


def test_the_end_of_a_minimum_window_is_judged_like_a_timeout(c, monkeypatch, lock) -> None:
    async def arrive() -> None:
        await c.app.state.store.add_line(
            ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="ready")
        lock.execute("BEGIN IMMEDIATE")
        _feed(c, b"PANIC\n")

    fed = on_subscribe(monkeypatch, arrive)
    _at_the_end(monkeypatch, lock.rollback)
    out = _post(c, "/assert", expect=["ready"], forbid=["PANIC"], min_window_ms=150,
                timeout_ms=30_000)
    fed.result(5)
    assert (out["status"], out["checked_lines"]) == ("fail", 2), out
    assert out["elapsed_ms"] < 30_000


@pytest.mark.parametrize("late", [b"PANIC\n", b"x" * (RX_SAFETY_CAP + 1) + b"\n"],
                         ids=["a line", "a lost line"])
def test_nothing_received_after_the_window_changes_its_verdict(
    c, monkeypatch, lock, late
) -> None:
    fed = _held_back(c, monkeypatch, lock, b"fine\n")

    def end() -> None:
        _feed(c, late)
        lock.rollback()

    _at_the_end(monkeypatch, end)
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert (out["status"], out["checked_lines"], out["gaps"]) == ("pass", 1, []), out


def test_a_late_line_does_not_match_a_wait(c, monkeypatch, lock) -> None:
    fed = _held_back(c, monkeypatch, lock, b"fine\n")

    def end() -> None:
        _feed(c, b"ready\n")
        lock.rollback()

    _at_the_end(monkeypatch, end)
    out = _post(c, "/wait", match="ready")
    fed.result(5)
    assert (out["status"], out["dropped"]) == ("timeout", 0), out


def test_lines_not_stored_in_time_make_the_window_incomplete(c, monkeypatch, lock) -> None:
    monkeypatch.setattr(server_mod, "WINDOW_SETTLE_S", 0.05)
    fed = _held_back(c, monkeypatch, lock, b"one\ntwo\n")
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert out["status"] == "incomplete", out
    assert out["gaps"] == ["port b: 2 lines received in the window not stored in time to be "
                           "judged (another process holds the capture's write lock)"]
    assert out["reason"] == out["gaps"][0]
    out = _post(c, "/wait", match="ready")
    assert (out["status"], out["dropped"]) == ("timeout", 2), out
    # Another board's lines are no part of the window.
    assert _post(c, "/assert", port="other", forbid=["PANIC"], allow_empty=True)["status"] \
        == "pass"


def test_a_line_received_in_the_window_and_then_refused_is_a_gap(c, monkeypatch) -> None:
    store = c.app.state.store
    real = store.submit_line_nowait

    def refuse(**kw):
        if kw["dir"] == "rx":
            raise StoreError("disk I/O error")
        return real(**kw)

    def end() -> None:
        monkeypatch.setattr(store, "submit_line_nowait", refuse)

    def arrive() -> None:       # on the tick the window ends, ahead of its consumer
        real_end = server_mod.CaptureWatch._fix_end

        def fix_end(self) -> None:
            _feed(c, b"PANIC\n")
            real_end(self)
            end()
        monkeypatch.setattr(server_mod.CaptureWatch, "_fix_end", fix_end)

    arrive()
    out = _post(c, "/assert", forbid=["PANIC"], allow_empty=True)
    assert out["status"] == "incomplete", out
    assert out["gaps"] == ["port b lost 1 received line in the window "
                           "(mcu lines --chan sys says why)"]


def test_a_host_channel_is_judged_to_the_end_too(c, monkeypatch, lock) -> None:
    def arrive() -> None:
        lock.execute("BEGIN IMMEDIATE")
        c.app.state.store.submit_line_nowait(
            ts=time.time(), port="b", dir="tx", chan="cmd", seq=1, raw=">1 erase")

    fed = on_subscribe(monkeypatch, arrive)
    _at_the_end(monkeypatch, lock.rollback)
    assert _post(c, "/assert", chan="cmd", forbid=["erase"])["status"] == "fail"
    fed.result(5)


def test_a_host_row_is_judged_whatever_id_the_lock_notice_takes(c, monkeypatch, lock) -> None:
    """The row is queued behind a batch the writer holds through the lock. The notice that
    closes the lock episode goes into that batch, so the row's id is one past any count of
    what was queued when the window ended."""
    import asyncio

    store = c.app.state.store

    async def arrive() -> None:
        lock.execute("BEGIN IMMEDIATE")
        store.submit_line_nowait(
            ts=time.time(), port="b", dir="-", chan="marker", seq=None, raw="note")
        while store.db_locked_since is None:        # the writer has it in hand, and waits
            await asyncio.sleep(0.005)
        store.submit_line_nowait(
            ts=time.time(), port="b", dir="tx", chan="cmd", seq=1, raw=">1 erase")

    fed = on_subscribe(monkeypatch, arrive)
    _at_the_end(monkeypatch, lock.rollback)
    out = _post(c, "/assert", chan="cmd", forbid=["erase"], timeout_ms=400)
    fed.result(5)
    assert (out["status"], out["checked_lines"]) == ("fail", 1), out


def test_a_loss_the_alias_counted_late_is_in_neither_side_of_a_window(c, monkeypatch) -> None:
    """`ledger.late` (a line refused after its port stopped waiting for it) is in the total
    a window compares, so it is in the marks it is compared at."""
    c.app.state.ports.get("b").ledger.late = 1
    fed = on_subscribe(monkeypatch, lambda: _feed(c, b"fine\n"))
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert (out["status"], out["gaps"]) == ("pass", []), out


def test_a_refused_line_is_a_gap_after_an_earlier_late_loss_too(c, monkeypatch) -> None:
    store = c.app.state.store
    real, real_end = store.submit_line_nowait, server_mod.CaptureWatch._fix_end

    def refuse(**kw):
        if kw["dir"] == "rx":
            raise StoreError("disk I/O error")
        return real(**kw)

    def fix_end(self) -> None:
        _feed(c, b"PANIC\n")
        real_end(self)
        monkeypatch.setattr(store, "submit_line_nowait", refuse)

    c.app.state.ports.get("b").ledger.late = 1
    monkeypatch.setattr(server_mod.CaptureWatch, "_fix_end", fix_end)
    out = _post(c, "/assert", forbid=["PANIC"], allow_empty=True, since_id=store.max_id())
    assert out["status"] == "incomplete", out
    assert out["gaps"] == ["port b lost 1 received line in the window "
                           "(mcu lines --chan sys says why)"]


def test_the_end_of_a_window_is_fixed_once(c) -> None:
    """A handler woken as the deadline passes fixes the end ahead of the timer, which then
    leaves it: the rows were judged against the first."""
    import asyncio

    from tests.support import on_loop

    async def run() -> None:
        loop = asyncio.get_running_loop()
        watch = server_mod.CaptureWatch(c.app.state.store, port="b", ports=c.app.state.ports)
        watch.open()
        try:
            watch.end_at(loop.time())
            await watch.last_batch()        # no pass of the loop since: the timer has not run
            first = watch.end
            assert first is not None
            await asyncio.sleep(0.02)
            assert watch.end is first
        finally:
            watch.close()

    on_loop(c, run())


def test_a_window_extended_past_its_end_goes_on(c) -> None:
    """Rows that came between the two ends are judged as any others."""
    import asyncio

    from tests.support import on_loop

    store = c.app.state.store

    async def run() -> list:
        loop = asyncio.get_running_loop()
        watch = server_mod.CaptureWatch(store, port="b", ports=c.app.state.ports)
        watch.open()
        try:
            watch.end_at(loop.time())
            while watch.end is None:
                await asyncio.sleep(0)
            await store.add_line(
                ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="late")
            assert await watch.next_batch(0) == []
            watch.end_at(loop.time() + 60)
            return await watch.next_batch(1)
        finally:
            watch.close()

    assert [r["raw"] for r in on_loop(c, run())] == ["late"]


# -- a port re-attached while the store was locked: its lines are still with the store ----


def _reattach(c: TestClient):
    return c.app.state.ports.attach("b", "sim://b", identify=False)


@pytest.fixture
def short_stop(monkeypatch):
    """A stop that gives up on its burst at once, as one behind a longer lock does."""
    monkeypatch.setattr(serial_link, "STOP_BURST_S", 0.05)


@pytest.mark.parametrize("detach_only", [False, True])
def test_a_line_left_by_a_stopped_port_is_not_in_a_later_window(
    c, monkeypatch, lock, short_stop, detach_only
) -> None:
    lock.execute("BEGIN IMMEDIATE")
    on_loop(c, _receive(c, b"ready\n"))
    on_loop(c, c.app.state.ports.detach("b") if detach_only else _reattach(c))

    async def go_on() -> None:      # stored in the window, however long the writer's pause is
        lock.rollback()
        await c.app.state.store.drain_writes()
        _feed(c, b"END\n", "other")

    freed = on_subscribe(monkeypatch, go_on)
    # Every port: a detached alias cannot be named, but its lines can still arrive.
    r = c.post("/wait", json={"timeout_ms": 20_000, "match": "^(ready|END)$"}).json()
    freed.result(5)
    assert (r["status"], r["dropped"], r["line"]["raw"]) == ("match", 0, "END"), r
    lines = c.get("/lines", params={"match": "^ready$"}).json()["lines"]
    assert lines and lines[0]["id"] < r["line"]["id"], "stored in the window"


def test_a_line_left_in_the_window_by_a_reattach_is_judged(
    c, monkeypatch, lock, short_stop
) -> None:
    async def arrive() -> None:
        lock.execute("BEGIN IMMEDIATE")
        await _receive(c, b"ready\n")
        await _reattach(c)

    fed = on_subscribe(monkeypatch, arrive)
    _at_the_end(monkeypatch, lock.rollback)
    out = _post(c, "/wait", match="ready", timeout_ms=1000)
    fed.result(5)
    assert (out["status"], out["dropped"]) == ("match", 0), out


def test_a_line_a_detached_port_left_unstored_is_reported_by_a_wait(
    c, monkeypatch, lock, short_stop
) -> None:
    monkeypatch.setattr(server_mod, "WINDOW_SETTLE_S", 0.05)

    async def arrive() -> None:
        lock.execute("BEGIN IMMEDIATE")
        await _receive(c, b"ready\n")
        await c.app.state.ports.detach("b")

    fed = on_subscribe(monkeypatch, arrive)
    r = c.post("/wait", json={"timeout_ms": 600, "match": "ready"}).json()
    fed.result(5)
    assert (r["status"], r["dropped"]) == ("timeout", 1), r


def test_a_mark_owed_nothing_settles_at_once() -> None:
    # A stop that gave up before any line of its burst had reached the store.
    mark = serial_link.RxMark(None, 3, 0)
    mark.owe([], 7)
    assert (mark.cut, mark.left) == (7, 0)


def test_a_window_opened_over_a_backlog_still_matches_after_a_reattach(
    c, monkeypatch, lock, short_stop
) -> None:
    lock.execute("BEGIN IMMEDIATE")
    on_loop(c, _receive(c, b"old\n"))

    async def go_on() -> None:
        await _reattach(c)
        lock.rollback()
        await c.app.state.store.drain_writes()
        c.app.state.ports.get("b")._on_bytes(time.time(), b"ready\n")

    fed = on_subscribe(monkeypatch, go_on)
    out = _post(c, "/wait", match="ready", timeout_ms=20_000)
    fed.result(5)
    assert out["status"] == "match" and out["waited_ms"] < 20_000, out


async def _receive(c: TestClient, data: bytes) -> None:
    """`data` received by port b and handed on to the store."""
    port = c.app.state.ports.get("b")
    port._on_bytes(time.time(), data)
    while port._rx_lines:
        await asyncio.sleep(0)


@pytest.mark.parametrize("since", [False, True])
def test_a_live_window_does_not_wait_out_the_commit_hold(c, monkeypatch, since) -> None:
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    now = on_loop(c, c.app.state.store.add_line(
        ts=time.time(), port="", dir="-", chan="marker", seq=None, raw="now"))
    if since:       # the hold is already running when the window opens
        on_loop(c, _receive(c, b"ready\n"))
        fed = None
    else:
        fed = on_subscribe(monkeypatch, lambda: _feed(c, b"ready\n"))
    out = _post(c, "/wait", match="ready", timeout_ms=20_000,
                **({"since_id": now["id"]} if since else {}))
    if fed is not None:
        fed.result(5)
    assert out["status"] == "match" and out["waited_ms"] < 15_000, out
    assert c.app.state.store.watching == 0


# -- a stored window up to the newest line, with lines received and not stored yet --------


def _until(what, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.01)


def _arrive(c, data: bytes) -> None:
    """_feed from the test's own thread."""
    async def arrive() -> None:
        _feed(c, data)
    on_loop(c, arrive())


def _stored(c, line: bytes) -> None:
    port = c.app.state.ports.get("b")
    _arrive(c, line)
    _until(lambda: port._rx_in and port._rx_out == port._rx_in)


def _behind_the_lock(c, lock, data: bytes) -> None:
    lock.execute("BEGIN IMMEDIATE")
    _arrive(c, data)
    _until(lambda: c.app.state.store.db_locked_since is not None)


def test_a_stored_window_whose_newest_lines_a_lock_holds_up_is_incomplete(c, lock) -> None:
    _stored(c, b"fine\n")
    _behind_the_lock(c, lock, b"one\nPANIC\n")
    out = _post(c, "/assert", timeout_ms=0, forbid=["PANIC"])
    assert (out["status"], out["checked_lines"]) == ("incomplete", 1), out
    assert out["gaps"] == ["port b: 2 lines received in the window not stored in time to be "
                           "judged (another process holds the capture's write lock)"]
    # Not of another board's window, nor of one that began after they came.
    out = _post(c, "/assert", timeout_ms=0, port="other", forbid=["PANIC"], allow_empty=True)
    assert out["status"] == "pass", out
    time.sleep(0.05)
    out = _post(c, "/assert", timeout_ms=0, last_ms=10, forbid=["PANIC"], allow_empty=True)
    assert out["gaps"] == [], out
    # Stored after all, they are judged.
    lock.rollback()
    _until(lambda: c.app.state.store.db_locked_since is None)
    assert _post(c, "/assert", timeout_ms=0, forbid=["PANIC"])["status"] == "fail"


def test_a_closed_session_lacks_nothing_received_after_it(c, lock) -> None:
    assert c.post("/sessions", json={"name": "s"}).status_code == 200
    _stored(c, b"fine\n")
    assert c.post("/sessions/stop").status_code == 200
    _behind_the_lock(c, lock, b"PANIC\n")
    out = _post(c, "/assert", timeout_ms=0, session="s", forbid=["PANIC"])
    assert (out["status"], out["gaps"]) == ("pass", []), out


def test_a_stored_window_on_the_hosts_rows_misses_those_behind_a_lock(c, lock) -> None:
    _behind_the_lock(c, lock, b"PANIC\n")
    out = _post(c, "/assert", timeout_ms=0, chan="cmd", forbid=["boot"], allow_empty=True)
    assert out["gaps"] == ["rows the host wrote in the window not stored in time to be judged "
                           "(another process holds the capture's write lock)"], out


def test_lines_held_longer_than_a_commit_make_a_stored_window_incomplete(
    c, monkeypatch
) -> None:
    store, port = c.app.state.store, c.app.state.ports.get("b")
    real, go = store._insert_when_unlocked, threading.Event()

    async def held(batch) -> None:
        while not go.is_set():
            await asyncio.sleep(0.01)
        await real(batch)

    _stored(c, b"fine\n")
    monkeypatch.setattr(store, "_insert_when_unlocked", held)
    try:
        _arrive(c, b"PANIC\n")
        _until(lambda: port._rx_out < port._rx_in)
        # A commit's length is what every busy port has, and is no gap.
        assert _post(c, "/assert", timeout_ms=0, forbid=["PANIC"])["status"] == "pass"
        monkeypatch.setattr(server_mod, "WINDOW_SETTLE_S", 0.05)
        time.sleep(0.1)
        out = _post(c, "/assert", timeout_ms=0, forbid=["PANIC"])
    finally:
        go.set()
    assert out["gaps"] == ["port b: 1 line received in the window not stored in time to be "
                           "judged (waited 50 ms for them)"], out
