"""Markers and session changes while another process has the capture locked (SPEC 3.4): refused at
once, not carried out after the client has given up."""

from __future__ import annotations

import time

import pytest

from tests.support import Stack, stack_client
from tests.test_server_send_unrecorded import _notice_the_lock, _until, lock  # noqa: F401


def _markers(c, text: str) -> list[dict]:
    return c.get("/lines", params={"chan": "marker", "match": text, "limit": 10}).json()["lines"]


@pytest.mark.parametrize("method,path,body,outcome", [
    ("POST", "/marker", {"text": "held"}, "no marker was stored"),
    ("POST", "/sessions", {"name": "held"}, "no session was started"),
    ("POST", "/sessions/stop", None, "the session was not stopped"),
    ("DELETE", "/sessions/{id}", None, "nothing was deleted"),
    ("DELETE", "/sessions/{id}?data=true", None, "nothing was deleted"),
])
def test_a_write_to_a_locked_capture_is_refused_and_not_done_later(
    stack: Stack, lock, method, path, body, outcome,  # noqa: F811
) -> None:
    with stack_client(stack) as c:
        run = c.post("/sessions", json={"name": "run"}).json()["session"]
        path = path.format(id=run["id"])
        lock.execute("BEGIN IMMEDIATE")
        _notice_the_lock(stack)
        started = time.monotonic()
        r = c.request(method, path, json=body)
        assert time.monotonic() - started < 5
        assert r.status_code == 503, r.text
        error = r.json()["error"]
        assert error.startswith("the capture is locked by another process since "), error
        assert error.endswith("; " + outcome), error
        lock.rollback()
        # A later row is stored, and the refused one is not among those before it.
        assert c.post("/marker", json={"text": "after"}).status_code == 200
        assert not _markers(c, "held")
        listed = c.get("/sessions").json()
        assert listed["active"]["id"] == run["id"], listed
        # Positive control: with the lock gone the same request is carried out.
        r = c.request(method, path, json=body)
        assert r.status_code == 200, r.text


def test_a_marker_as_the_lock_begins_says_it_will_be_stored(
    stack: Stack, lock,  # noqa: F811
) -> None:
    lock.execute("BEGIN IMMEDIATE")
    with stack_client(stack) as c:
        started = time.monotonic()
        r = c.post("/marker", json={"text": "just before"})
        assert time.monotonic() - started < 5
        assert r.status_code == 503, r.text
        assert r.json()["error"].endswith(
            "; the marker is queued and is stored once it is released"), r.text
        lock.rollback()
        _until(lambda: len(_markers(c, "just before")) == 1)


def test_stopping_with_no_session_running_says_so_under_a_lock_too(
    stack: Stack, lock,  # noqa: F811
) -> None:
    lock.execute("BEGIN IMMEDIATE")
    _notice_the_lock(stack)
    with stack_client(stack) as c:
        r = c.post("/sessions/stop")
        assert (r.status_code, r.json()["error"]) == (400, "no session is running")
