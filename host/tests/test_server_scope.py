"""The scope a handler answers over must be the scope it judged (SPEC 3.4).

One request is one window, one page bound is a real bound, and a live-only surface refuses
a scope only a live object can satisfy. Each test drives a defect that reads as a correct
answer: a CSV shorter than the count that let it through, a pattern judged over a window
its neighbour never saw, an empty page claiming more rows follow, a stop that stopped
nothing.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time as _time

import httpx
import pytest
import websockets

from tests.support import Stack, on_loop, stack_client


class FloorClock:
    """The real `time` module, but `time()` jumps 10 s for each `_window_anchor` call (the
    one clock read behind a window's floor and ceiling).

    Only that caller is advanced: the writer, the sessions table and the retention loop
    read the same module, and a clock that moved under them would decide the test.
    """

    def __init__(self, base: float) -> None:
        self._t = base
        self.advances = 0   # a renamed caller would leave the clock still; each user asserts

    def __getattr__(self, name: str):
        return getattr(_time, name)

    def time(self) -> float:
        if sys._getframe(1).f_code.co_name != "_window_anchor":
            return _time.time()
        now = self._t
        self._t += 10.0
        self.advances += 1
        return now


# -- one window per request -----------------------------------------------------------


def test_plot_export_streams_the_window_its_count_guarded(stack: Stack, monkeypatch) -> None:
    # The count is what refuses an over-large selection, so a CSV built over a later window
    # is short in a way no byte of it reveals.
    store = stack.app.state.store
    base = _time.time()
    for age in (20.0, 15.0, 10.0, 5.0, 0.0):
        on_loop(stack, store.add_line(
            ts=base - age, port=stack.alias, dir="rx", chan="debug", seq=None,
            raw=f"!p scope_t={age}",
            plot=[(0, None, "scope_t", age)],
        ))
    clock = FloorClock(base)
    monkeypatch.setattr("mcuscope.store.time", clock)
    with stack_client(stack) as c:
        r = c.get("/plot/export", params={"names": "scope_t", "last_ms": 12000})
    assert r.status_code == 200, r.text
    assert clock.advances >= 1, "the window floor never read the clock this test moves"
    rows = [ln for ln in r.text.splitlines()[1:] if ln]
    # Rows at 10 s, 5 s and 0 s old; the 15 s and 20 s ones are outside a 12 s window.
    assert len(rows) == 3, r.text


def test_a_retrospective_assert_judges_every_pattern_over_one_window(
    stack: Stack, monkeypatch
) -> None:
    store = stack.app.state.store
    base = _time.time()
    on_loop(stack, store.add_line(
        ts=base - 1.5, port=stack.alias, dir="rx", chan="debug", seq=None, raw="ZZSCOPEWINDOW ok",
    ))
    clock = FloorClock(base)
    monkeypatch.setattr("mcuscope.store.time", clock)
    with stack_client(stack) as c:
        r = c.post("/assert", json={
            "expect": ["ZZSCOPEWINDOW", "SCOPEWINDOW ok"], "timeout_ms": 0, "last_ms": 2000,
        }).json()
    assert clock.advances >= 1, "the window floor never read the clock this test moves"
    # Both patterns match the same line, so a differing verdict is the window moving.
    assert [e["matched"] for e in r["expect"]] == [True, True], r
    assert r["status"] == "pass", r


# -- a page bound is a bound ----------------------------------------------------------


def test_the_negative_limit_cases_cover_every_route_with_a_limit(stack: Stack) -> None:
    spec = stack.app.openapi()
    derived = {
        path for path, ops in spec["paths"].items() for op in ops.values()
        if any(q["in"] == "query" and q["name"] == "limit" for q in op.get("parameters", []))
    }
    # /plot/series needs a `name` too, so it has a test of its own below.
    assert {"/lines", "/can/frames", "/can/ids", "/sessions", "/plot/series",
            "/plot/channels"} == derived


@pytest.mark.parametrize(
    "path", ["/lines", "/can/frames", "/can/ids", "/sessions", "/plot/channels"]
)
def test_a_negative_limit_is_refused(stack: Stack, path: str) -> None:
    with stack_client(stack) as c:
        assert c.get(path, params={"limit": -5}).status_code == 422, path


def test_a_negative_plot_series_limit_is_refused(stack: Stack) -> None:
    with stack_client(stack) as c:
        assert c.get("/plot/series", params={"name": "sine", "limit": -5}).status_code == 422


def test_limit_zero_is_still_the_no_backfill_probe(stack: Stack) -> None:
    # `mcu tail -f` sends it to say "stream from here"; `truncated` is how it learns rows
    # exist behind it. Bounding the parameter must not take that away.
    with stack_client(stack) as c:
        assert c.post("/marker", json={"port": stack.alias, "text": "ZZPROBE"}).status_code == 200
        r = c.get("/lines", params={"limit": 0}).json()
    assert r["lines"] == []
    assert r["truncated"] is True


# -- a field the path never reads -----------------------------------------------------


def test_wait_refuses_an_eol_with_nothing_to_send(stack: Stack) -> None:
    with stack_client(stack) as c:
        r = c.post("/wait", json={"match": "ZZNEVER", "timeout_ms": 200, "eol": "crlf"})
    assert r.status_code == 400
    assert r.json()["error"] == "eol applies to send; set send too"


def test_assert_refuses_an_eol_with_nothing_to_send(stack: Stack) -> None:
    with stack_client(stack) as c:
        r = c.post("/assert", json={"expect": ["daemon"], "eol": "crlf"})
    assert r.status_code == 400
    assert r.json()["error"] == "eol applies to send; set send too"


# -- stop is a matched pair -----------------------------------------------------------


def test_two_concurrent_stops_give_exactly_one_success(stack: Stack, monkeypatch) -> None:
    """The loser must be refused, not handed a success envelope with no session in it.

    The first stop is slowed so both requests are certainly inside the handler at once:
    the race is real but its window is one scheduling slot wide, and a test that has to
    win a coin toss to see the defect does not pin it.
    """
    store = stack.app.state.store
    real_stop = store.stop_session
    calls: list[int] = []

    async def slow_first_stop(**kw):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(0.3)
        return await real_stop(**kw)

    monkeypatch.setattr(store, "stop_session", slow_first_stop)

    results: list[httpx.Response] = []
    lock = threading.Lock()
    with stack_client(stack) as c:
        assert c.post("/sessions", json={"name": "zzrace"}).status_code == 200

        def stop() -> None:
            r = httpx.post(stack.base_url + "/sessions/stop", timeout=20.0)
            with lock:
                results.append(r)

        first = threading.Thread(target=stop)
        first.start()
        _time.sleep(0.05)
        second = threading.Thread(target=stop)
        second.start()
        for t in (first, second):
            t.join(timeout=20.0)

    codes = sorted(r.status_code for r in results)
    assert codes == [200, 400], [r.text for r in results]
    for r in results:
        if r.status_code == 200:
            # A success envelope carrying no session is the shape this endpoint must never
            # answer with: `session start` / `session stop` is a matched pair.
            assert r.json()["session"] is not None, r.text
            assert r.json()["session"]["name"] == "zzrace", r.text
        else:
            assert r.json()["error"] == "no session is running", r.text


# -- a live-only scope ----------------------------------------------------------------


async def test_ws_refuses_a_port_no_attached_alias_can_satisfy(stack: Stack) -> None:
    base = stack.base_url.replace("http", "ws")
    with pytest.raises(websockets.exceptions.ConnectionClosed) as exc:
        async with websockets.connect(base + "/ws?port=ZZZ_nope") as ws:
            await asyncio.wait_for(ws.recv(), 5.0)
    assert exc.value.rcvd is not None and exc.value.rcvd.code == 1008

    # The attached alias still opens and still carries its rows.
    async with websockets.connect(base + f"/ws?port={stack.alias}") as ws:
        frame = json.loads(await asyncio.wait_for(ws.recv(), 5.0))
    assert isinstance(frame, list) and frame


# -- data=0 (SPEC 3.4) ----------------------------------------------------------------


def test_data_0_leaves_plot_and_can_lines_out_of_a_read_and_an_export(stack: Stack) -> None:
    store = stack.app.state.store
    for raw in ("!p quiet_t=1", "!e quiet notice", "!can 5 - 100 01", "!pd 7 a:u1",
                "!ps 7 1 01"):
        on_loop(stack, store.add_line(
            ts=_time.time(), port="quietboard", dir="rx", chan="event", seq=None, raw=raw))
    on_loop(stack, store.add_line(
        ts=_time.time(), port="quietboard", dir="rx", chan="debug", seq=None,
        raw="!p in debug text"))
    with stack_client(stack) as c:
        def read(**kw):
            return [r["raw"] for r in c.get(
                "/lines", params={"port": "quietboard", "order": "asc", **kw}).json()["lines"]
                if r["port"]]

        def export(**kw):
            text = c.get("/lines/export", params={
                "port": "quietboard", "format": "jsonl", **kw}).text
            return [r["raw"] for r in map(json.loads, text.splitlines()) if r["port"]]

        for ask in (read, export):
            assert len(ask()) == 6 and ask(data="1") == ask(), "the default keeps every line"
            assert ask(data="0") == ["!e quiet notice", "!p in debug text"]
            assert ask(data="false", match="notice") == ["!e quiet notice"]
        assert c.get("/lines", params={"data": "no"}).status_code == 422
