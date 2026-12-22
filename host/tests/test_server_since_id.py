"""`since_id` on /wait and /assert (SPEC 3.4): the lines stored after one line are judged
first, then the live ones, each once."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import serial_link
from tests.support import mk_app, on_loop, on_subscribe


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        for alias in ("b", "other"):
            on_loop(client, client.app.state.ports.attach(alias, "sim://none", held=True))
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
    out = _post(c, "/wait", port="b", match="ready", since_id=mark)
    assert (out["status"], out["line"]["id"], out["trimmed"]) == ("match", first, False), out
    assert out["waited_ms"] < 150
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
