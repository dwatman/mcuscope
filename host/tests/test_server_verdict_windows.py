"""Which rows a read or a verdict covers, and what it says of the ones it did not see
(SPEC 3.4)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from mcuscope.server import CaptureWatch
from mcuscope.store import Store
from tests.support import attach_quiet, on_loop, on_subscribe


@pytest.fixture
def c(client):
    attach_quiet(client, "b")
    return client


def _mark(c: TestClient, text: str) -> int:
    return c.post("/marker", json={"text": text}).json()["line_id"]


def _post(c: TestClient, path: str, **body) -> dict:
    r = c.post(path, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_session_read_ends_at_the_tighter_of_its_two_bounds(client) -> None:
    """A paused view sends `id_to` for what it shows: it neither grows to the end of the
    session nor reaches past it."""
    _post(client, "/sessions", name="s")
    first = _mark(client, "one")
    _mark(client, "two")
    _post(client, "/sessions/stop")
    after = _mark(client, "after the session")

    def ids(id_to: int) -> list[int]:
        r = client.get("/lines", params={"session": "s", "id_to": id_to, "limit": 100})
        return [row["id"] for row in r.json()["lines"]]

    assert max(ids(first)) == first
    assert max(ids(after)) < after


def test_since_id_does_not_widen_a_sessions_verdict(client) -> None:
    """A cursor from before the session leaves its start in place: an earlier run's failure
    is not this one's."""
    cursor = _mark(client, "cursor")
    _mark(client, "PANIC")
    _post(client, "/sessions", name="s")
    fine = _mark(client, "fine")
    _mark(client, "PANIC too")
    _post(client, "/sessions/stop")

    def status(pattern: str, since_id: int) -> str:
        return _post(client, "/assert", forbid=[pattern], session="s", since_id=since_id,
                     chan="marker")["status"]

    assert status("PANIC$", cursor) == "pass"
    assert status("PANIC", cursor) == "fail", "positive control: the session's own line"
    assert status("fine", fine) == "pass", "inside the session the cursor still narrows"


def test_a_live_forbid_names_the_line_that_matched(c, monkeypatch) -> None:
    """Not the first line of the read it arrived in."""
    async def burst() -> None:
        c.app.state.ports.get("b")._on_bytes(time.time(), b"ok\nPANIC\nok again\n")

    fed = on_subscribe(monkeypatch, burst)
    out = _post(c, "/assert", port="b", forbid=["PANIC"], timeout_ms=20_000)
    fed.result(5)
    assert out["status"] == "fail" and out["forbid"][0]["line"]["raw"] == "PANIC", out


def test_a_match_in_the_stored_lines_says_that_earlier_ones_are_gone(c) -> None:
    """The match may not be the first one after the cursor."""
    async def add(raw: str) -> int:
        row = await c.app.state.store.add_line(
            ts=time.time(), port="b", dir="rx", chan="debug", seq=None, raw=raw)
        return row["id"]

    cursor, lost, _ = (on_loop(c, add(raw)) for raw in ("cursor", "ready 1", "ready 2"))
    out = _post(c, "/wait", port="b", match="ready", since_id=cursor)
    assert (out["line"]["raw"], out["trimmed"]) == ("ready 1", False), out
    _post(c, "/purge", id_from=lost, id_to=lost)
    out = _post(c, "/wait", port="b", match="ready", since_id=cursor)
    assert (out["status"], out["line"]["raw"], out["trimmed"]) == ("match", "ready 2", True), out


def test_a_wait_whose_send_failed_still_counts_the_rows_it_shed(c, monkeypatch) -> None:
    subscribe = Store.subscribe
    monkeypatch.setattr(Store, "subscribe",
                        lambda self, pf=None, maxsize=4, **kw: subscribe(self, pf, 4, **kw))

    reopen = CaptureWatch.reopen

    def flood(self) -> None:      # the window opens at the command's turn, not before it
        reopen(self)
        for i in range(10):
            c.app.state.store._broadcast({"id": 900_000 + i, "port": "b", "dir": "rx",
                                          "chan": "debug", "raw": f"noise {i}"})

    monkeypatch.setattr(CaptureWatch, "reopen", flood)
    out = _post(c, "/wait", port="b", match="never", send="ping", timeout_ms=50)
    # At least: the call's own command line takes a place in the queue too.
    assert out["status"] == "send_failed" and out["dropped"] >= 6, out
