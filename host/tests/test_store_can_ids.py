"""One row per CAN id: the store's grouping and period, and `GET /can/ids` (SPEC 3.4)."""

from __future__ import annotations

import asyncio

import pytest

from mcuscope import store as store_mod
from mcuscope.store import _tick_period
from tests.support import on_loop

T0 = 1_700_000_000.0        # a fixed epoch, so a bound is never "now" by accident


async def _add(store, t: float, can_id: int, *, port: str = "a", bus: int = 1, ext: bool = False,
           data: bytes = b"\xaa", rtr: bool = False) -> dict:
    """A frame stored at T0 + t, its board tick the same instant in ms."""
    return await store.add_line(
        ts=T0 + t, port=port, dir="rx", chan="event", seq=None, raw="!can",
        can={"tick_ms": int(t * 1000), "bus": bus, "can_id": can_id, "ext": ext, "rtr": rtr,
             "dlc": len(data), "data": data},
    )


def _frame(client, t: float, can_id: int, **kw) -> dict:
    return on_loop(client, _add(client.app.state.store, t, can_id, **kw))


def _ids(client, **params) -> list[dict]:
    r = client.get("/can/ids", params=params)
    assert r.status_code == 200, r.text
    return r.json()["ids"]


@pytest.mark.parametrize(("ticks", "period"), [
    ([], None),
    ([5], None),
    ([300, 200, 100], 100.0),
    ([1000, 900, 300, 200, 100], 100.0),    # one long silence does not move it
    ([40, 10, 0], 20.0),                    # an even count: the mean of the middle two
    ([50, 0, 200, 100], 75.0),              # the board restarted between 200 and 0
    ([200, None, 100], None),
    ([100, 200], None),
])
def test_the_period_is_the_median_tick_gap(ticks, period) -> None:
    assert _tick_period(ticks) == period


def test_an_id_seen_every_40_s_is_listed_with_its_newest_frame(client) -> None:
    for i in range(4):
        last = _frame(client, i * 40, 0x7F0, data=bytes([i, 0xBE]))
    for i in range(30):
        _frame(client, 120 + i * 0.1, 0x100)
    rows = _ids(client)
    assert [r["can_id"] for r in rows] == [0x100, 0x7F0], "most recently seen first"
    assert rows[1] == {
        "port": "a", "bus": 1, "can_id": 0x7F0, "ext": False, "count": 4,
        "period_ms": 40000.0, "last_id": last["id"], "last_ts": T0 + 120, "rtr": False,
        "dlc": 2, "data_hex": "03BE",
    }
    assert rows[0]["count"] == 30 and rows[0]["period_ms"] == 100.0


def test_gap_ms_adds_the_longest_gap_and_the_count_over_it(client) -> None:
    for t in (0, 0.1, 0.2, 0.7, 0.8, 1.1, 1.2):          # gaps of 500 and 300 ms among 100s
        _frame(client, t, 0x100)
    _frame(client, 1.3, 0x200)                           # one frame has no gap
    _frame(client, 2.0, 0x100, port="b")
    _frame(client, 0.05, 0x100, port="b")                # board b restarted: no gap either
    rows = {(r["port"], r["can_id"]): r for r in _ids(client, gap_ms=300)}
    gaps = {k: (r["max_gap_ms"], r["max_gap_ts"], r["gaps_over"]) for k, r in rows.items()}
    assert gaps == {("a", 0x100): (500, T0 + 0.7, 1), ("a", 0x200): (None, None, 0),
                    ("b", 0x100): (None, None, 0)}
    assert _ids(client, gap_ms=299, port="a", since_ts=T0 + 0.75)[1]["gaps_over"] == 1
    assert "gaps_over" not in _ids(client)[0]


def test_port_bus_and_frame_format_keep_ids_apart(client) -> None:
    _frame(client, 0, 0x100, data=b"\x01")
    _frame(client, 1, 0x100, port="b", data=b"\x02")
    _frame(client, 2, 0x100, bus=2, data=b"\x03")
    _frame(client, 3, 0x100, ext=True, data=b"\x04")
    _frame(client, 5, 0x100, data=b"\x05")
    rows = {(r["port"], r["bus"], r["ext"]): r for r in _ids(client)}
    assert {k: (r["count"], r["data_hex"], r["period_ms"]) for k, r in rows.items()} == {
        ("a", 1, False): (2, "05", 5000.0), ("b", 1, False): (1, "02", None),
        ("a", 2, False): (1, "03", None), ("a", 1, True): (1, "04", None),
    }
    assert [r["port"] for r in _ids(client, port="b")] == ["b"]
    assert [r["bus"] for r in _ids(client, bus=2)] == [2]


def test_every_window_bound_scopes_the_count_the_period_and_the_newest_frame(client) -> None:
    rows = [_frame(client, t, 0x100, data=bytes([int(t)])) for t in (0, 1, 2, 12, 22)]
    for params, count, data, period in (
        ({"since_ts": T0 + 1}, 3, "16", 10000.0),
        ({"until_ts": T0 + 2}, 3, "02", 1000.0),
        ({"id_to": rows[3]["id"]}, 4, "0C", 1000.0),
        ({"since_id": rows[3]["id"]}, 1, "16", None),
        # Counted back from the id_to row, as on every other read.
        ({"id_to": rows[2]["id"], "last_ms": 1500}, 2, "02", 1000.0),
    ):
        got = _ids(client, **params)
        assert [(r["count"], r["data_hex"], r["period_ms"]) for r in got] == [
            (count, data, period)], params


def test_a_session_scopes_it_and_an_unknown_one_is_refused(client) -> None:
    _frame(client, 0, 0x100)
    client.post("/sessions", json={"name": "run"})
    _frame(client, 1, 0x200)
    client.post("/sessions/stop")
    _frame(client, 2, 0x300)
    assert [r["can_id"] for r in _ids(client, session="run")] == [0x200]
    assert client.get("/can/ids", params={"session": "nope"}).status_code == 400
    assert client.get("/can/ids", params={"port": "nope"}).status_code == 400
    assert client.get("/can/ids", params={"bus": 10}).status_code == 422


def test_a_remote_frame_and_the_limit(client) -> None:
    for i in range(3):
        _frame(client, i, 0x100 + i, data=b"", rtr=i == 2)
    body = client.get("/can/ids", params={"limit": 2}).json()
    assert [r["can_id"] for r in body["ids"]] == [0x102, 0x101] and body["truncated"] is True
    assert body["ids"][0]["rtr"] is True and body["ids"][0]["data_hex"] == ""
    assert client.get("/can/ids", params={"limit": 3}).json()["truncated"] is False


def test_the_limit_is_capped_and_says_so(client, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "CAN_IDS_MAX", 2)
    for i in range(3):
        _frame(client, i, 0x100 + i)
    body = client.get("/can/ids", params={"limit": 500}).json()
    assert len(body["ids"]) == 2 and body["truncated"] is True


def test_a_read_past_its_budget_is_stopped_and_says_what_to_narrow(client, monkeypatch) -> None:
    async def fill() -> None:   # together, so they share commits: one each is 3000 disk writes
        store = client.app.state.store
        await asyncio.gather(*(_add(store, i * 0.001, 0x100 + i % 50) for i in range(3000)))

    on_loop(client, fill(), 60.0)   # enough rows for the progress handler to run
    monkeypatch.setattr(store_mod, "CAN_IDS_BUDGET_S", -1.0)
    r = client.get("/can/ids")
    assert r.status_code == 400 and "shorter window" in r.json()["error"]
    monkeypatch.undo()
    assert len(_ids(client)) == 50, "the connection is reused with no handler left on it"
