"""The sys rows for event lines that do not decode, and a monitor newer than the host."""

from __future__ import annotations

import pytest

from mcuscope import serial_link
from tests.test_serial_link_rx_ingest import _ingest, _port, _rows


@pytest.fixture
async def port(tmp_path):
    store, p = await _port(tmp_path)
    p._connected_at = -1000.0            # long connected: past the `!ps` grace
    yield p
    await store.stop()


def _notices(port) -> list[str]:
    return [r for r in _rows(port._store, "sys")]


@pytest.mark.parametrize(("line", "why"), [
    ("!p 1 temp=21.5C", '!p not plotted: bad value "21.5C" for temp'),
    ("!p temp=21.5", '!p not plotted: bad tick "temp=21.5"'),
    ("!p 1 temp = 21.5", '!p not plotted: "temp" is not name=value'),
    ("!p 1 motor-temp=3", '!p not plotted: bad name "motor-temp"'),
    ("!p 1 v=1 v=2", '!p not plotted: name "v" given twice'),
    ("!p 1", "!p not plotted: no name=value after the tick"),
    ("!p", "!p not plotted: no tick"),
    ("!pd 0 a:q9", '!pd not plotted: bad channel "a:q9"'),
    ("!pd x a:u1", '!pd not plotted: bad stream id "x"'),
    ("!ps 3 10 00", '!ps not plotted: no valid !pd seen for stream "3"'),
    ("!p 1 a=" + "9" * 60 + "x", '!p not plotted: bad value "' + "9" * 40 + '..." for a'),
    ("!can 56131 100 - 2 0433", '!can decode failure: 5 fields, expected 4 (tick flags id data)'),
    ("!can 1 - 800 00", '!can decode failure: id "800" does not fit 11 bits'),
    ("!can 1 - 100 0", '!can decode failure: bad data "0"'),
])
async def test_the_row_names_the_token(port, line, why) -> None:
    await _ingest(port, line.encode() + b"\n")
    assert _notices(port) == [f"port board: {why}"]
    assert _rows(port._store, "event") == [line]            # still stored
    is_can = line.startswith("!can")
    assert port.status()["plot_undecodable"] == (0 if is_can else 1)
    assert port.status()["can_undecodable"] == (1 if is_can else 0)


async def test_a_sample_that_disagrees_with_its_definition(port) -> None:
    await _ingest(port, b"!pd 0 a:s2 b:u1\n!ps 0 10 0001\n")
    assert _notices(port) == [
        "port board: !ps not plotted: stream 0 has 1 values, its !pd declares 2"]
    port._plot_bad_at.clear()
    await _ingest(port, b"!ps 0 10 001,02\n")
    assert _notices(port)[-1] == (
        'port board: !ps not plotted: bad value "001" for a (s2: 4 hex digits)')


async def test_one_row_per_type_and_quiet_spell_beside_lines_that_decode(
    port, monkeypatch
) -> None:
    """A good `!p` does not end the episode: firmware printing one good and one bad line in
    turn would get a row per bad line."""
    for i in range(5):
        await _ingest(port, f"!p {i} ok=1\n!p {i} t=1C\n".encode())
    assert len(_notices(port)) == 1 and port.plot_undecodable == 5
    await _ingest(port, b"!pd 0 a:q9\n")                    # another type is its own row
    assert len(_notices(port)) == 2
    monkeypatch.setattr(serial_link, "PLOT_BAD_QUIET_S", 0.0)
    await _ingest(port, b"!p 9 t=1C\n")
    assert len(_notices(port)) == 3


async def test_a_sample_ahead_of_its_definition_is_expected_after_a_connect(port) -> None:
    port._on_connect("/dev/x")
    await _ingest(port, b"!ps 0 10 00\n")
    assert port.plot_undecodable == 0
    await _ingest(port, b"!p 1 t=1C\n")                     # the grace is for that case alone
    assert port.plot_undecodable == 1
    assert [r for r in _notices(port) if "not plotted" in r] == [
        'port board: !p not plotted: bad value "1C" for t']


@pytest.mark.parametrize(("version", "newer"), [("1", False), ("2", True), ("x", False)])
async def test_a_monitor_newer_than_the_host_is_announced(port, monkeypatch, version, newer):
    async def answer(cmd, timeout_ms, eol=None):
        return {"status": "ok", "data": f"monitor {version} newboard"}

    monkeypatch.setattr(port, "send_command", answer)
    await port._identify()
    await _ingest(port, b"x\n")                             # settles the sys rows
    rows = _notices(port)
    assert port.target == "newboard"
    assert rows[0] == f"port board target: monitor {version} newboard"
    assert rows[1:] == ([
        "port board: the monitor speaks protocol 2, newer than this MCUscope knows (1); some "
        "of its lines may not decode, so upgrade MCUscope"] if newer else [])
