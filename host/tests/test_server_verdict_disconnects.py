"""An /assert over a window in which a port was not open is `incomplete`, and `expect_reset`
accepts the one disconnect of a planned reset (SPEC 3.4)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import disconnects
from mcuscope.link import open_link
from mcuscope.store import DAEMON_START_ROW, DAEMON_STOP_ROW, StoreError
from tests.support import attach_quiet, mk_app, on_loop, on_subscribe, symlink_or_skip


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        attach_quiet(client, "b", "other")
        yield client


async def _settled(port) -> None:
    while port._rx_out < port._rx_in or port._bg_tasks:
        await asyncio.sleep(0.005)


async def _feed(c: TestClient, data: bytes, alias: str = "b") -> None:
    port = c.app.state.ports.get(alias)
    port._on_bytes(time.time(), data)
    await _settled(port)


async def _reset(c: TestClient, away: float = 0.02, *, before: bytes = b"", after: bytes = b"",
                 back: bool = True, alias: str = "b") -> None:
    """The link drops and returns, through the callbacks the reader thread posts."""
    port = c.app.state.ports.get(alias)
    if before:
        port._on_bytes(time.time(), before)
    port._on_disconnect()
    # Timed on the clock `seconds` is read from. On Windows the loop's own clock can
    # step by 16 ms and a timer fires up to a step early: a sleep(0.02) took 0.6 ms there.
    over = time.perf_counter() + away
    while time.perf_counter() < over:
        await asyncio.sleep(0.002)
    if back:
        port._on_connect("sim://x")
    if after:
        port._on_bytes(time.time(), after)
    await _settled(port)


def _assert(c: TestClient, **body) -> dict:
    r = c.post("/assert", json={"port": "b", "forbid": ["PANIC"], **body})
    assert r.status_code == 200, r.text
    return r.json()


def _live(c: TestClient, monkeypatch, coro_fn, timeout_ms: int | None = None, **body) -> dict:
    """An /assert with `coro_fn` run inside it. Without `timeout_ms` it ends when that is done,
    at a last line it expects, however slow the machine is."""
    async def feed() -> None:
        await coro_fn()
        if timeout_ms is None:
            await _feed(c, b"END\n")

    if timeout_ms is None:
        body["expect"] = [*body.get("expect", []), "END"]
    fed = on_subscribe(monkeypatch, feed)
    out = _assert(c, timeout_ms=timeout_ms or 20_000, **body)
    fed.result(5)
    return out


HINT = "--expect-reset on the CLI"


def test_a_live_disconnect_is_incomplete_and_names_the_option(c, monkeypatch) -> None:
    out = _live(c, monkeypatch, lambda: _reset(c, before=b"hello\n", after=b"ready\n"))
    assert out["status"] == "incomplete" and out["checked_lines"] == 3, out
    (gap,) = out["gaps"]
    assert out["reason"] == gap
    (d,) = out["disconnects"]
    # The length is the one measured, not a fixed 0.0 s: a busy machine can stall the reset.
    assert gap.startswith(f"port b was disconnected for {disconnects._secs(d['seconds'])} from ")
    assert HINT in gap
    # Above 0 and no more: asyncio's clock on Windows ticks every 15.6 ms before Python 3.13,
    # so a 20 ms sleep can end after less than 1 ms.
    assert d["port"] == "b" and d["expected"] is False and 0 < d["seconds"] < 5
    # Positive control: the next window saw no disconnect.
    out = _live(c, monkeypatch, lambda: _feed(c, b"hello\n"))
    assert (out["status"], out["gaps"], out["disconnects"]) == ("pass", [], [])


def test_a_window_from_a_down_row_stored_after_the_return_has_the_gap(c, monkeypatch) -> None:
    # The store stalls over a whole disconnect, so the port is back before its row has an id.
    port, store = c.app.state.ports.get("b"), c.app.state.store
    real = store._insert_when_unlocked

    async def feed() -> None:
        gate = asyncio.Event()

        async def insert(batch) -> None:
            await gate.wait()
            await real(batch)

        monkeypatch.setattr(store, "_insert_when_unlocked", insert)
        port._on_bytes(time.time(), b"one\ntwo\n")
        port._on_disconnect()
        await asyncio.sleep(0.02)
        port._on_connect("sim://x")
        gate.set()
        await _settled(port)

    on_loop(c, feed())
    row = port.ledger.downs[-1].row_id
    for live in ({}, {"timeout_ms": 50}):
        out = _assert(c, since_id=row, allow_empty=True, **live)
        assert out["status"] == "incomplete" and len(out["disconnects"]) == 1, (live, out)


def test_a_planned_reset_passes_and_is_still_reported(c, monkeypatch) -> None:
    out = _live(c, monkeypatch, lambda: _reset(c, before=b"hello\n", after=b"ready\n"),
                expect=["ready"], expect_reset=True)
    assert out["status"] == "pass" and out["gaps"] == [], out
    assert [d["expected"] for d in out["disconnects"]] == [True]
    # Asked for and not needed: a board behind a USB-serial adapter stays connected.
    out = _live(c, monkeypatch, lambda: _feed(c, b"ready\n"), expect_reset=True)
    assert out["status"] == "pass" and out["disconnects"] == [], out


def test_the_forbid_is_still_judged_on_both_sides_of_a_planned_reset(c, monkeypatch) -> None:
    for sides in ({"before": b"PANIC\n"}, {"after": b"PANIC\n"}):
        out = _live(c, monkeypatch, lambda sides=sides: _reset(c, **sides), expect_reset=True)
        assert out["status"] == "fail", (sides, out)


def test_the_line_a_planned_reset_cuts_off_is_part_of_it(c, monkeypatch) -> None:
    both = {"before": b"hello\nhalf a li", "after": b"ready\n"}
    c.post("/sessions", json={"name": "s"})
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    out = _live(c, monkeypatch, lambda: _reset(c, **both), expect_reset=True)
    assert out["status"] == "pass", out
    c.post("/sessions/stop", json={})
    for scope in ({"session": "s"}, {"since_id": mark}, {"since_id": mark, "timeout_ms": 50}):
        out = _assert(c, expect_reset=True, **scope)
        assert out["status"] == "pass", (scope, out)
        assert len(_assert(c, **scope)["gaps"]) == 2, scope


def test_a_loss_that_is_not_the_cut_line_still_counts(c, monkeypatch) -> None:
    long = b"x" * 5000 + b"\n"
    out = _live(c, monkeypatch, lambda: _reset(c, before=long + b"half", after=b"ready\n"),
                expect_reset=True)
    assert out["status"] == "incomplete" and "lost 1 received line " in out["reason"], out
    out = _assert(c, expect_reset=True)
    assert out["status"] == "incomplete" and "longer than" in out["reason"], out


def test_a_second_disconnect_is_not_the_planned_one(c, monkeypatch) -> None:
    async def twice() -> None:
        await _reset(c, after=b"boot\n")
        await _reset(c, after=b"ready\n")

    out = _live(c, monkeypatch, twice, expect_reset=True)
    assert out["status"] == "incomplete", out
    assert out["reason"].startswith("port b was disconnected 2 times in the window, for ")
    assert "expect_reset accepts one disconnect" in out["reason"]
    assert HINT not in _assert(c)["reason"], "the option would not help"
    assert _assert(c, expect_reset=True)["status"] == "incomplete"


def test_one_disconnect_on_each_of_two_ports_is_not_one_reset(c, monkeypatch) -> None:
    async def both() -> None:
        await _reset(c, after=b"ready\n")
        await _reset(c, after=b"ready\n", alias="other")

    out = _live(c, monkeypatch, both, port=None, expect_reset=True)
    assert out["status"] == "incomplete" and len(out["gaps"]) == 2, out
    # The named port had one.
    assert _assert(c, port="other", expect_reset=True)["status"] == "pass"


def test_a_board_that_does_not_come_back_is_incomplete(c, monkeypatch) -> None:
    began = time.monotonic()
    out = _live(c, monkeypatch, lambda: _reset(c, before=b"rebooting\n", back=False),
                expect=["rebooting"], expect_reset=True, timeout_ms=400)
    assert out["status"] == "incomplete" and "was not back when the window ended" in out["reason"]
    assert time.monotonic() - began >= 0.4, "every expect was met, but the reset was not over"
    assert _assert(c, expect_reset=True)["status"] == "incomplete"


def test_the_window_stays_open_until_the_planned_reset_is_over(c, monkeypatch) -> None:
    out = _live(c, monkeypatch, lambda: _reset(c, 0.3, before=b"rebooting\n"),
                expect=["rebooting"], expect_reset=True, timeout_ms=5000)
    assert out["status"] == "pass" and 290 <= out["elapsed_ms"] < 4000, out


def test_a_reset_past_the_limit_is_incomplete(c, monkeypatch) -> None:
    monkeypatch.setattr(disconnects, "RESET_LIMIT_S", 0.05)
    out = _live(c, monkeypatch, lambda: _reset(c, 0.2, before=b"bye\n", after=b"ready\n"),
                expect_reset=True)
    assert out["status"] == "incomplete" and "within 0.05 s" in out["reason"], out
    out = _assert(c, expect_reset=True)
    assert out["status"] == "incomplete", out


def test_a_port_already_down_is_not_the_planned_reset(c, monkeypatch) -> None:
    on_loop(c, _reset(c, back=False))

    async def back() -> None:
        port = c.app.state.ports.get("b")
        port._on_connect("sim://x")
        port._on_bytes(time.time(), b"ready\n")
        await _settled(port)

    out = _live(c, monkeypatch, back, expect_reset=True)
    assert out["status"] == "incomplete", out
    assert "was already disconnected when the window opened, until " in out["reason"], out


def test_a_named_port_down_throughout_never_passes(c) -> None:
    on_loop(c, _reset(c, back=False))
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    for scope in ({"timeout_ms": 50}, {"since_id": mark}, {"since_id": mark, "timeout_ms": 50}):
        out = _assert(c, allow_empty=True, **scope)
        assert out["status"] == "incomplete", (scope, out)
        assert out["gaps"] == ["port b was disconnected for the whole window"], (scope, out)
        # Without a name it is no part of the window: the other port is what is judged.
        assert _assert(c, port=None, allow_empty=True, **scope)["status"] == "pass", scope
    on_loop(c, _reset(c, back=False, alias="other"))
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    for scope in ({"timeout_ms": 50}, {"since_id": mark}):
        assert _assert(c, port=None, allow_empty=True, **scope)["status"] == "incomplete", scope


def test_what_a_disconnect_does_not_change(c, monkeypatch) -> None:
    out = _live(c, monkeypatch, lambda: _reset(c, before=b"hello\n"), forbid=[], expect=["hello"])
    assert out["status"] == "pass", "found, and nothing is forbidden"
    out = _live(c, monkeypatch, lambda: _reset(c, before=b"hello\n"), allow_dropped=True)
    assert out["status"] == "pass" and len(out["gaps"]) == 1, out
    out = _live(c, monkeypatch, lambda: _reset(c), chan="sys", forbid=["target reset"],
                timeout_ms=1000)
    assert out["status"] == "pass" and out["disconnects"] == [], "only the daemon writes those"
    out = _live(c, monkeypatch, lambda: _reset(c, alias="other", after=b"x\n"), allow_empty=True)
    assert out["status"] == "pass", "another port"
    out = _live(c, monkeypatch, lambda: _reset(c), expect_reset=True, timeout_ms=1000)
    assert out["status"] == "empty", "a planned reset does not stand in for a line"


def test_a_stored_window_reads_the_disconnect_from_its_rows(c) -> None:
    def session(name: str, coro) -> None:
        c.post("/sessions", json={"name": name})
        on_loop(c, coro)
        c.post("/sessions/stop", json={})

    session("calm", _feed(c, b"hello\n"))
    session("reset", _reset(c, before=b"hello\n", after=b"ready\n"))
    session("away", _reset(c, before=b"hello\n", back=False))
    session("return", _reset(c, after=b"ready\n"))
    session("clean", _feed(c, b"hello\n"))
    got = {s: _assert(c, session=s)["status"] for s in ("calm", "reset", "away", "return", "clean")}
    assert got == {"calm": "pass", "reset": "incomplete", "away": "incomplete",
                   "return": "incomplete", "clean": "pass"}
    planned = {s: _assert(c, session=s, expect_reset=True)["status"] for s in got}
    assert planned == {**got, "reset": "pass"}
    assert _assert(c, session="reset", port="other", allow_empty=True)["status"] == "pass"
    assert _assert(c, session="reset", port=None)["status"] == "incomplete"


@pytest.mark.parametrize("hold", [0.0, 0.3])
def test_a_reset_across_the_start_of_a_live_window_counts_once(c, monkeypatch, hold) -> None:
    """Down in the stored lines after N, back in the live ones; `hold`: with the rows of
    both still on their way when the window opens."""
    store = c.app.state.store
    real = store._insert_when_unlocked
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]

    async def held(batch) -> None:
        await asyncio.sleep(hold)
        await real(batch)

    async def down() -> None:
        c.app.state.ports.get("b")._on_disconnect()
        await asyncio.sleep(0 if hold else 0.05)

    async def back() -> None:
        port = c.app.state.ports.get("b")
        await asyncio.sleep(0.05)
        port._on_connect("sim://x")
        port._on_bytes(time.time(), b"ready\n")
        await _settled(port)

    monkeypatch.setattr(store, "_insert_when_unlocked", held)
    on_loop(c, down())
    out = _live(c, monkeypatch, back, since_id=mark, expect_reset=True)
    assert out["status"] == "pass" and len(out["disconnects"]) == 1, out
    # Without the cursor the reset began before the window.
    on_loop(c, down())
    out = _live(c, monkeypatch, back, expect_reset=True)
    assert out["status"] == "incomplete", out


def test_a_whole_reset_in_no_row_yet_is_not_missed(c, monkeypatch) -> None:
    store = c.app.state.store
    real = store.add_line, store.submit_line
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]

    async def refuse(**kw):
        raise StoreError("disk I/O error")

    with monkeypatch.context() as mp:
        mp.setattr(store, "add_line", refuse)
        mp.setattr(store, "submit_line", refuse)
        on_loop(c, _reset(c))
    assert (store.add_line, store.submit_line) == real
    on_loop(c, _feed(c, b"hello\n"))
    for scope in ({}, {"since_id": mark}, {"since_id": mark, "timeout_ms": 50},
                  {"last_ms": 60_000}):
        out = _assert(c, **scope)
        assert out["status"] == "incomplete" and len(out["disconnects"]) == 1, (scope, out)
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    on_loop(c, _feed(c, b"hello\n"))
    for scope in ({"since_id": mark}, {"since_id": mark, "timeout_ms": 50}):
        assert _assert(c, **scope)["status"] == "pass", scope


def test_a_reset_with_only_its_return_in_a_row_is_one(c, monkeypatch) -> None:
    store, port = c.app.state.store, c.app.state.ports.get("b")
    mark = _mark(c)

    async def refuse(**kw):
        raise StoreError("disk I/O error")

    async def back() -> None:
        port._on_connect("sim://x")
        await _settled(port)

    with monkeypatch.context() as mp:
        mp.setattr(store, "submit_line", refuse)
        on_loop(c, _reset(c, back=False))
    on_loop(c, back())
    on_loop(c, _feed(c, b"ready\n"))
    out = _assert(c, since_id=mark, expect_reset=True)
    assert out["status"] == "pass" and len(out["disconnects"]) == 1, out


@pytest.mark.parametrize("how", ["release", "reconnect", "detach"])
def test_a_port_closed_on_request_is_a_gap_too(c, monkeypatch, how) -> None:
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    on_loop(c, _feed(c, b"hello\n"))
    if how == "detach":
        assert c.delete("/ports/b").status_code == 200
    else:
        if how == "release":
            assert c.post("/ports/b/disconnect").status_code == 200
        assert c.post("/ports/b/reconnect").status_code == 200
        deadline = time.monotonic() + 5
        while not c.app.state.ports.get("b").connected:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        on_loop(c, _settled(c.app.state.ports.get("b")))
    out = _assert(c, since_id=mark)
    assert out["status"] == "incomplete" and len(out["disconnects"]) == 1, out
    assert _assert(c, since_id=mark, expect_reset=True)["status"] == (
        "incomplete" if how == "detach" else "pass")
    # And the capture from here on has no hole: a detached port is not one that is down.
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    assert _assert(c, since_id=mark, allow_empty=True)["status"] == "pass"


def _mark(c: TestClient) -> int:
    return c.post("/marker", json={"text": "x"}).json()["line_id"]


def test_a_dropped_send_is_refused_where_only_the_host_writes(c) -> None:
    port = c.app.state.ports.get("b")

    async def drop() -> None:
        while not port._pending:
            await asyncio.sleep(0.002)
        port._on_disconnect()

    fut = asyncio.run_coroutine_threadsafe(drop(), port._loop)
    r = c.post("/assert", json={"port": "b", "chan": "sys", "forbid": ["target reset"],
                                "send": "x", "timeout_ms": 2000})
    fut.result(5)
    assert r.status_code == 400 and "disconnected" in r.json()["error"], r.text


@pytest.mark.parametrize("lost", ["down", "up"])
def test_a_link_row_that_was_deleted(c, lost) -> None:
    """The port's own record stands in for it."""
    port = c.app.state.ports.get("b")

    async def back() -> None:
        port._on_connect("sim://x")
        await _settled(port)

    on_loop(c, _feed(c, b"hello\n"))
    on_loop(c, _reset(c, back=False))
    since = _mark(c)
    on_loop(c, back())
    after = _mark(c)
    on_loop(c, _feed(c, b"hello\n"))
    pattern = "disconnected" if lost == "down" else "connected: "
    (row,) = c.get("/lines", params={"chan": "sys", "port": "b", "match": f"^port b {pattern}",
                                     "limit": 1}).json()["lines"]
    c.post("/purge", json={"id_from": row["id"], "id_to": row["id"]})
    for live in ({}, {"timeout_ms": 50}):
        out = _assert(c, since_id=since, **live)
        assert out["status"] == "incomplete", (live, out)
        assert "already disconnected when the window opened, until" in out["reason"], out
        out = _assert(c, since_id=after, **live)
        assert out["status"] == "pass", (live, out)


def test_a_drop_whose_row_commits_during_the_search(c, monkeypatch) -> None:
    store, port = c.app.state.store, c.app.state.ports.get("b")
    on_loop(c, _feed(c, b"hello\n"))
    insert, query = store._insert_when_unlocked, store.query_lines_safe

    async def held(batch) -> None:
        await asyncio.sleep(0.2)
        await insert(batch)

    async def slow(**kw):
        out = await query(**kw)
        await asyncio.sleep(0.5)
        return out

    monkeypatch.setattr(store, "_insert_when_unlocked", held)
    monkeypatch.setattr(store, "query_lines_safe", slow)

    async def down() -> None:
        port._on_disconnect()

    on_loop(c, down())
    assert _assert(c, last_ms=60_000)["status"] == "incomplete"


def test_a_reader_that_outlived_its_port_does_not_put_the_next_one_down(c) -> None:
    ports, old = c.app.state.ports, c.app.state.ports.get("b")
    on_loop(c, ports.attach("b", "sim://x", identify=False))
    deadline = time.monotonic() + 5
    while not ports.get("b").connected:
        assert time.monotonic() < deadline
        time.sleep(0.01)

    async def late() -> None:
        old.connected = True        # its read was stuck, so nothing had said otherwise
        old._on_disconnect()

    on_loop(c, late())
    assert _assert(c, timeout_ms=50, allow_empty=True)["status"] == "pass"


def test_another_port_attached_again_part_way_is_no_gap(c, monkeypatch) -> None:
    ports = c.app.state.ports
    on_loop(c, ports.detach("other"))

    async def attach() -> None:
        await ports.attach("other", "sim://x", identify=False)
        await _feed(c, b"hello\n")

    out = _live(c, monkeypatch, attach, port=None)
    assert out["status"] == "pass", out


def test_a_line_from_before_the_window_does_not_make_the_port_up_in_it(c) -> None:
    on_loop(c, c.app.state.ports.detach("other"))
    on_loop(c, _feed(c, b"hello\n"))
    on_loop(c, _reset(c, back=False))
    time.sleep(0.3)
    for port in ("b", None):
        out = _assert(c, port=port, last_ms=200, allow_empty=True)
        assert out["status"] == "incomplete", (port, out)


async def _rows(store, *rows: tuple[float, str, str]) -> None:
    for ts, port, raw in rows:
        await store.add_line(ts=ts, port=port, dir="rx" if port and raw[0] != "p" else "-",
                             chan="sys" if raw.startswith("port") or not port else "debug",
                             seq=None, raw=raw)


@pytest.mark.parametrize("stopped", [True, False])
def test_a_daemon_restart_inside_the_window_is_a_gap(c, stopped) -> None:
    store, now = c.app.state.store, time.time() - 100
    c.post("/sessions", json={"name": "s"})
    rows = [(now, "old", "port old connected: /dev/x"), (now + 1, "old", "hello"),
            (now + 5, "", DAEMON_STOP_ROW), (now + 9, "", DAEMON_START_ROW),
            (now + 10, "old", "port old connected: /dev/x"), (now + 11, "old", "hello")]
    on_loop(c, _rows(store, *(r for r in rows if stopped or r[2] != DAEMON_STOP_ROW)))
    c.post("/sessions/stop", json={})
    out = _assert(c, session="s", port="old", expect_reset=True)
    assert out["status"] == "incomplete" and "the daemon was not running" in out["reason"], out
    assert out["disconnects"][0]["seconds"] == (pytest.approx(5) if stopped else None)
    # From its start on, the run is whole.
    (start,) = c.get("/lines", params={"match": f"^{DAEMON_START_ROW}$", "chan": "sys",
                                       "limit": 1}).json()["lines"][:1]
    assert _assert(c, since_id=start["id"], port="old")["status"] == "pass"
    # A window that opened while it was stopped.
    late = _assert(c, last_ms=93_000, port="old")
    assert late["status"] == "incomplete" and "the daemon was not running" in late["reason"], late


@pytest.mark.parametrize("quiet", [True, False])
def test_a_restart_after_the_older_rows_were_purged(c, quiet) -> None:
    """The row that said the port was open is gone, and its record with the old daemon."""
    store, now = c.app.state.store, time.time() - 100
    on_loop(c, _rows(store, (now, "old", "port old connected: /dev/x"), (now + 1, "old", "hello")))
    c.post("/purge", json={"all": True})
    c.post("/sessions", json={"name": "s"})
    on_loop(c, _rows(store, *([] if quiet else [(now + 2, "old", "hello")]),
                     (now + 5, "", DAEMON_START_ROW),
                     (now + 6, "old", "port old connected: /dev/x"), (now + 7, "old", "hello")))
    c.post("/sessions/stop", json={})
    for port in ("old", None):
        out = _assert(c, session="s", port=port)
        assert out["status"] == "incomplete", (port, out)
        assert "the daemon was not running" in out["reason"], out


def test_a_first_attach_after_a_restart_is_no_gap(c) -> None:
    now = time.time() - 100
    on_loop(c, _rows(c.app.state.store, (now, "", DAEMON_STOP_ROW), (now + 1, "", DAEMON_START_ROW),
                     (now + 6, "new", "port new connected: /dev/x"), (now + 7, "new", "hello")))
    assert _assert(c, port="new")["status"] == "pass"


def test_a_port_whose_connect_row_was_purged_counts_as_up(c) -> None:
    on_loop(c, _feed(c, b"hello\n"))
    c.post("/purge", json={"all": True})
    on_loop(c, _reset(c, back=False, alias="other"))
    since = _mark(c)
    on_loop(c, _feed(c, b"hello\n"))
    assert _assert(c, port=None, since_id=since)["status"] == "pass"
    assert _assert(c, port="other", since_id=since)["status"] == "incomplete"


def test_a_daemon_stop_during_the_disconnect_is_not_a_planned_reset(c) -> None:
    now = time.time() - 100
    on_loop(c, _rows(c.app.state.store, (now, "old", "port old connected: /dev/x"),
                     (now + 1, "old", "hello"), (now + 2, "old", "port old disconnected"),
                     (now + 3, "", DAEMON_STOP_ROW), (now + 4, "", DAEMON_START_ROW),
                     (now + 5, "old", "port old connected: /dev/x"), (now + 6, "old", "hello")))
    out = _assert(c, port="old", expect_reset=True)
    assert out["status"] == "incomplete" and "the daemon was not running" in out["reason"], out


def test_a_port_detached_before_the_daemon_stopped_is_not_blamed_on_the_stop(c) -> None:
    now = time.time() - 100
    on_loop(c, _rows(c.app.state.store, (now, "old", "port old connected: /dev/x"),
                     (now + 1, "old", "hello"), (now + 2, "old", "port old detached"),
                     (now + 3, "", DAEMON_STOP_ROW), (now + 4, "", DAEMON_START_ROW)))
    out = _assert(c, port="old", expect_reset=True)
    assert out["status"] == "incomplete" and "was not back" in out["reason"], out
    assert "the daemon was not running" not in out["reason"], out


def test_a_restart_and_a_port_not_open_yet_are_one_gap(c) -> None:
    store, ports, now = c.app.state.store, c.app.state.ports, time.time() - 100
    mark = _mark(c)
    on_loop(c, _rows(store, (now, "new", "port new connected: /dev/x"), (now + 1, "new", "hello"),
                     (now + 5, "", DAEMON_STOP_ROW), (now + 9, "", DAEMON_START_ROW)))
    on_loop(c, ports.attach("new", "sim://x", identify=False, held=True))
    for live in ({}, {"timeout_ms": 50}):
        out = _assert(c, since_id=mark, port="new", **live)
        assert out["status"] == "incomplete" and len(out["disconnects"]) == 1, (live, out)


def test_a_window_floor_between_the_drop_and_the_return(c) -> None:
    now = time.time()
    on_loop(c, _rows(c.app.state.store, (now - 60, "old", "port old connected: /dev/x"),
                     (now - 50, "old", "port old disconnected"),
                     (now - 5, "old", "port old connected: /dev/x"), (now - 4, "old", "hello")))
    assert "already disconnected" in _assert(c, last_ms=20_000, port="old")["reason"]
    assert _assert(c, last_ms=4_500, port="old")["status"] == "pass"
    assert "for 45.0 s from" in _assert(c, last_ms=58_000, port="old")["reason"]


def test_a_command_cut_off_by_the_reset_it_asked_for(c) -> None:
    """The board drops its own USB before the OK is out."""
    port = c.app.state.ports.get("b")

    async def reset_on_command() -> None:
        while not port._pending:
            await asyncio.sleep(0.002)
        await _reset(c, after=b"ready\n")

    def run(**body) -> dict:
        fut = asyncio.run_coroutine_threadsafe(reset_on_command(), port._loop)
        out = _assert(c, send="reboot", expect=["ready"], timeout_ms=3000, **body)
        fut.result(5)
        return out

    out = run(expect_reset=True)
    assert out["status"] == "pass" and out["cmd_result"] == {"status": "disconnected"}, out
    out = run()
    assert out["status"] == "incomplete" and HINT in out["reason"], out


@pytest.mark.skipif(sys.platform == "win32", reason="a pty stands in for the device node")
def test_a_device_node_that_vanishes_and_returns(tmp_path, monkeypatch) -> None:
    """The real reader on a real tty whose node goes away, as native USB does at a reset."""
    import pty
    import tty

    node = tmp_path / "ttyACM0"
    ends: list[int] = []

    def plug() -> int:
        master, slave = pty.openpty()
        tty.setraw(slave)
        symlink_or_skip(node, os.ttyname(slave))
        ends[:] = [master, slave]
        return master

    def unplug() -> None:
        node.unlink()
        for fd in ends:
            os.close(fd)
        ends.clear()

    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as c:
        ports = c.app.state.ports
        ports._open_link_fn = open_link
        master = plug()
        on_loop(c, ports.attach("b", str(node), identify=False))

        def wait(connected: bool) -> None:
            deadline = time.monotonic() + 10
            while ports.get("b").connected is not connected:
                assert time.monotonic() < deadline, f"connected never became {connected}"
                time.sleep(0.005)

        def board(resets: int, back: bool) -> None:
            nonlocal master
            os.write(master, b"rebooting\nhalf a li")
            for i in range(resets):
                time.sleep(0.05)
                unplug()
                wait(False)
                if i < resets - 1 or back:
                    time.sleep(0.3)
                    master = plug()
                    wait(True)
                    os.write(master, b"ready %d\n" % (i + 1))

        def run(resets: int, back: bool = True, **body) -> dict:
            wait(True)
            fed = on_subscribe(monkeypatch, lambda: board(resets, back), thread=True)
            out = _assert(c, timeout_ms=4000, expect=[f"ready {resets}"], **body)
            fed.result(15)
            return out

        try:
            assert run(1, expect_reset=True)["status"] == "pass"
            out = run(1)
            assert out["status"] == "incomplete" and HINT in out["reason"], out
            assert 0.25 < out["disconnects"][0]["seconds"] < 3, out
            out = run(2, expect_reset=True)
            assert out["status"] == "incomplete" and "2 times" in out["reason"], out
            out = run(1, back=False, expect_reset=True)
            assert out["status"] == "incomplete" and "was not back" in out["reason"], out
        finally:
            for fd in ends:
                with contextlib.suppress(OSError):
                    os.close(fd)


# -- across features --------------------------------------------------------------------------


async def _open_held(c: TestClient, port) -> None:
    """A port attached held opens and sends a line. It has no consumer to feed."""
    port._on_connect("sim://x")
    await _settled(port)
    await _rows(c.app.state.store, (time.time(), port.alias, "hello"))


@pytest.mark.parametrize("scope", ["since_id", "session", "last_ms"])
def test_a_port_still_released_after_a_restart_is_a_gap_in_a_later_window(c, scope) -> None:
    """The restart brings a released port back unopened. A stored window that opened after that
    passed over it, where the live one said it was away."""
    ports = c.app.state.ports
    on_loop(c, _rows(c.app.state.store, (time.time(), "", DAEMON_START_ROW)))
    lent = on_loop(c, ports.attach("lent", "sim://x", identify=False, held=True))
    on_loop(c, _settled(lent))
    c.post("/sessions", json={"name": "s"})
    window = {"since_id": {"since_id": _mark(c)}, "session": {"session": "s"},
              "last_ms": {"last_ms": 200}}[scope]
    if scope == "last_ms":
        time.sleep(0.3)
    out = _assert(c, port="lent", allow_empty=True, **window)
    assert out["status"] == "incomplete" and len(out["disconnects"]) == 1, out
    assert "for the whole window" in out["reason"]
    if scope == "last_ms":
        return
    # Nobody asked for it by name: the other ports are what is judged.
    on_loop(c, _feed(c, b"hello\n"))
    assert _assert(c, port=None, **window)["status"] == "pass"
    on_loop(c, _open_held(c, lent))
    out = _assert(c, port="lent", **window)
    assert "already disconnected when the window opened" in out["reason"], out


def test_a_port_attached_inside_the_window_is_no_gap(c) -> None:
    since = _mark(c)
    on_loop(c, c.app.state.ports.attach("new", "sim://x", identify=False, held=True))
    assert _assert(c, port="new", since_id=since, allow_empty=True)["status"] == "pass"


def test_a_port_detached_and_attached_again_before_the_window_is_a_gap(c) -> None:
    """The re-attach goes on with the detach's record, which said "not attached" for good."""
    ports = c.app.state.ports

    def attach():
        return on_loop(c, ports.attach("new", "sim://x", identify=False, held=True))

    attach()
    on_loop(c, ports.detach("new"))
    away = _mark(c)
    on_loop(c, _settled(attach()))
    back = _mark(c)
    for since, want in ((away, "pass"), (back, "incomplete")):   # attached in it: not a hole
        assert _assert(c, port="new", since_id=since, allow_empty=True)["status"] == want
    live = _assert(c, port="new", since_id=back, allow_empty=True, timeout_ms=50)
    assert live["status"] == "incomplete" and len(live["disconnects"]) == 1, live
    on_loop(c, ports.detach("new"))
    gone = _mark(c)
    on_loop(c, _settled(attach()))
    # Each window by what the port was as it began, whatever became of it since.
    for since, want in ((away, "pass"), (back, "incomplete"), (gone, "pass")):
        assert _assert(c, port="new", since_id=since, allow_empty=True)["status"] == want, since


def test_a_port_down_before_a_restart_is_one_disconnect_live_and_stored(c) -> None:
    store, ports, now = c.app.state.store, c.app.state.ports, time.time() - 100
    on_loop(c, _rows(store, (now, "new", "port new connected: /dev/x"), (now + 1, "new", "hello"),
                     (now + 2, "new", "port new disconnected")))
    mark = _mark(c)
    on_loop(c, _rows(store, (now + 5, "", DAEMON_STOP_ROW), (now + 9, "", DAEMON_START_ROW)))
    port = on_loop(c, ports.attach("new", "sim://x", identify=False, held=True))
    windows = ({}, {"timeout_ms": 50})
    for live in windows:
        out = _assert(c, since_id=mark, port="new", **live)
        assert out["status"] == "incomplete" and len(out["disconnects"]) == 1, (live, out)
    on_loop(c, _open_held(c, port))
    for live in windows:
        (d,) = _assert(c, since_id=mark, port="new", **live)["disconnects"]
        assert d["end_ts"] is not None and d["seconds"] is None, (live, d)


def test_a_disconnect_from_before_a_purge_is_no_gap_of_the_whole_capture(c) -> None:
    on_loop(c, _reset(c, before=b"hello\n", after=b"ready\n"))
    since = _mark(c)
    assert _assert(c)["status"] == "incomplete"
    c.post("/purge", json={"all": True})
    assert _assert(c, allow_empty=True)["status"] == "pass", "an empty capture too"
    on_loop(c, _feed(c, b"hello\n"))
    assert _assert(c)["status"] == "pass"
    assert _assert(c, since_id=0, timeout_ms=50)["status"] == "pass", "nor of the live one"
    on_loop(c, _reset(c, after=b"ready\n"))
    assert len(_assert(c)["disconnects"]) == 1, "and one since the purge still is"
    assert len(_assert(c, since_id=since)["disconnects"]) == 1
