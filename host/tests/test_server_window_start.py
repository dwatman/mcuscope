"""The start of a live /wait or /assert window (SPEC 3.4): what a port had received, or the
host had written, before the window opened is no part of it, however late the store commits
it. The store is held back by another connection's write lock, which is where a line waits
longest; a commit hold on a quiet board does the same for up to 100 ms."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import server as server_mod
from mcuscope.serial_link import RX_SAFETY_CAP, RxMark
from tests.support import attach_quiet, mk_app, on_loop, on_subscribe


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        attach_quiet(client, "b", "other")
        yield client


@pytest.fixture
def lock(c, tmp_path):
    """Another program's write lock on the capture, taken by `lock.execute("BEGIN IMMEDIATE")`."""
    conn = sqlite3.connect(tmp_path / "cap.db", timeout=5, isolation_level=None,
                           check_same_thread=False)
    yield conn
    if conn.in_transaction:
        conn.rollback()
    conn.close()


def _feed(c: TestClient, data: bytes, alias: str = "b") -> None:
    c.app.state.ports.get(alias)._on_bytes(time.time(), data)


def _received_before(c: TestClient, lock, data: bytes) -> None:
    """`data` is received and waits to be stored, behind another program's write lock."""
    async def arrive() -> None:
        lock.execute("BEGIN IMMEDIATE")
        _feed(c, data)
        await asyncio.sleep(0)

    on_loop(c, arrive())


def _then(c: TestClient, monkeypatch, lock, data: bytes = b""):
    """As the window opens `data` is received and the lock goes: both are stored inside it."""
    def arrive() -> None:
        _feed(c, data)
        lock.rollback()
    return on_subscribe(monkeypatch, arrive)


def _post(c: TestClient, path: str, **body) -> dict:
    r = c.post(path, json={"port": "b", "timeout_ms": 300, **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_wait_does_not_match_a_line_received_before_the_call(c, monkeypatch, lock) -> None:
    _received_before(c, lock, b"ready 1\n")
    fed = _then(c, monkeypatch, lock)
    out = _post(c, "/wait", match="ready")
    fed.result(5)
    assert (out["status"], out["dropped"]) == ("timeout", 0), out


def test_a_wait_matches_the_first_line_received_since_the_call(c, monkeypatch, lock) -> None:
    _received_before(c, lock, b"ready 1\n")
    fed = _then(c, monkeypatch, lock, b"ready 2\n")
    out = _post(c, "/wait", match="ready")
    fed.result(5)
    assert (out["status"], out["line"] and out["line"]["raw"]) == ("match", "ready 2"), out


def test_a_raw_send_is_not_answered_by_a_line_received_before_it(c, monkeypatch, lock) -> None:
    _received_before(c, lock, b"ready\n")
    fed = _then(c, monkeypatch, lock)       # the stale line commits with the send's tx row
    out = _post(c, "/wait", match="ready", send="go", send_mode="raw")
    fed.result(5)
    assert (out["status"], out["sends"]) == ("timeout", 1), out


def test_an_assert_judges_and_counts_only_what_came_since_the_call(c, monkeypatch, lock) -> None:
    _received_before(c, lock, b"PANIC\nboot\n")
    fed = _then(c, monkeypatch, lock, b"fine\n")
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert (out["status"], out["checked_lines"], out["gaps"]) == ("pass", 1, []), out
    out = _post(c, "/assert", expect=["boot"], forbid=["PANIC"], allow_empty=True)
    assert (out["status"], out["checked_lines"]) == ("fail", 0), out
    assert out["expect"][0]["matched"] is False


def test_a_loss_among_the_lines_received_before_the_call_is_no_gap(c, monkeypatch, lock) -> None:
    _received_before(c, lock, b"one\n" + b"x" * (RX_SAFETY_CAP + 1) + b"\ntwo\n")
    fed = _then(c, monkeypatch, lock, b"fine\n")
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert (out["status"], out["checked_lines"], out["gaps"]) == ("pass", 1, []), out


def test_a_loss_since_the_call_is_still_a_gap(c, monkeypatch, lock) -> None:
    _received_before(c, lock, b"one\n")
    fed = _then(c, monkeypatch, lock, b"x" * (RX_SAFETY_CAP + 1) + b"\nfine\n")
    out = _post(c, "/assert", forbid=["PANIC"])
    fed.result(5)
    assert (out["status"], out["checked_lines"]) == ("incomplete", 1), out
    assert out["gaps"] == ["port b lost 1 received line in the window "
                           "(mcu lines --chan sys says why)"]


@pytest.mark.parametrize("chan", ["marker", "cmd"])
def test_a_host_row_written_before_the_call_is_not_judged(c, monkeypatch, lock, chan) -> None:
    """With `chan` the host's own rows are candidates. One queued before the call commits
    after it; the lock's notice then takes an id among them, so counting ids cannot tell."""
    store = c.app.state.store
    row = {"marker": dict(dir="-", chan="marker", seq=None),
           "cmd": dict(dir="tx", chan="cmd", seq=1)}[chan]

    async def before() -> None:
        lock.execute("BEGIN IMMEDIATE")
        store.submit_line_nowait(ts=time.time(), port="b", raw="step 1", **row)
        await asyncio.sleep(0)

    def arrive() -> None:
        store.submit_line_nowait(ts=time.time(), port="b", raw="step 2", **row)
        lock.rollback()

    on_loop(c, before())
    fed = on_subscribe(monkeypatch, arrive)
    out = _post(c, "/wait", match="step", chan=chan)
    fed.result(5)
    assert (out["status"], out["line"] and out["line"]["raw"]) == ("match", "step 2"), out


def test_a_window_after_since_id_keeps_the_lines_received_before_the_call(
    c, monkeypatch, lock
) -> None:
    since = c.app.state.store.max_id()
    _received_before(c, lock, b"ready 1\n")
    fed = _then(c, monkeypatch, lock)
    out = _post(c, "/wait", match="ready", since_id=since)
    fed.result(5)
    assert (out["status"], out["line"] and out["line"]["raw"]) == ("match", "ready 1"), out
    _received_before(c, lock, b"PANIC\n")
    fed = _then(c, monkeypatch, lock)
    out = _post(c, "/assert", forbid=["PANIC"], since_id=out["line"]["id"])
    fed.result(5)
    assert (out["status"], out["checked_lines"]) == ("fail", 1), out


@pytest.mark.parametrize("endpoint", ["/wait", "/assert"])
def test_a_queued_command_opens_the_window_at_its_turn(c, endpoint) -> None:
    """What the board sent while the command waited behind another client's is not judged."""
    port, store = c.app.state.ports.get("b"), c.app.state.store

    async def after_another_command(cmd, timeout_ms, eol=None, locked=None):
        _feed(c, b"ready 1\n")
        await store.drain_writes()
        _feed(c, b"ready 2\n")          # received, and not stored when the turn comes
        locked()
        _feed(c, b"ready 3\n")
        return {"status": "ok", "seq": 0, "data": "", "latency_ms": 1.0, "line_id": None}

    port.send_command = after_another_command
    if endpoint == "/wait":
        out = _post(c, "/wait", match="ready", send="go")
        assert (out["status"], out["line"] and out["line"]["raw"]) == ("match", "ready 3"), out
    else:
        out = _post(c, "/assert", forbid=["ready [12]"], send="go")
        assert (out["status"], out["checked_lines"], out["dropped"]) == ("pass", 1, 0), out


def test_a_stored_row_waits_for_its_port_to_say_which_side_of_the_start_it_is(c) -> None:
    """A row is broadcast before its port has settled the mark. Until then it is kept back,
    and counted as unjudged if the window is answered first."""
    store, port = c.app.state.store, c.app.state.ports.get("b")

    async def run() -> None:
        watch = server_mod.CaptureWatch(store, port="b", ports=c.app.state.ports)
        watch.open()
        try:
            mark = watch.start.marks["b"] = RxMark(port, 1, 0)     # a line still on its way
            row = await store.add_line(
                ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="which")
            assert await watch.next_batch(0) == [] and watch.dropped_total() == 1
            mark.cut = row["id"] - 1
            assert await watch.next_batch(0) == [row] and watch.dropped_total() == 0
            mark.cut = None
            again = await store.add_line(
                ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="before")
            assert await watch.next_batch(0) == []
            mark.cut = again["id"]
            assert await watch.next_batch(0) == [] and watch.dropped_total() == 0
        finally:
            watch.close()

    on_loop(c, run())
