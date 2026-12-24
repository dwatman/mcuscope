"""An /assert over a window the capture lost lines of is `incomplete` (SPEC 3.4): received
lines dropped before storage, live or stored, and a session whose oldest lines are gone."""

from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from mcuscope import serial_link
from mcuscope import store as store_mod
from mcuscope.serial_link import RX_SAFETY_CAP
from mcuscope.store import StoreError
from tests.support import attach_quiet, mk_app, on_loop, on_subscribe, started_store

LONG = b"x" * (RX_SAFETY_CAP + 1) + b"\n"


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        attach_quiet(client, "b", "other")
        yield client


async def _bytes(c: TestClient, data: bytes, alias: str = "b") -> None:
    """`data` through the port's own framing and store path, sys rows included."""
    port = c.app.state.ports.get(alias)
    port._on_bytes(time.time(), data)
    await _stored(port)


async def _stored(port) -> None:
    while port._rx_out < port._rx_in or port._bg_tasks:
        await asyncio.sleep(0.005)


def _assert(c: TestClient, **body) -> dict:
    r = c.post("/assert", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _manifest(c: TestClient, session: str) -> dict:
    r = c.get(f"/sessions/{session}/bundle")
    assert r.status_code == 200, r.text
    return json.loads(zipfile.ZipFile(io.BytesIO(r.content)).read("manifest.json"))


def _live(c: TestClient, monkeypatch, data: bytes, alias: str = "b", **body) -> dict:
    fed = on_subscribe(monkeypatch, lambda: _bytes(c, data, alias))
    out = _assert(c, timeout_ms=300, **body)
    fed.result(5)
    return out


def test_a_live_window_with_an_over_long_line_is_incomplete(c, monkeypatch) -> None:
    body = _live(c, monkeypatch, b"hello\n" + LONG, port="b", forbid=["PANIC"])
    assert body["status"] == "incomplete" and body["dropped"] == 0, body
    assert body["gaps"] == ["port b lost 1 received line in the window "
                            "(mcu lines --chan sys says why)"]
    assert body["reason"] == body["gaps"][0]
    # Positive control: the next window lost nothing.
    body = _live(c, monkeypatch, b"hello\n", port="b", forbid=["PANIC"])
    assert body["status"] == "pass" and body["gaps"] == [] and body["reason"] is None, body


def test_a_loss_with_no_row_of_its_own_still_counts_live(c, monkeypatch) -> None:
    on_loop(c, _bytes(c, LONG))                     # the episode's one opening row
    body = _live(c, monkeypatch, LONG, port="b", forbid=["PANIC"])
    assert body["status"] == "incomplete", body     # and not `empty`: lines came


def test_a_live_loss_is_scoped_and_decided_like_a_shed_row(c, monkeypatch) -> None:
    both = b"hello\n" + LONG
    other = _live(c, monkeypatch, both, alias="other", port="b", forbid=["PANIC"],
                  allow_empty=True)
    assert other["status"] == "pass" and other["gaps"] == [], other
    every = _live(c, monkeypatch, both, alias="other", forbid=["PANIC"])
    assert every["status"] == "incomplete", every
    assert _live(c, monkeypatch, both, port="b", forbid=["hello"])["status"] == "fail"
    assert _live(c, monkeypatch, both, port="b", expect=["hello"])["status"] == "pass"
    assert _live(c, monkeypatch, both, port="b", expect=["never"])["status"] == "incomplete"
    allowed = _live(c, monkeypatch, both, port="b", forbid=["PANIC"], allow_dropped=True)
    assert allowed["status"] == "pass" and len(allowed["gaps"]) == 1, allowed


def test_a_stored_window_reads_the_loss_from_its_sys_rows(c) -> None:
    on_loop(c, _bytes(c, b"hello\n" + LONG))
    for scope in ({}, {"port": "b"}, {"last_ms": 60_000}):
        body = _assert(c, forbid=["PANIC"], **scope)
        assert body["status"] == "incomplete", (scope, body)
        assert len(body["gaps"]) == 1, body
        assert body["gaps"][0].startswith(
            "port b: dropped 1 received line longer than the 4096 byte cap (after line")
    # The rows of a channel only the host writes cannot be among the lost ones.
    assert _assert(c, forbid=["PANIC"], chan="sys")["status"] == "pass"
    assert _assert(c, forbid=["PANIC"], port="other", allow_empty=True)["status"] == "pass"


def test_a_session_inside_an_open_loss_episode_is_incomplete(c) -> None:
    """The opening row is before the session and the closing one is not written yet."""
    on_loop(c, _bytes(c, LONG))
    c.post("/sessions", json={"name": "mid"})
    on_loop(c, _bytes(c, LONG + b"hello\n" + LONG))
    c.post("/sessions/stop", json={})
    body = _assert(c, session="mid", port="b", forbid=["PANIC"])
    assert body["status"] == "incomplete", body
    assert body["gaps"] == ["port b lost received lines not yet in a sys row"]
    lost = _manifest(c, "mid")["lost"]             # the bundle reads it the same way
    assert lost == {"b": {"notices": 0, "first": body["gaps"][0]}}
    on_loop(c, _bytes(c, b"clean\n"))              # ends the episode, after the session
    body = _assert(c, session="mid", port="b", forbid=["PANIC"])
    assert body["status"] == "incomplete", body
    assert body["gaps"][0].startswith("port b: dropped 2 more received lines between ")
    assert _manifest(c, "mid")["lost"]["b"]["notices"] == 1
    # Positive control: the session after it is whole.
    c.post("/sessions", json={"name": "after"})
    on_loop(c, _bytes(c, b"hello\n"))
    assert _assert(c, session="after", port="b", forbid=["PANIC"])["status"] == "pass"


def test_a_trimmed_session_is_incomplete_and_listed_as_trimmed(c) -> None:
    c.post("/sessions", json={"name": "soak"})
    on_loop(c, _bytes(c, b"line 1\nline 2\nline 3\n"))
    c.post("/sessions/stop", json={})

    def listed() -> bool:
        (by_name,) = c.get("/sessions", params={"name": "soak"}).json()["sessions"]
        by_list = next(s for s in c.get("/sessions").json()["sessions"] if s["name"] == "soak")
        assert by_name["trimmed"] is by_list["trimmed"]
        return by_name["trimmed"]

    assert listed() is False
    assert _assert(c, session="soak", forbid=["PANIC"])["status"] == "pass"
    (row,) = c.get("/lines", params={"match": "^line 1$"}).json()["lines"]
    c.post("/purge", json={"id_to": row["id"]})
    assert listed() is True
    body = _assert(c, session="soak", forbid=["line 1"])
    assert body["status"] == "incomplete", body
    assert body["reason"] == "session soak lost its oldest lines to retention or a purge"
    assert _assert(c, session="soak", forbid=["line 1"], allow_dropped=True)["status"] == "pass"


def test_a_session_with_every_line_gone_does_not_pass_as_a_quiet_one(c) -> None:
    c.post("/sessions", json={"name": "gone"})
    on_loop(c, _bytes(c, b"PANIC\n"))
    c.post("/sessions/stop", json={})
    c.post("/purge", json={"session": "gone"})
    body = _assert(c, session="gone", forbid=["PANIC"], allow_empty=True)
    assert body["status"] == "incomplete" and body["checked_lines"] == 0, body


def _status(c: TestClient, session: str, **body) -> str:
    return _assert(c, session=session, port="b", forbid=["PANIC"], **body)["status"]


def _refuse_one(c: TestClient, monkeypatch, line: bytes) -> None:
    """`line` arrives while the store refuses it (a full disk)."""
    port, store = c.app.state.ports.get("b"), c.app.state.store

    async def feed() -> None:
        dropped = port.rx_dropped
        with monkeypatch.context() as mp:
            def full(**kw):
                raise RuntimeError("disk full")
            mp.setattr(store, "submit_line_nowait", full)
            port._on_bytes(time.time(), line)
            while port.rx_dropped == dropped:
                await asyncio.sleep(0.005)

    on_loop(c, feed())


def test_a_refused_line_stays_a_gap_when_its_row_lands_after_the_session(c, monkeypatch) -> None:
    c.post("/sessions", json={"name": "before"})
    on_loop(c, _bytes(c, b"hello\n"))
    c.post("/sessions", json={"name": "s"})
    on_loop(c, _bytes(c, b"hello\n"))
    _refuse_one(c, monkeypatch, b"PANIC\n")
    c.post("/sessions/stop", json={})
    assert _status(c, "s") == "incomplete"
    assert _status(c, "before") == "pass"           # ended before the store failed
    on_loop(c, _bytes(c, b"clean\n"))               # writes the notice, after the session
    assert _status(c, "s") == "incomplete" and _status(c, "before") == "pass"


def test_another_loss_row_does_not_hide_an_open_episode(c) -> None:
    on_loop(c, _bytes(c, LONG))
    c.post("/sessions", json={"name": "s"})
    on_loop(c, _bytes(c, b"hello\n" + LONG))
    on_loop(c, _bytes(c, LONG))
    c.post("/sessions/stop", json={})
    port = c.app.state.ports.get("b")

    async def cut() -> None:
        port._on_bytes(time.time(), b"part")
        port._on_disconnect()
        while port._bg_tasks:
            await asyncio.sleep(0.005)

    on_loop(c, cut())
    assert _status(c, "s") == "incomplete"
    on_loop(c, _bytes(c, b"ok\n"))
    assert _status(c, "s") == "incomplete"


def test_a_loss_row_on_its_way_to_the_store_is_not_missed(c, monkeypatch) -> None:
    c.post("/sessions", json={"name": "s"})
    store, port = c.app.state.store, c.app.state.ports.get("b")
    real = store.add_line

    async def held(**kw):
        if kw["chan"] == "sys":
            await asyncio.sleep(0.4)
        return await real(**kw)

    monkeypatch.setattr(store, "add_line", held)

    async def feed() -> None:
        port._on_bytes(time.time(), b"hello\n" + LONG)

    on_loop(c, feed())
    assert _status(c, "s") == "incomplete"          # no row yet
    c.post("/sessions/stop", json={})
    c.post("/sessions", json={"name": "next"})
    assert _status(c, "s") == "incomplete"
    on_loop(c, _stored(port))                       # its row is in the next session
    assert _status(c, "s") == "incomplete"
    assert _status(c, "next", allow_empty=True) == "pass"


def test_a_session_started_after_the_last_loss_is_whole(c) -> None:
    """The episode's closing row lands in the new session, but names the lines before it."""
    on_loop(c, _bytes(c, LONG))
    on_loop(c, _bytes(c, LONG))
    c.post("/sessions", json={"name": "clean"})
    assert _status(c, "clean", allow_empty=True) == "pass"
    on_loop(c, _bytes(c, b"hello\n"))
    c.post("/sessions/stop", json={})
    rows = [r["raw"] for r in c.get("/lines", params={"session": "clean"}).json().get("lines", [])]
    assert _status(c, "clean") == "pass", rows


def test_a_loss_while_the_port_stops_reaches_a_row(c) -> None:
    """Between the stop event and the reader's exit its bytes still arrive, and rows other
    than stop()'s own are withheld."""
    ports = c.app.state.ports
    c.post("/sessions", json={"name": "s"})
    on_loop(c, _bytes(c, b"hello\n"))

    async def detach() -> None:
        port = ports.get("b")
        port._stop.set()
        port._on_bytes(time.time(), LONG)
        assert port.unrecorded_loss()
        await ports.detach("b")

    on_loop(c, detach())
    c.post("/sessions/stop", json={})
    assert ports.rx_dropped("b") == {"b": 1}
    body = _assert(c, session="s", port="b", forbid=["PANIC"])
    assert body["status"] == "incomplete", body
    assert "longer than the 4096 byte cap" in body["gaps"][1]


@pytest.mark.parametrize("lost", ["over-long", "unterminated"])
def test_a_loss_behind_a_backlog_is_placed_where_its_neighbours_are(c, lost) -> None:
    """The lines ahead of it were not stored yet when it arrived."""
    port, store = c.app.state.ports.get("b"), c.app.state.store
    lines = b"".join(b"line %d\n" % i for i in range(2500))

    async def feed() -> None:
        port._on_bytes(time.time(), lines)
        port._on_bytes(time.time(), LONG if lost == "over-long" else LONG[:-1])
        port._on_bytes(time.time(), b"\n" + lines if lost == "unterminated" else lines)
        while port._rx_out < 1000:                  # the first burst; the loss is in the next
            await asyncio.sleep(0)
        await store.start_session("s")
        await _stored(port)

    on_loop(c, feed())
    kept = c.get("/lines", params={"session": "s", "match": "^line 2499$"}).json()["lines"]
    assert len(kept) == 2, "the session holds both sides of the hole"
    assert _status(c, "s") == "incomplete"


def test_a_live_window_opened_over_a_backlog_holds_none_of_it(c, monkeypatch) -> None:
    """Lines received before the call are not in the window, nor is a loss among them,
    though they are stored after it opened."""
    port = c.app.state.ports.get("b")
    gate = asyncio.Event()
    real = port._store_rx_batch

    async def held(batch) -> None:
        await gate.wait()
        await real(batch)

    monkeypatch.setattr(port, "_store_rx_batch", held)

    async def feed() -> None:
        port._on_bytes(time.time(), b"before\n" + LONG + b"after\n")
        await asyncio.sleep(0.02)

    async def release() -> None:
        port._on_bytes(time.time(), b"inside\n")
        gate.set()

    on_loop(c, feed())
    fed = on_subscribe(monkeypatch, release)
    body = _assert(c, timeout_ms=300, port="b", forbid=["before|after"])
    fed.result(5)
    assert (body["status"], body["checked_lines"], body["gaps"], body["dropped"]) == (
        "pass", 1, [], 0), body


def test_a_loss_row_the_store_refused_is_written_later(c, monkeypatch) -> None:
    c.post("/sessions", json={"name": "s"})
    store, port = c.app.state.store, c.app.state.ports.get("b")
    real = store.add_line

    async def refuse(**kw):
        if kw["chan"] == "sys":
            raise StoreError("disk I/O error")
        return await real(**kw)

    with monkeypatch.context() as mp:
        mp.setattr(store, "add_line", refuse)
        on_loop(c, _bytes(c, b"hello\n" + LONG))
    c.post("/sessions/stop", json={})
    assert _status(c, "s") == "incomplete"
    on_loop(c, _bytes(c, b"clean\n"))
    assert port.unrecorded_loss() == []
    assert _status(c, "s") == "incomplete"


def test_a_loss_no_row_could_record_outlives_the_detach(c, monkeypatch, caplog) -> None:
    c.post("/sessions", json={"name": "s"})
    store = c.app.state.store

    async def refuse(**kw):
        raise StoreError("disk I/O error")

    with monkeypatch.context() as mp:
        mp.setattr(store, "add_line", refuse)
        on_loop(c, _bytes(c, b"hello\n" + LONG))
        c.delete("/ports/b")
    assert "row not stored: port b: dropped 1 " in caplog.text
    c.post("/sessions/stop", json={})
    c.post("/sessions", json={"name": "next"})
    assert _status(c, "s") == "incomplete"
    assert _status(c, "next", allow_empty=True) == "pass"
    # The next attach writes it, so a restarted daemon knows of it too.
    on_loop(c, c.app.state.ports.attach("b", "sim://x", identify=False))
    on_loop(c, _bytes(c, b"hello\n"))
    assert c.app.state.ports.unrecorded_loss("b") == {"b": []}
    assert _status(c, "s") == "incomplete" and _status(c, "next") == "pass"


def test_a_row_committing_during_the_queries_is_not_missed(c, monkeypatch) -> None:
    """Its id is past the frozen window, and it is no longer on its way by the loss check."""
    store, port = c.app.state.store, c.app.state.ports.get("b")
    add, query = store.add_line, store.query_lines_safe

    async def held(**kw):
        if kw["chan"] == "sys":
            await asyncio.sleep(0.1)
        return await add(**kw)

    async def slow(**kw):
        out = await query(**kw)
        await asyncio.sleep(0.3)
        return out

    monkeypatch.setattr(store, "add_line", held)
    monkeypatch.setattr(store, "query_lines_safe", slow)

    async def feed() -> None:
        port._on_bytes(time.time(), b"hello\n" + LONG)
        while port._rx_out < port._rx_in:
            await asyncio.sleep(0.001)

    on_loop(c, feed())
    assert _assert(c, last_ms=60_000, port="b", forbid=["PANIC"])["status"] == "incomplete"


def test_a_line_refused_with_the_session_end_in_its_commit_is_inside(c, monkeypatch) -> None:
    c.post("/sessions", json={"name": "s"})
    on_loop(c, _bytes(c, b"hello\n"))
    store, port = c.app.state.store, c.app.state.ports.get("b")

    async def feed() -> None:
        futs = []

        def refused_later(**kw):
            futs.append(asyncio.get_running_loop().create_future())
            return futs[-1]

        with monkeypatch.context() as mp:
            mp.setattr(store, "submit_line_nowait", refused_later)
            port._on_bytes(time.time(), b"PANIC\n")
            while not futs:
                await asyncio.sleep(0)
        await store.stop_session()
        futs[0].set_exception(StoreError("refused"))
        await _stored(port)

    on_loop(c, feed())
    assert _status(c, "s") == "incomplete"
    on_loop(c, _bytes(c, b"clean\n"))
    assert _status(c, "s") == "incomplete"


def test_a_window_opened_inside_a_discarded_line_is_incomplete(c, monkeypatch) -> None:
    """Counted when the cap was passed, before the window, though it ends inside it."""
    head, tail = b"x" * (RX_SAFETY_CAP + 1), b"PANIC tail\nhello\n"
    on_loop(c, _bytes(c, head))
    live = _live(c, monkeypatch, tail, port="b", forbid=["PANIC"])
    assert live["status"] == "incomplete", live
    on_loop(c, _bytes(c, head))
    c.post("/sessions", json={"name": "s"})
    assert _status(c, "s", allow_empty=True) == "pass", "nothing more of it has arrived"
    assert _assert(c, timeout_ms=100, port="b", forbid=["PANIC"], allow_empty=True)[
        "status"] == "pass"
    on_loop(c, _bytes(c, tail))
    assert _status(c, "s") == "incomplete"
    # Positive control: the line ended with that session.
    c.post("/sessions", json={"name": "after"})
    on_loop(c, _bytes(c, b"hello\n"))
    assert _status(c, "after") == "pass"


def test_an_old_open_loss_is_outside_a_recent_window(c) -> None:
    on_loop(c, _bytes(c, LONG))
    on_loop(c, _bytes(c, LONG))                     # no row yet: the episode is open
    time.sleep(0.3)
    assert _assert(c, last_ms=200, port="b", forbid=["PANIC"], allow_empty=True)[
        "status"] == "pass"
    assert _assert(c, last_ms=60_000, port="b", forbid=["PANIC"])["status"] == "incomplete"


def test_a_sustained_overflow_gets_a_closing_row(c, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 10)
    port = c.app.state.ports.get("b")

    async def feed() -> None:
        for _ in range(2):
            port._on_bytes(time.time(), b"".join(b"%d\n" % i for i in range(15)))
        await _stored(port)
        port._on_bytes(time.time(), b"clean\n")
        await _stored(port)

    on_loop(c, feed())
    rows = [r["raw"] for r in c.get(
        "/lines", params={"chan": "sys", "port": "b", "match": "overflow|dropped"}).json()["lines"]]
    assert len(rows) == 2 and port.rx_dropped == 20, rows
    assert any(r.startswith("port b: dropped 15 more received lines between ") for r in rows)


def test_a_loss_after_the_session_ended_is_outside_it(c) -> None:
    c.post("/sessions", json={"name": "s"})
    on_loop(c, _bytes(c, b"hello\n"))
    on_loop(c, c.app.state.store.stop_session())    # its end marker is the newest line
    on_loop(c, _bytes(c, LONG))
    assert _status(c, "s") == "pass"
    assert _assert(c, port="b", forbid=["PANIC"])["status"] == "incomplete"


def test_a_port_being_detached_still_reports_its_open_losses(c, monkeypatch) -> None:
    ports, port = c.app.state.ports, c.app.state.ports.get("b")
    on_loop(c, _bytes(c, LONG))
    on_loop(c, _bytes(c, LONG))
    real, seen = port.stop, []

    async def stop(cause: str) -> None:
        seen.append(ports.unrecorded_loss("b"))
        await real(cause)

    monkeypatch.setattr(port, "stop", stop)
    c.delete("/ports/b")
    assert len(seen[0]["b"]) == 1 and ports.unrecorded_loss("b") == {"b": []}


def test_a_refused_line_keeps_its_reason_when_the_port_stops(c, monkeypatch) -> None:
    _refuse_one(c, monkeypatch, b"PANIC\n")

    async def detach() -> None:
        port = c.app.state.ports.get("b")
        port._stop.set()                            # the next line is stored after the stop began
        port._on_bytes(time.time(), b"clean\n")
        await _stored(port)
        await c.app.state.ports.detach("b")

    on_loop(c, detach())
    (row,) = c.get("/lines", params={"chan": "sys", "match": "could not be stored"}).json()["lines"]
    assert row["raw"].endswith(": disk full")


def _hold_commits(c: TestClient, monkeypatch, seconds: float) -> None:
    """The writer stalls before each commit, as behind another process's lock."""
    store = c.app.state.store
    real = store._insert_when_unlocked

    async def held(batch) -> None:
        await asyncio.sleep(seconds)
        await real(batch)

    monkeypatch.setattr(store, "_insert_when_unlocked", held)


def test_a_loss_row_stored_after_its_port_stopped_is_the_only_one(c, monkeypatch) -> None:
    """stop() gives up waiting for it; it was queued already, so it still lands."""
    port, store = c.app.state.ports.get("b"), c.app.state.store

    async def feed() -> None:
        port._on_bytes(time.time(), b"in hand\n")
        while port._rx_lines:
            await asyncio.sleep(0)
        port._on_bytes(time.time(), b"PANIC\n")
        await c.app.state.ports.detach("b")
        assert c.app.state.ports.unrecorded_loss("b")["b"]
        while c.app.state.ports.unrecorded_loss("b")["b"]:
            await asyncio.sleep(0.02)
        await store.start_session("clean")
        await c.app.state.ports.attach("b", "sim://x", identify=False)

    with monkeypatch.context() as mp:
        mp.setattr(serial_link, "STOP_BURST_S", 0.1)
        _hold_commits(c, mp, 2.3)
        on_loop(c, feed(), timeout=20)
    on_loop(c, _bytes(c, b"hello\n"))
    rows = c.get("/lines", params={"chan": "sys", "port": "b", "match": "dropped"}).json()["lines"]
    assert len(rows) == 1, rows
    assert _status(c, "clean") == "pass"


def test_a_detach_stores_what_queued_behind_the_batch_in_hand(c, monkeypatch) -> None:
    port = c.app.state.ports.get("b")

    async def feed() -> None:
        port._on_bytes(time.time(), b"in hand\n")
        while port._rx_lines:
            await asyncio.sleep(0)
        port._on_bytes(time.time(), b"PANIC\n")
        await c.app.state.ports.detach("b")

    with monkeypatch.context() as mp:
        _hold_commits(c, mp, 0.05)      # well inside STOP_BURST_S
        on_loop(c, feed())
    kept = c.get("/lines", params={"port": "b", "match": "^(in hand|PANIC)$", "order": "asc"})
    assert [r["raw"] for r in kept.json()["lines"]] == ["in hand", "PANIC"]
    assert c.app.state.ports.rx_dropped("b") == {"b": 0}


def test_lines_stranded_by_a_detach_are_placed_after_those_being_stored(c, monkeypatch) -> None:
    port = c.app.state.ports.get("b")

    async def feed() -> None:
        port._on_bytes(time.time(), b"in hand\n")
        while port._rx_lines:
            await asyncio.sleep(0)
        port._on_bytes(time.time(), b"PANIC\n")
        await c.app.state.ports.detach("b")

    with monkeypatch.context() as mp:
        _hold_commits(c, mp, 1.5)      # past STOP_BURST_S
        on_loop(c, feed())
        time.sleep(0.2)
    (kept,) = c.get("/lines", params={"port": "b", "match": "^in hand$"}).json()["lines"]
    (row,) = c.get("/lines", params={"port": "b", "match": "stranded|not yet stored"}).json()[
        "lines"]
    span = store_mod._RX_SPAN_RE.search(row["raw"])
    assert int(span[2] or span[1]) == kept["id"], (row["raw"], kept["id"])
    assert _assert(c, last_ms=60_000, port="b", forbid=["PANIC"])["status"] == "incomplete"


def test_a_line_refused_while_the_port_stops_is_counted(c, monkeypatch) -> None:
    port, store = c.app.state.ports.get("b"), c.app.state.store

    async def feed() -> None:
        fut = asyncio.get_running_loop().create_future()
        with monkeypatch.context() as mp:
            mp.setattr(store, "submit_line_nowait", lambda **kw: fut)
            port._on_bytes(time.time(), b"PANIC\n")
            while port._rx_lines:
                await asyncio.sleep(0)
        asyncio.get_running_loop().call_later(0.2, fut.set_exception, StoreError("full"))
        await c.app.state.ports.detach("b")

    on_loop(c, feed())
    assert c.app.state.ports.rx_dropped("b") == {"b": 1}
    assert _assert(c, port="b", forbid=["PANIC"], allow_empty=True)["status"] == "incomplete"


def test_a_cut_line_is_announced_before_the_reconnect(c, monkeypatch) -> None:
    port = c.app.state.ports.get("b")

    async def feed() -> None:
        port._on_bytes(time.time(), b"one\npart")
        port._on_disconnect()                       # with "one" still being stored
        port._on_connect("/dev/x")
        port._on_bytes(time.time(), b"two\n")
        await _stored(port)

    on_loop(c, feed())
    lines = c.get("/lines", params={"chan": "sys", "port": "b"}).json()["lines"]
    rows = [r["raw"] for r in sorted(lines, key=lambda r: r["id"])][-2:]
    assert rows[0].startswith("port b disconnected (dropped a 4-byte partial line)"), rows
    assert rows[1] == "port b connected: /dev/x", rows


def test_a_stalled_overflow_gets_one_closing_row(c, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 40)
    monkeypatch.setattr(serial_link, "RX_BATCH_MAX", 5)
    port = c.app.state.ports.get("b")

    async def feed() -> None:
        for _ in range(12):                         # no await: the consumer takes nothing
            port._on_bytes(time.time(), b"".join(b"%d\n" % i for i in range(10)))
        await _stored(port)

    on_loop(c, feed())
    rows = c.get("/lines", params={"chan": "sys", "port": "b", "match": "more received"}).json()
    assert [r["raw"][:17] for r in rows["lines"]] == ["port b: dropped 7"], rows


def test_a_discarded_line_silent_since_before_the_session_is_outside_it(c) -> None:
    port = c.app.state.ports.get("b")
    on_loop(c, _bytes(c, LONG[:-1]))
    c.post("/sessions", json={"name": "during"})
    on_loop(c, _bytes(c, b"PANIC"))
    assert _status(c, "during", allow_empty=True) == "incomplete", "more of it arrived"
    c.post("/sessions", json={"name": "after"})

    async def cut() -> None:
        port._on_disconnect()                       # ends the line; none of it came in "after"
        await _stored(port)

    on_loop(c, cut())
    after = _assert(c, session="after", port="b", forbid=["PANIC"], allow_empty=True)
    assert len(after["gaps"]) == 1 and after["gaps"][0].startswith("port b disconnected at ")
    assert _status(c, "during", allow_empty=True) == "incomplete"


def test_a_line_discarded_on_another_port_is_not_a_live_gap(c, monkeypatch) -> None:
    on_loop(c, _bytes(c, LONG[:-1], alias="other"))
    body = _live(c, monkeypatch, b"PANIC", alias="other", port="b", forbid=["x"], allow_empty=True)
    assert body["status"] == "pass", body


async def test_the_highest_id_a_queued_row_can_get(tmp_path) -> None:
    store = await started_store(tmp_path / "q.db")
    try:
        assert store.max_queued_id() == store.max_id()
        real, seen = store._insert_when_unlocked, []

        async def insert(batch) -> None:
            seen.append((store.max_queued_id(), store._queue.qsize()))
            await real(batch)

        store._insert_when_unlocked = insert
        futs = [await store.submit_line(ts=time.time(), port="b", dir="rx", chan="debug",
                                        seq=None, raw=str(i)) for i in range(1200)]
        assert store.max_queued_id() == store.max_id() + 1200
        last = (await asyncio.gather(*futs))[-1]["id"]
        assert seen[0][1] > 0 and {n for n, _queued in seen} == {last}
    finally:
        await store.stop()


def test_a_live_window_opened_while_a_port_stops_counts_its_waiting_loss(c) -> None:
    ports = c.app.state.ports
    port = ports.get("b")

    async def check() -> None:
        port._rx_in += 1                            # a line ahead of it, not stored yet
        port._on_bytes(time.time(), LONG)
        ports._stopping["b"] = ports._ports.pop("b")
        try:
            assert ports.rx_dropped() == {"b": 1, "other": 0}
            assert ports.rx_dropped_before() == {"b": 0, "other": 0}
        finally:
            ports._ports["b"] = ports._stopping.pop("b")
            port._rx_out += 1

    on_loop(c, check())


def test_an_evicted_alias_keeps_the_losses_of_its_attached_port(c, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "CARRIED_MAX", 2)
    ports, store = c.app.state.ports, c.app.state.store

    async def churn() -> None:
        await ports.detach("b")
        await ports.attach("b", "sim://x", identify=False)
        for i in range(3):                          # pushes "b" out of the carried counters
            await ports.attach(f"p{i}", "sim://x", identify=False)
            await ports.detach(f"p{i}")

    on_loop(c, churn())

    async def refuse(**kw):
        raise StoreError("disk I/O error")

    with monkeypatch.context() as mp:
        mp.setattr(store, "add_line", refuse)
        on_loop(c, _bytes(c, LONG))
        on_loop(c, ports.detach("b"))
    assert ports.unrecorded_loss("b")["b"]
    on_loop(c, ports.attach("b", "sim://x", identify=False))
    on_loop(c, _bytes(c, b"hello\n"))
    assert _assert(c, port="b", forbid=["PANIC"])["status"] == "incomplete"


# -- /wait counts what the capture lost in `dropped` ---------------------------------------


def _wait(c: TestClient, monkeypatch, data: bytes, alias: str = "b", **body) -> dict:
    fed = on_subscribe(monkeypatch, lambda: _bytes(c, data, alias))
    r = c.post("/wait", json={"match": "NEVER", "timeout_ms": 300, **body})
    fed.result(5)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_wait_that_lost_received_lines_is_no_clean_timeout(c, monkeypatch) -> None:
    out = _wait(c, monkeypatch, b"hello\n" + LONG, port="b")
    assert (out["status"], out["dropped"]) == ("timeout", 1), out
    # Another port's loss is not in it, nor one on a channel only the host writes.
    assert _wait(c, monkeypatch, LONG, alias="other", port="b")["dropped"] == 0
    assert _wait(c, monkeypatch, LONG, alias="other")["dropped"] == 1
    assert _wait(c, monkeypatch, LONG, port="b", chan="cmd")["dropped"] == 0
    # The next window lost nothing.
    assert _wait(c, monkeypatch, b"hello\n", port="b")["dropped"] == 0


def test_a_wait_from_a_stored_line_counts_what_was_lost_since_it(c, monkeypatch) -> None:
    on_loop(c, _bytes(c, b"one\n"))
    since = c.get("/lines", params={"limit": 1}).json()["lines"][0]["id"]
    on_loop(c, _bytes(c, LONG + b"two\n"))
    later = c.get("/lines", params={"limit": 1}).json()["lines"][0]["id"]
    out = _wait(c, monkeypatch, b"hello\n", port="b", since_id=since)
    assert (out["status"], out["dropped"]) == ("timeout", 1), out
    assert _wait(c, monkeypatch, b"hello\n", port="b", since_id=later)["dropped"] == 0


def test_a_line_cut_off_by_a_disconnect_is_no_reason_to_doubt_a_wait(c, monkeypatch) -> None:
    port = c.app.state.ports.get("b")

    def cut(before: bytes = b""):
        async def feed() -> None:
            port._on_bytes(time.time(), before + b"half a li")
            port._on_disconnect()
            port._on_connect("sim://x")
            await _stored(port)
        return feed

    def wait(feed, **body) -> dict:
        fed = on_subscribe(monkeypatch, feed)
        out = c.post("/wait", json={"match": "NEVER", "timeout_ms": 300, "port": "b", **body})
        fed.result(5)
        return out.json()

    since = c.post("/marker", json={"text": "x"}).json()["line_id"]
    assert wait(cut())["dropped"] == 0
    # A line lost whole beside it still counts, live and from the stored lines.
    assert wait(cut(LONG))["dropped"] == 1
    out = wait(cut(), since_id=since)
    assert (out["status"], out["dropped"]) == ("timeout", 1), out
