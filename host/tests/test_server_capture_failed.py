"""After a capture failure every read answers 503 with the cause and logs no traceback;
a StoreError with a healthy capture stays the logged 500. What is running then ends with it."""

from __future__ import annotations

import logging
import time

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mcuscope.store import StoreError
from tests.support import mk_app, on_loop, on_subscribe


def _client(tmp_path) -> TestClient:
    app = mk_app(tmp_path)
    r = APIRouter()

    @r.get("/_boom")
    async def boom():
        raise StoreError("capture failed: file replaced")

    app.include_router(r)
    return TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)


def test_a_store_error_after_a_capture_failure_is_a_503_with_the_cause(tmp_path, caplog) -> None:
    with _client(tmp_path) as c:
        c.app.state.store.capture_error = "file replaced"
        with caplog.at_level(logging.ERROR, logger="mcuscope.server"):
            r = c.get("/_boom")
    assert (r.status_code, r.json()) == (503, {"error": "capture failed: file replaced"})
    assert "unhandled error" not in caplog.text


def test_a_store_error_with_a_healthy_capture_is_still_the_logged_500(tmp_path, caplog) -> None:
    with _client(tmp_path) as c:
        with caplog.at_level(logging.ERROR, logger="mcuscope.server"):
            r = c.get("/_boom")
    assert r.status_code == 500 and "unhandled error" in caplog.text


# -- a call or a stream already running when the capture fails -----------------------------

GONE = "capture /x/capture.db was deleted while the daemon was writing it"
HOST = {"host": "127.0.0.1"}     # the test client's own is not one the guard lets in


@pytest.mark.parametrize("path,body", [
    ("/wait", {"match": "NEVER"}), ("/assert", {"forbid": ["NEVER"]}),
])
def test_a_running_verdict_ends_with_the_capture_error(tmp_path, monkeypatch, path, body) -> None:
    with _client(tmp_path) as c:
        store = c.app.state.store
        fed = on_subscribe(monkeypatch, lambda: store._fail_capture(GONE))
        started = time.monotonic()
        r = c.post(path, json={**body, "timeout_ms": 20_000})
        fed.result(5)
        assert (r.status_code, r.json()) == (503, {"error": GONE})
        assert time.monotonic() - started < 10
        # And one that begins while the capture is failing, its feeds already ended.
        monkeypatch.setattr(store, "max_id", lambda: 0)
        assert c.post(path, json={**body, "timeout_ms": 100}).json() == {"error": GONE}


def test_a_line_stored_before_the_failure_still_matches(tmp_path, monkeypatch) -> None:
    with _client(tmp_path) as c:
        store = c.app.state.store

        async def fail() -> None:
            await store.add_line(ts=time.time(), port="b", dir="rx", chan="debug", seq=None,
                                 raw="ready")
            await store._fail_capture(GONE)

        fed = on_subscribe(monkeypatch, fail)
        r = c.post("/wait", json={"match": "ready", "timeout_ms": 20_000})
        fed.result(5)
        assert r.json()["status"] == "match", r.text


def test_a_stream_is_closed_with_the_capture_error(tmp_path) -> None:
    with _client(tmp_path) as c:
        with c.websocket_connect("/ws", headers=HOST) as ws:
            on_loop(c, c.app.state.store._fail_capture(GONE))
            with pytest.raises(WebSocketDisconnect) as ei:
                while True:
                    ws.receive_text()
            assert (ei.value.code, ei.value.reason) == (1011, GONE)
        # The web UI connects again to show the cause: it is let in, and stays.
        with c.websocket_connect("/ws", headers=HOST) as ws:
            assert c.get("/status").json()["capture_error"] == GONE
