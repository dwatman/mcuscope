"""A send the capture cannot record (SPEC 3.4): refused unsent while another process has the
capture locked, and, where the capture fails only after the write, answered as sent."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import pytest

from tests.support import Stack, attach_quiet, on_loop, stack_client


@pytest.fixture
def lock(stack: Stack):
    """Another program's write lock on the capture, taken by `lock.execute("BEGIN IMMEDIATE")`."""
    # Nothing else may meet the lock before the test does: not what the ping sent on connect
    # stores, the row naming the target last, nor the simulator's periodic CAN traffic.
    port = stack.app.state.ports.get(stack.alias)
    _until(lambda: port.target is not None and not port._bg_tasks)
    link = stack.sim.links[-1]
    with link._lock:    # not during a poll
        link._source._sim.sim.poll_events = lambda: []
    time.sleep(0.1)     # what the last poll gave is on its way to the writer
    on_loop(stack, stack.app.state.store.drain_writes())
    conn = sqlite3.connect(stack.app.state.store._db_path, timeout=5, isolation_level=None)
    yield conn
    if conn.in_transaction:
        conn.rollback()
    conn.close()


def _until(what, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.01)


def _notice_the_lock(stack: Stack) -> None:
    """A row for the writer to meet the lock with."""
    store = stack.app.state.store

    async def queue() -> None:
        store.submit_line_nowait(ts=time.time(), port="", dir="-", chan="sys", seq=None, raw="x")

    on_loop(stack, queue())
    _until(lambda: store.db_locked_since is not None)


def _on_the_wire(stack: Stack, text: bytes) -> list[bytes]:
    return [w for w in stack.sim.written if text in w]


def _tx(c, text: str) -> list[dict]:
    return c.get("/lines", params={"chan": "cmd", "match": text, "limit": 10}).json()["lines"]


@pytest.mark.parametrize("path,body", [
    ("/send", {"line": "gpio x"}),
    ("/cmd", {"cmd": "gpio x"}),
    ("/break", {"ms": 5}),
    ("/wait", {"match": "NEVER", "send": "gpio x"}),
    ("/wait", {"match": "NEVER", "send": "gpio x", "send_mode": "raw"}),
    ("/assert", {"forbid": ["NEVER"], "send": "gpio x", "timeout_ms": 100}),
    ("/assert", {"forbid": ["NEVER"], "send": "gpio x", "send_mode": "raw", "timeout_ms": 100}),
])
def test_a_send_is_refused_unsent_while_the_capture_is_locked(
    stack: Stack, lock, path, body
) -> None:
    lock.execute("BEGIN IMMEDIATE")
    _notice_the_lock(stack)
    with stack_client(stack) as c:
        r = c.post(path, json=body)
        assert r.status_code == 503, r.text
        error = r.json()["error"]
        assert error.startswith("the capture is locked by another process since "), error
        assert error.endswith("; nothing was sent"), error
        assert not _on_the_wire(stack, b"gpio") and not stack.sim.breaks
        assert not stack.app.state.ports.get(stack.alias)._cmd_lock.locked()
        # Positive control: with the lock gone the same request goes out.
        lock.rollback()
        r = c.post(path, json=body)
        assert r.status_code == 200, r.text
        assert _on_the_wire(stack, b"gpio") or stack.sim.breaks


def test_a_lock_that_is_gone_refuses_nothing(stack: Stack) -> None:
    """A sweep met it, and a board with nothing to write has not closed the episode since."""
    store = stack.app.state.store

    async def met() -> None:
        store._lock_held()

    on_loop(stack, met())
    with stack_client(stack) as c:
        assert c.post("/cmd", json={"cmd": "ping"}).json()["status"] == "ok"
    assert store.db_locked_since is None


def test_a_send_as_the_lock_begins_says_it_went_out(stack: Stack, lock) -> None:
    lock.execute("BEGIN IMMEDIATE")
    with stack_client(stack) as c:
        started = time.monotonic()
        r = c.post("/send", json={"line": "k"})
        assert time.monotonic() - started < 5
        body = r.json()
        assert r.status_code == 200 and body["ok"] is True and body["line_id"] is None, r.text
        assert "locked by another process" in body["not_recorded"], body
        assert len(_on_the_wire(stack, b"k\n")) == 1
        lock.rollback()
        _until(lambda: _tx(c, "^k$"))     # and it is recorded once that is possible


def test_a_command_as_the_lock_begins_gets_its_answer(stack: Stack, lock) -> None:
    lock.execute("BEGIN IMMEDIATE")
    with stack_client(stack) as c:
        started = time.monotonic()
        body = c.post("/cmd", json={"cmd": "ping", "timeout_ms": 500}).json()
        assert time.monotonic() - started < 5
        assert (body["status"], body["line_id"]) == ("ok", None), body
        assert "monitor" in body["data"] and "locked by another" in body["not_recorded"], body
        assert not stack.app.state.ports.get(stack.alias)._cmd_lock.locked()
        lock.rollback()
        _until(lambda: c.get("/lines", params={"chan": "resp", "match": "<2 "}).json()["lines"])


def _answering(c, *chunks: bytes) -> list[bytes]:
    """Port b, on a link whose far end sends `chunks`, 50 ms apart, once it is written to."""
    attach_quiet(c, "b")
    port = c.app.state.ports.get("b")
    written: list[bytes] = []

    async def answer() -> None:
        for chunk in chunks:
            port._on_bytes(time.time(), chunk)
            await asyncio.sleep(0.05)

    def write(data: bytes) -> None:
        written.append(data)
        asyncio.run_coroutine_threadsafe(answer(), port._loop)

    port._link.write = write
    return written


@pytest.fixture
def quiet_lock(client, tmp_path):
    conn = sqlite3.connect(tmp_path / "cap.db", timeout=5, isolation_level=None,
                           check_same_thread=False)
    yield conn
    if conn.in_transaction:
        conn.rollback()
    conn.close()


def test_an_answer_held_behind_other_lines_is_not_called_silence(client, quiet_lock) -> None:
    written = _answering(client, b"log\n", b"<1 OK there\n")
    quiet_lock.execute("BEGIN IMMEDIATE")
    r = client.post("/cmd", json={"cmd": "ping", "timeout_ms": 300})
    assert r.status_code == 503 and written == [b">1 ping\n"], r.text
    error = r.json()["error"]
    assert error.startswith("the command was sent to the board, but the capture is locked"), error


def test_a_silent_board_is_still_a_timeout_under_a_lock(client, quiet_lock) -> None:
    _answering(client)
    quiet_lock.execute("BEGIN IMMEDIATE")
    body = client.post("/cmd", json={"cmd": "ping", "timeout_ms": 200}).json()
    assert (body["status"], body["rx_lines"]) == ("timeout", 0), body
    assert "locked by another process" in body["not_recorded"], body


def test_a_full_disk_does_not_fail_what_reached_the_board(client, monkeypatch) -> None:
    def full(*_a) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    written = _answering(client, b"<1 OK there\n")
    with monkeypatch.context() as m:
        m.setattr(client.app.state.store, "_insert_batch", full)
        m.setattr(client.app.state.store, "_insert", full)
        body = client.post("/cmd", json={"cmd": "ping"}).json()
        assert (body["status"], body["data"], body["line_id"]) == ("ok", "there", None), body
        assert body["not_recorded"] == "database or disk is full", body
        r = client.post("/send", json={"line": "k"})
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "line_id": None,
                            "not_recorded": "database or disk is full"}
    assert written == [b">1 ping\n", b"k\n"]
    # Positive control: with room again nothing is said.
    body = client.post("/send", json={"line": "k"}).json()
    assert body["line_id"] and "not_recorded" not in body, body


def test_a_board_still_answers_after_the_capture_has_failed(client) -> None:
    _answering(client, b"<1 OK there\n")
    on_loop(client, client.app.state.store._fail_capture("the capture was replaced"))
    body = client.post("/cmd", json={"cmd": "ping", "timeout_ms": 500}).json()
    assert (body["status"], body["data"]) == ("ok", "there"), body
    assert body["not_recorded"] == "the capture was replaced", body


def test_an_ordinary_send_waits_for_its_row_however_short_the_deadline(client) -> None:
    _answering(client)
    body = client.post("/cmd", json={"cmd": "ping", "timeout_ms": 1}).json()
    assert body["status"] == "timeout" and "not_recorded" not in body, body


def test_a_wait_whose_board_dropped_before_answering_says_it_was_sent(client) -> None:
    written = _answering(client)
    port = client.app.state.ports.get("b")
    real = port._link.write
    port._link.write = lambda data: (real(data), port._loop.call_soon_threadsafe(
        port._on_disconnect))
    r = client.post("/wait", json={"match": "ready", "send": "reset"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["cmd_result"]) == ("send_failed", {"status": "disconnected"})
    assert (body["sends"], body["line"]) == (1, None) and written == [b">1 reset\n"], body


def _slow_commits(client, monkeypatch, seconds: float) -> None:
    store = client.app.state.store
    real = store._insert_when_unlocked

    async def slow(batch) -> None:
        await asyncio.sleep(seconds)
        await real(batch)

    monkeypatch.setattr(store, "_insert_when_unlocked", slow)


def test_an_answer_whose_row_lands_just_after_the_deadline_is_recorded(client, monkeypatch) -> None:
    _answering(client, b"<1 OK there\n")
    _slow_commits(client, monkeypatch, 0.2)
    body = client.post("/cmd", json={"cmd": "ping", "timeout_ms": 100}).json()
    assert body["status"] == "ok" and body["line_id"] and "not_recorded" not in body, body


def test_a_command_whose_own_row_lands_after_its_answer_is_recorded(client, monkeypatch) -> None:
    # Under load the answer can be queued a commit ahead of the command's own row.
    _answering(client, b"<1 OK there\n")
    _slow_commits(client, monkeypatch, 0.1)
    port = client.app.state.ports.get("b")
    real = port._record_tx

    def later(*a):
        async def record():
            await asyncio.sleep(0.15)
            return await real(*a)
        return asyncio.ensure_future(record())

    monkeypatch.setattr(port, "_record_tx", later)
    body = client.post("/cmd", json={"cmd": "ping"}).json()
    assert body["status"] == "ok" and body["line_id"] and "not_recorded" not in body, body
