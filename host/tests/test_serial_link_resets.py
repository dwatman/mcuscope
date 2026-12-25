"""A target reset seen in its own ticks (SPEC 3.2 "Resets"): one sys row and one count per
reset, none for a counter wrap, and what /assert and the CLI say of it."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import serial_link
from mcuscope.serial_link import PortManager, tick_went_back
from tests.support import attach_quiet, mk_app, on_loop, on_subscribe, until
from tests.test_cli_verdict_outcomes import UP, _answer, run_mcu_canned
from tests.test_serial_link_rx_ingest import _ingest, _port, _rows


@pytest.fixture
async def port(tmp_path):
    store, p = await _port(tmp_path)
    yield p
    await store.stop()


def _resets(port) -> list[str]:
    return [r for r in _rows(port._store, "sys") if "tick went back" in r]


@pytest.mark.parametrize(("prev", "tick", "elapsed_s", "back"), [
    (27803, 611, 0.5, True),
    (27803, 27703, 0.01, False),             # 100 ms: lines printed out of order
    (27803, 27702, 0.01, True),
    (65530, 4, 0.01, False),                 # a 16-bit counter wrapped
    (65000, 200, 0.736, False),
    (2**32 - 20, 80, 0.1, False),            # and a 32-bit one
    (2**32 - 20_000, 5, 0.1, True),          # which had 20 s to go
    (60_000, 14_464, 86.0, False),           # 16 bits, wrapped during a silence
    (50_000, 300, 20.0, True),               # up 50 s, flashed for 20 s: a wrap would read 4464
    (70_000, 5, 1.0, True),                  # past 16 bits, so not a 16-bit counter
    (5000, 611, 600.0, True),                # ten quiet minutes: a wrap would read 15320
    (5000, 611, 3600.0, True),               # an hour: any tick would fit a wrap, so none does
    (27803, 611, -5.0, True),                # the host's clock stepped back
])
def test_a_reset_is_told_from_a_wrap(prev, tick, elapsed_s, back) -> None:
    assert tick_went_back(prev, tick, elapsed_s) is back


async def test_one_reset_is_one_row_whatever_lines_show_it(port) -> None:
    await _ingest(port, b"!pd 0 a:u1\n")
    before = b"!p 27800 v=1\n!ps 0 6C9A 01\n!can 27803 - 100 01\n!m @27804 up\n"
    after = b"!p 611 v=1\n!ps 0 264 01\n!can 613 - 100 01\n!m @614 up\n"
    await _ingest(port, before)
    assert _resets(port) == [] and port.resets == 0
    await _ingest(port, after)
    assert _resets(port) == ["port board: tick went back 27800 -> 611 (target reset?)"]
    assert port.status()["resets"] == 1


@pytest.mark.parametrize("lines", [
    ("!p 27800 v=1", "!p 611 v=1"),
    ("!can 27800 - 100 01", "!can 611 - 100 01"),
    ("!can2 27800 - 100 01", "!can2 611 - 100 01"),
    ("!m @27800 up", "!m @611 up"),
])
async def test_each_ticked_line_type_shows_it_alone(port, lines) -> None:
    await _ingest(port, "\n".join(lines).encode() + b"\n")
    assert port.resets == len(_resets(port)) == 1


async def test_interleaved_can_ticks_and_a_wrap_are_no_reset(port) -> None:
    """`!can` ticks are stamped at reception and printed behind newer `!p` ones."""
    await _ingest(port, b"!p 5000 v=1\n!can 4100 - 100 01\n!p 5100 v=1\n!can 4200 - 100 01\n")
    await _ingest(port, b"!p 65500 v=1\n!can 65490 - 100 01\n!p 20 v=1\n!can 12 - 100 01\n")
    await _ingest(port, b"!m no tick\n!m @50 a\n!m no tick\n")
    assert port.resets == 0 and _resets(port) == []


async def test_a_boot_loop_gets_a_row_a_second_and_a_full_count(port, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RESET_ROW_GAP_S", 60.0)   # a slow runner stays inside it
    for _ in range(4):
        await _ingest(port, b"!p 900 v=1\n!p 1 v=1\n")
    assert port.resets == 4 and len(_resets(port)) == 1
    # The other three share the row at the end of that second, with no later reset to carry it.
    assert port._reset_timer is not None
    port._say_resets()
    await asyncio.gather(*list(port._bg_tasks))
    assert _resets(port)[-1].endswith("900 -> 1 (target reset?); 2 more since the last such row")
    assert port._store.tick_resets(port="board") == port.resets == 4
    assert port._reset_timer is None and port.resets_pending == 0


async def test_a_reset_leaves_pending_as_its_row_commits(port, monkeypatch) -> None:
    """The task awaiting the row runs after the commit: a window opening in between had the
    row in its stored half and the same reset in its live one."""
    seen = []
    broadcast = port._store._broadcast_batch     # called straight after the commit

    def at_commit(rows) -> None:
        if any("tick went back" in r["raw"] for r in rows):
            seen.append((port._store.tick_resets(port="board"), port.resets_pending))
        broadcast(rows)

    monkeypatch.setattr(port._store, "_broadcast_batch", at_commit)
    await _ingest(port, b"!p 900 v=1\n!p 1 v=1\n")
    assert seen == [(1, 0)] and port._reset_rows == []


async def test_the_held_back_row_is_written_by_itself(port, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RESET_ROW_GAP_S", 0.05)
    await _ingest(port, b"!p 900 v=1\n!p 1 v=1\n!p 900 v=1\n!p 1 v=1\n")
    # That it is held back at all is the boot loop test's: a slow runner can use up this gap
    # before the ingest returns.
    await until(lambda: len(_resets(port)) == 2)


class _SlowReader:
    """A reader thread that takes a while to leave, as one blocked on a socket does."""

    def join(self, _timeout: float) -> None:
        time.sleep(0.3)

    def is_alive(self) -> bool:
        return False


async def test_a_held_back_row_due_while_the_port_stops_is_written(port, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RESET_ROW_GAP_S", 0.1)
    await _ingest(port, b"!p 900 v=1\n!p 1 v=1\n!p 900 v=1\n!p 1 v=1\n")
    port._thread = _SlowReader()
    await port.stop("detach")
    assert port._store.tick_resets(port="board") == port.resets == 2
    assert port.resets_pending == 0


async def test_a_reset_in_the_last_burst_of_a_stopping_port_is_written(port) -> None:
    await _ingest(port, b"!p 900 v=1\n")
    port._thread = _SlowReader()
    port._consumer_task = asyncio.create_task(port._consume())
    stopping = asyncio.create_task(port.stop("detach"))
    await until(port._stop.is_set)
    port._on_bytes(time.time(), b"!p 1 v=1\n")
    await stopping
    assert port._store.tick_resets(port="board") == port.resets == 1


async def test_streams_with_buffered_samples_are_no_reset(port) -> None:
    """One stream live, one 200 ms behind it: every switch between them steps back."""
    await _ingest(port, b"!pd 0 a:u1\n!pd 1 b:u1\n")
    for t in range(1000, 2000, 100):
        await _ingest(port, f"!ps 0 {t:X} 01\n!ps 1 {t - 200:X} 01\n".encode())
    assert port.resets == 0
    await _ingest(port, b"!ps 0 5 01\n!ps 1 1 01\n")
    assert port.resets == 1


async def test_a_release_and_reconnect_keep_the_clock_and_another_board_does_not(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(serial_link, "RESET_ROW_GAP_S", 60.0)
    store, _ = await _port(tmp_path)
    mgr = PortManager(store, asyncio.get_running_loop())
    try:
        port = await mgr.attach("a", "sim://none", identify=False, held=True)
        await _ingest(port, b"!p 27800 v=1\n")
        port = await mgr.attach("a", "sim://none", identify=False, held=True)   # as reconnect does
        await _ingest(port, b"!p 611 v=1\n")
        assert port.resets == 1 and mgr.resets() == mgr.resets("a") == 1
        port = await mgr.attach("a", "sim://other", identify=False, held=True)
        await _ingest(port, b"!p 5 v=1\n")
        assert port.resets == 1, "another board's clock is not this one's"
        await _ingest(port, b"!p 900 v=1\n!p 1 v=1\n!p 900 v=1\n!p 1 v=1\n")
        await mgr.detach("a")                       # the row held back is written now
        assert store.tick_resets(port="a") == mgr.resets("a") == 3
        assert mgr.resets_before("a") == 3 and mgr.resets("b") == 0
    finally:
        await mgr.stop_all()
        await store.stop()


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        for alias in ("b", "other"):
            attach_quiet(client, alias)
        yield client


async def _feed(c: TestClient, data: bytes, alias: str = "b") -> None:
    port = c.app.state.ports.get(alias)
    for line in data.splitlines():
        await port._store_rx_line(time.time(), line.decode())
    await asyncio.gather(*list(port._bg_tasks))


RESET = b"!p 27800 v=1\n!p 611 v=1\n"


def _assert(c: TestClient, **body) -> dict:
    r = c.post("/assert", json={"forbid": ["PANIC"], **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_an_assert_reports_resets_and_keeps_its_verdict(c, monkeypatch) -> None:
    c.post("/sessions", json={"name": "calm"})
    on_loop(c, _feed(c, b"!p 27000 v=1\n"))
    c.post("/sessions", json={"name": "run"})
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    on_loop(c, _feed(c, RESET))
    c.post("/sessions/stop", json={})
    for scope in ({}, {"port": "b"}, {"session": "run"}, {"last_ms": 60_000}, {"since_id": mark}):
        out = _assert(c, **scope)
        assert (out["status"], out["resets"]) == ("pass", 1), (scope, out)
    assert _assert(c, session="calm")["resets"] == 0
    assert _assert(c, port="other", allow_empty=True)["resets"] == 0

    monkeypatch.setattr(serial_link, "RESET_ROW_GAP_S", 0.0)
    fed = on_subscribe(monkeypatch, lambda: _feed(c, RESET))
    out = _assert(c, port="b", since_id=mark, timeout_ms=300)
    fed.result(5)
    assert (out["status"], out["resets"]) == ("pass", 2), out      # one stored, one live
    assert _assert(c, port="b", timeout_ms=50, allow_empty=True)["resets"] == 0


def test_a_reset_whose_row_is_not_stored_yet_counts_in_a_live_window(c, monkeypatch) -> None:
    """Counted as its line arrives, a commit ahead of its row: a window opening between held
    the line and not the reset."""
    monkeypatch.setattr(serial_link, "RESET_ROW_GAP_S", 60.0)
    on_loop(c, _feed(c, RESET))
    mark = c.post("/marker", json={"text": "x"}).json()["line_id"]
    on_loop(c, _feed(c, RESET))                     # inside the same second: no row yet
    assert _assert(c, port="b", timeout_ms=50, allow_empty=True)["resets"] == 1
    assert _assert(c, port="b", since_id=mark, timeout_ms=50)["resets"] == 1


def _verdict(status: str, resets: int) -> dict:
    return {"status": status, "reason": None, "expect": [], "forbid": [], "checked_lines": 3,
            "elapsed_ms": 1.0, "dropped": 0, "gaps": [], "resets": resets, "cmd_result": None}


@pytest.mark.parametrize(("status", "resets", "rc", "noted"), [
    ("pass", 2, 0, True), ("pass", 0, 0, False), ("fail", 1, 1, False),
])
def test_a_text_pass_notes_the_resets(monkeypatch, capsys, status, resets, rc, noted) -> None:
    got, out, _ = run_mcu_canned(monkeypatch, capsys, _answer(_verdict(status, resets), [UP]),
                                 "assert", "--forbid", "x")
    assert got == rc and ("note: the board's tick went back 2 times" in out) is noted, out


def test_the_port_lines_show_the_count(monkeypatch, capsys) -> None:
    ports = [{"alias": "b", "device": "x", "baud": 1, "connected": True, "lines_rx": 1,
              "lines_tx": 0, "resets": 2}]
    _, out, _ = run_mcu_canned(monkeypatch, capsys, _answer({}, ports), "ports")
    assert "resets=2" in out
