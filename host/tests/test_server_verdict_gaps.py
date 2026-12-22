"""An /assert over a window the capture lost lines of is `incomplete` (SPEC 3.4): received
lines dropped before storage, live or stored, and a session whose oldest lines are gone."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope.link import SourceLink
from mcuscope.serial_link import RX_SAFETY_CAP
from tests.support import mk_app, on_loop, on_subscribe

LONG = b"x" * (RX_SAFETY_CAP + 1) + b"\n"


class _Quiet:
    def feed(self, data: bytes) -> bytes:
        return b""

    def poll(self) -> bytes:
        return b""


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        ports = client.app.state.ports
        ports._open_link_fn = lambda dev, baud: SourceLink(_Quiet())
        for alias in ("b", "other"):
            on_loop(client, ports.attach(alias, "sim://x", identify=False))
        yield client


async def _bytes(c: TestClient, data: bytes, alias: str = "b") -> None:
    """`data` through the port's own framing and store path, sys rows included."""
    port = c.app.state.ports.get(alias)
    rx = port.lines_rx + data.replace(LONG, b"").count(b"\n")
    port._on_bytes(time.time(), data)
    while port.lines_rx < rx or port._bg_tasks:
        await asyncio.sleep(0.005)


def _assert(c: TestClient, **body) -> dict:
    r = c.post("/assert", json=body)
    assert r.status_code == 200, r.text
    return r.json()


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
        assert body["gaps"] == ["port b: dropped 1 received line longer than the 4096 byte cap"]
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
    on_loop(c, _bytes(c, b"clean\n"))              # ends the episode, after the session
    body = _assert(c, session="mid", port="b", forbid=["PANIC"])
    assert body["status"] == "incomplete", body
    assert body["gaps"][0].startswith("port b: dropped 2 more received lines between ")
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


def test_a_disconnect_alone_does_not_change_the_verdict(c) -> None:
    port = c.app.state.ports.get("b")
    on_loop(c, _bytes(c, b"hello\n"))

    async def cut() -> None:
        port._on_disconnect()
        while port._bg_tasks:
            await asyncio.sleep(0.005)

    on_loop(c, cut())
    assert _assert(c, port="b", forbid=["PANIC"])["status"] == "pass"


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
    c.post("/sessions/stop", json={})               # waits for it, so it is inside
    assert _status(c, "s") == "incomplete"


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
