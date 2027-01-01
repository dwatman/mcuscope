"""`fresh_ms` on /wait and /assert (SPEC 3.4): a match that was already there before the window
opened says nothing about what the window did."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from tests.support import attach_quiet, mk_app, on_loop, on_subscribe

OLD, NEW = "state=RUN n=1", "state=RUN n=2"


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        attach_quiet(client, "b", "other")
        yield client


def _store(c: TestClient, raw: str, age_s: float = 0.0, port: str = "b", **row) -> None:
    on_loop(c, c.app.state.store.add_line(
        **{"ts": time.time() - age_s, "port": port, "dir": "rx", "chan": "debug", "seq": None,
           "raw": raw, **row}))


def _arrives(c: TestClient, monkeypatch, *lines: str):
    """The port receives `lines` as the window opens."""
    def feed() -> None:
        for line in lines:
            c.app.state.ports.get("b")._on_bytes(time.time(), line.encode() + b"\n")
    return on_subscribe(monkeypatch, feed)


def _post(c: TestClient, path: str, **body) -> dict:
    r = c.post(path, json={"timeout_ms": 300, **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_wait_whose_line_was_already_there_is_stale(c, monkeypatch) -> None:
    _store(c, OLD, age_s=1.0)
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/wait", match="state=RUN", fresh_ms=2000)
    assert out["status"] == "stale", out
    assert (out["line"]["raw"], out["before"]["raw"]) == (NEW, OLD)


def test_without_fresh_ms_it_is_a_match(c, monkeypatch) -> None:
    _store(c, OLD, age_s=1.0)
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/wait", match="state=RUN")
    assert (out["status"], out["before"]) == ("match", None), out


@pytest.mark.parametrize("old", [
    {"age_s": 5.0},                          # before the look back
    {"port": "other"},                       # another board's
    {"dir": "tx", "chan": "cmd"},            # the host's own text
    {"raw": "state=STOP"},
])
def test_what_is_no_earlier_match_leaves_it_a_match(c, monkeypatch, old) -> None:
    _store(c, **{"raw": OLD, **old})
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/wait", match="state=RUN", fresh_ms=2000)
    assert (out["status"], out["before"]) == ("match", None), out


def test_a_line_stamped_before_the_clock_stepped_back_is_not_recent(c, monkeypatch) -> None:
    _store(c, OLD, age_s=-3000.0)
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/wait", match="state=RUN", fresh_ms=2000)
    assert (out["status"], out["before"]) == ("match", None), out


def test_a_second_match_inside_the_window_is_not_an_earlier_one(c, monkeypatch) -> None:
    _arrives(c, monkeypatch, OLD, NEW)
    out = _post(c, "/wait", match="state=RUN", fresh_ms=2000)
    assert (out["status"], out["line"]["raw"]) == ("match", OLD), out


def test_a_line_received_just_before_and_stored_late_is_an_earlier_one(c, monkeypatch) -> None:
    # Received, with its commit still held, when the window opens: the look back must see it.
    async def receive() -> None:
        c.app.state.ports.get("b")._on_bytes(time.time(), OLD.encode() + b"\n")

    on_loop(c, receive())
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/wait", match="state=RUN", fresh_ms=2000)
    assert out["status"] == "stale" and out["before"]["raw"] == OLD, out


def test_an_assert_names_the_expectation_that_was_already_met(c, monkeypatch) -> None:
    _store(c, OLD, age_s=1.0)
    _arrives(c, monkeypatch, NEW, "done")
    out = _post(c, "/assert", expect=["state=RUN", "done"], fresh_ms=2000)
    assert out["status"] == "stale", out
    assert out["reason"] == "already there in the 2000 ms before the window: state=RUN"
    assert [e["before"] and e["before"]["raw"] for e in out["expect"]] == [OLD, None]


def test_an_assert_that_fails_stays_a_fail(c, monkeypatch) -> None:
    _store(c, OLD, age_s=1.0)
    _arrives(c, monkeypatch, NEW, "PANIC")
    out = _post(c, "/assert", expect=["state=RUN"], forbid=["PANIC"], fresh_ms=2000,
                min_window_ms=300)
    assert out["status"] == "fail", out
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/assert", expect=["state=RUN", "never"], fresh_ms=2000)
    assert out["status"] == "fail", out


def test_a_pattern_slow_on_an_earlier_line_cannot_undo_a_fail(c, monkeypatch) -> None:
    _store(c, "a" * 40 + "!", age_s=0.5)
    slow = "^(a|aa)+$"
    _arrives(c, monkeypatch, "aa")
    out = _post(c, "/assert", expect=[slow, "never"], fresh_ms=2000)
    assert out["status"] == "fail", out
    _arrives(c, monkeypatch, "aa")
    r = c.post("/wait", json={"timeout_ms": 300, "match": slow, "fresh_ms": 2000})
    assert r.status_code == 400 and "fresh_ms" in r.json()["error"], r.text


def test_an_assert_over_a_new_line_passes(c, monkeypatch) -> None:
    _arrives(c, monkeypatch, NEW)
    out = _post(c, "/assert", expect=["state=RUN"], fresh_ms=2000)
    assert (out["status"], out["expect"][0]["before"]) == ("pass", None), out


@pytest.mark.parametrize(("path", "body", "why"), [
    ("/wait", {"match": "x", "since_id": 0}, "does not combine with since_id"),
    ("/assert", {"expect": ["x"], "since_id": 0}, "does not combine with since_id"),
    ("/assert", {"expect": ["x"], "timeout_ms": 0}, "needs a live window"),
    ("/assert", {"forbid": ["x"]}, "applies to expect"),
])
def test_where_it_means_nothing_it_is_refused(c, path, body, why) -> None:
    r = c.post(path, json={"timeout_ms": 300, "fresh_ms": 100, **body})
    assert r.status_code == 400 and why in r.json()["error"], r.text
    assert c.post(path, json={**body, "timeout_ms": 300, "fresh_ms": 0}).status_code == 422
