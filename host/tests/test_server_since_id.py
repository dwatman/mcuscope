"""`since_id` on /wait and /assert (SPEC 3.4): the lines stored after one line are judged
first, then the live ones, each once."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import serial_link
from tests.support import attach_quiet, mk_app, on_loop, on_subscribe


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        attach_quiet(client, "b", "other")
        yield client


def _add(c: TestClient, raw: str, port: str = "b", dir: str = "rx", chan: str = "debug") -> int:
    return on_loop(c, c.app.state.store.add_line(
        ts=time.time(), port=port, dir=dir, chan=chan, seq=None, raw=raw))["id"]


def _mark(c: TestClient) -> int:
    return c.post("/marker", json={"text": "flash"}).json()["line_id"]


def _post(c: TestClient, path: str, **body) -> dict:
    r = c.post(path, json={"timeout_ms": 150, **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_line_older_than_the_call_matches(c) -> None:
    _add(c, "ready (old)")
    mark = _mark(c)
    first = _add(c, "ready 1")
    _add(c, "ready 2")
    out = _post(c, "/wait", port="b", match="ready", since_id=mark, timeout_ms=60_000)
    assert (out["status"], out["line"]["id"], out["trimmed"]) == ("match", first, False), out
    assert out["waited_ms"] < 30_000    # answered from what is stored: the window was not used
    # Positive control: without it the wait starts at the call.
    assert _post(c, "/wait", port="b", match="ready")["status"] == "timeout"
    # The cursor is exclusive.
    assert _post(c, "/wait", port="b", match="ready 1", since_id=first)["status"] == "timeout"


def test_the_stored_lines_follow_the_live_rules(c) -> None:
    mark = _mark(c)
    _add(c, "ready", port="other")
    _add(c, "ready", dir="tx", chan="cmd")
    assert _post(c, "/wait", port="b", match="ready", since_id=mark)["status"] == "timeout"
    assert _post(c, "/wait", port="b", match="ready", since_id=mark, chan="cmd")["status"] \
        == "match"
    assert _post(c, "/wait", match="ready", since_id=mark)["line"]["port"] == "other"


def test_a_line_that_arrives_after_the_stored_ones_still_matches(c, monkeypatch) -> None:
    mark = _mark(c)
    _add(c, "booting")
    fed = on_subscribe(monkeypatch, lambda: c.app.state.store.add_line(
        ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="ready"))
    out = _post(c, "/wait", port="b", match="ready", since_id=mark, timeout_ms=5000)
    fed.result(5)
    assert out["status"] == "match", out


@pytest.mark.parametrize("path", ["/wait", "/assert"])
def test_a_since_id_that_cannot_be_honoured_is_refused(c, path) -> None:
    newest = _add(c, "x")
    pattern = {"match": "x"} if path == "/wait" else {"expect": ["x"]}

    def refusal(**body) -> str:
        r = c.post(path, json={"timeout_ms": 50, **pattern, **body})
        assert r.status_code == 400, r.text
        return r.json()["error"]

    assert "does not combine with send" in refusal(port="b", since_id=0, send="ping")
    assert f"past the newest line ({newest})" in refusal(since_id=newest + 1)
    if path == "/wait":
        assert "contradict" in refusal(since_id=0, since="now")
    # The newest line itself is a fair cursor: nothing after it yet.
    assert _post(c, path, **pattern, since_id=newest)["status"] in ("timeout", "empty")


def test_trimmed_lines_are_reported(c) -> None:
    mark = _mark(c)
    ids = [_add(c, f"line {i}") for i in range(5)]
    c.post("/purge", json={"id_from": 1, "id_to": ids[1]})
    out = _post(c, "/wait", port="b", match="never", since_id=mark)
    assert (out["status"], out["trimmed"]) == ("timeout", True), out
    for live in (0, 100):
        out = _post(c, "/assert", port="b", forbid=["PANIC"], since_id=mark, timeout_ms=live)
        assert out["status"] == "incomplete", out
        assert out["gaps"] == [f"the lines after line {mark} were lost to retention or a purge"]
    # Only the line's own row is gone: nothing after it is missing.
    assert _post(c, "/wait", port="b", match="never", since_id=ids[1])["trimmed"] is False
    # 0 asks for whatever is stored.
    assert _post(c, "/assert", port="b", forbid=["PANIC"], since_id=0,
                 timeout_ms=0)["status"] == "pass"


def test_assert_judges_stored_and_live_lines_as_one_window(c, monkeypatch) -> None:
    _add(c, "PANIC (old)")
    mark = _mark(c)
    _add(c, "boot 1")
    fed = on_subscribe(monkeypatch, lambda: c.app.state.store.add_line(
        ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="boot 2"))
    out = _post(c, "/assert", port="b", expect=["boot 1", "boot 2"], forbid=["PANIC"],
                since_id=mark, timeout_ms=5000)
    fed.result(5)
    assert (out["status"], out["checked_lines"]) == ("pass", 2), out
    assert out["elapsed_ms"] < 5000


def test_a_stored_forbidden_line_fails_a_live_assert_at_once(c) -> None:
    mark = _mark(c)
    bad = _add(c, "PANIC")
    out = _post(c, "/assert", port="b", forbid=["PANIC"], since_id=mark, timeout_ms=60_000)
    assert out["status"] == "fail" and out["forbid"][0]["line"]["id"] == bad, out


def test_a_retrospective_assert_starts_after_the_line(c) -> None:
    c.post("/sessions", json={"name": "run"})
    _add(c, "PANIC")
    mark = _mark(c)
    _add(c, "fine")
    for scope in ({}, {"session": "run"}, {"last_ms": 60_000}):
        out = _post(c, "/assert", port="b", forbid=["PANIC"], since_id=mark, timeout_ms=0, **scope)
        assert (out["status"], out["checked_lines"]) == ("pass", 1), (scope, out)
        # Positive control.
        assert _post(c, "/assert", port="b", forbid=["PANIC"], timeout_ms=0,
                     **scope)["status"] == "fail"


@pytest.mark.parametrize("live", [0, 100])
def test_a_loss_straight_after_the_line_is_a_gap(c, live) -> None:
    before = _add(c, "x")
    lost = serial_link._Loss(1, time.time(), time.time(), before, before)
    _add(c, f"port b: dropped 1 received line longer than the cap{lost.where()}",
         dir="-", chan="sys")
    after = _add(c, "y")
    out = _post(c, "/assert", port="b", forbid=["PANIC"], since_id=before, timeout_ms=live)
    assert out["status"] == "incomplete" and len(out["gaps"]) == 1, out
    out = _post(c, "/assert", port="b", forbid=["PANIC"], since_id=after, timeout_ms=live,
                allow_empty=True)
    assert out["status"] == "pass", out


def _later(c: TestClient, raw: str):
    """A coroutine function storing one line from the board."""
    return lambda: c.app.state.store.add_line(
        ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw=raw)


def test_a_line_that_queued_behind_the_stored_search_is_judged(c, monkeypatch) -> None:
    """The stored lines met every expectation, and PANIC came once the watch was open."""
    mark = _mark(c)
    _add(c, "BOOT")
    fed = on_subscribe(monkeypatch, _later(c, "PANIC"))
    out = _post(c, "/assert", port="b", expect=["BOOT"], forbid=["PANIC"], since_id=mark,
                timeout_ms=5000)
    fed.result(5)
    assert (out["status"], out["checked_lines"]) == ("fail", 2), out


def _during_the_search(c: TestClient, monkeypatch, action) -> None:
    """Run `await action()` just after the first pattern query of the next call."""
    store = c.app.state.store
    real, todo = store.query_lines_safe, [action]

    async def query(**kwargs):
        out = await real(**kwargs)
        if kwargs.get("match") and todo:
            await todo.pop()()
        return out

    monkeypatch.setattr(store, "query_lines_safe", query)


@pytest.mark.parametrize("path", ["/wait", "/assert"])
def test_a_burst_during_the_stored_search_is_not_shed(c, monkeypatch, path) -> None:
    mark = _mark(c)
    _add(c, "booting")

    async def burst() -> None:
        await _later(c, "BOOT OK")()
        for i in range(2500):                       # past the watch's queue of 2000
            await c.app.state.store.submit_line(
                ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw=f"row {i}")
        await _later(c, "end")()

    _during_the_search(c, monkeypatch, burst)
    pattern = {"match": "BOOT OK"} if path == "/wait" else {"expect": ["BOOT OK"],
                                                            "forbid": ["PANIC"]}
    out = _post(c, path, port="b", since_id=mark, timeout_ms=5000, **pattern)
    assert out["status"] == ("match" if path == "/wait" else "pass") and out["dropped"] == 0, out
    if path == "/assert":
        assert out["checked_lines"] == 2503, "a line judged twice, or not at all"


@pytest.mark.parametrize("path", ["/wait", "/assert"])
def test_a_trim_during_the_stored_search_is_reported(c, monkeypatch, path) -> None:
    mark = _mark(c)
    first = _add(c, "PANIC")
    _add(c, "x")

    async def trim() -> None:
        await c.app.state.store.delete_range(first, first)

    _during_the_search(c, monkeypatch, trim)
    if path == "/wait":
        out = _post(c, path, port="b", match="never", since_id=mark)
        assert out["trimmed"] is True, out
    else:
        out = _post(c, path, port="b", forbid=["never", "PANIC"], since_id=mark)
        assert out["status"] == "incomplete" and len(out["gaps"]) == 1, out


def test_a_trim_outside_the_window_is_no_gap(c) -> None:
    def ask(**body) -> dict:
        return _post(c, "/assert", port="b", forbid=["PANIC"], timeout_ms=0, **body)

    c.post("/sessions", json={"name": "run"})
    old = _add(c, "a")
    kept = _add(c, "b")
    _add(c, "c")
    c.post("/sessions/stop", json={})
    c.post("/purge", json={"id_from": 1, "id_to": old})
    assert ask(session="run")["status"] == "incomplete"        # positive control
    assert ask(session="run", since_id=kept)["status"] == "pass"
    assert ask(session="run", since_id=1)["status"] == "incomplete"
    # Past the end of the session: no line, so nothing of it is missing.
    end = _add(c, "d")
    gone = _add(c, "e")
    _add(c, "f")
    c.post("/purge", json={"id_from": gone, "id_to": gone})
    assert ask(since_id=end)["status"] == "incomplete"         # positive control
    assert ask(session="run", since_id=end)["status"] == "empty"


def test_a_trim_older_than_last_ms_is_no_gap(c) -> None:
    store = c.app.state.store

    def old(raw: str) -> int:
        return on_loop(c, store.add_line(ts=time.time() - 3600, port="b", dir="rx",
                                         chan="debug", seq=None, raw=raw))["id"]

    old("the row the daemon answers with its own, about stamps going backwards")
    mark, gone, _kept = old("a"), old("b"), old("c")
    _add(c, "now")
    c.post("/purge", json={"id_from": gone, "id_to": gone})
    body = {"port": "b", "forbid": ["PANIC"], "timeout_ms": 0, "since_id": mark}
    assert _post(c, "/assert", **body)["status"] == "incomplete"
    assert _post(c, "/assert", **body, last_ms=60_000)["status"] == "pass"


def test_a_loss_during_the_stored_search_is_a_gap(c, monkeypatch) -> None:
    mark = _mark(c)
    _add(c, "fine")

    async def lose() -> None:
        c.app.state.ports.get("b").rx_dropped += 1

    _during_the_search(c, monkeypatch, lose)
    out = _post(c, "/assert", port="b", forbid=["PANIC"], since_id=mark)
    assert out["status"] == "incomplete" and "lost 1 received line" in out["gaps"][0], out


@pytest.mark.parametrize("path", ["/wait", "/assert"])
def test_a_pattern_over_its_budget_is_the_callers_400(c, path) -> None:
    mark = _mark(c)
    for _ in range(3):
        _add(c, "a" * 4000 + "b")
    slow = "(a|aa)+$"
    pattern = {"match": slow} if path == "/wait" else {"expect": [slow]}
    r = c.post(path, json={"since_id": mark, "timeout_ms": 500, **pattern})
    assert r.status_code == 400 and "budget" in r.json()["error"], r.text
    assert not c.app.state.store._subscribers, "the watch was left open"


@pytest.mark.parametrize("live", [0, 100])
def test_a_trim_is_a_gap_on_a_host_channel_too(c, live) -> None:
    mark = _mark(c)
    gone = _add(c, "port b disconnected", dir="-", chan="sys")
    _add(c, "port b connected", dir="-", chan="sys")
    c.post("/purge", json={"id_from": gone, "id_to": gone})
    out = _post(c, "/assert", port="b", chan="sys", forbid=["disconnected"], since_id=mark,
                timeout_ms=live)
    assert out["status"] == "incomplete" and len(out["gaps"]) == 1, out


@pytest.mark.parametrize("path", ["/wait", "/assert"])
def test_a_match_that_lands_during_the_stored_search_leaves_no_watch(c, monkeypatch, path) -> None:
    mark = _mark(c)
    _add(c, "booting")

    async def land() -> None:
        await c.app.state.store.add_line(
            ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw="ready")

    _during_the_search(c, monkeypatch, land)
    pattern = {"match": "ready"} if path == "/wait" else {"forbid": ["ready"]}
    out = _post(c, path, port="b", since_id=mark, **pattern)
    assert out["status"] in ("match", "fail"), out
    assert not c.app.state.store._subscribers
