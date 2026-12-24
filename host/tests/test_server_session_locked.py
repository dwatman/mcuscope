"""Markers and session changes while another process has the capture locked (SPEC 3.4): refused
soon, not carried out after the client has given up."""

from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from mcuscope import server
from tests.support import Stack, on_loop, stack_client
from tests.test_server_send_unrecorded import _notice_the_lock, _until, lock  # noqa: F401


def _markers(c, text: str) -> list[dict]:
    return c.get("/lines", params={"chan": "marker", "match": text, "limit": 10}).json()["lines"]


@pytest.mark.parametrize("noticed", [True, False], ids=["noticed", "unnoticed"])
@pytest.mark.parametrize("method,path,body,outcome", [
    ("POST", "/marker", {"text": "held"}, "no marker was stored"),
    ("POST", "/sessions", {"name": "held"}, "no session was started"),
    ("POST", "/sessions/stop", None, "the session was not stopped"),
    ("DELETE", "/sessions/{id}", None, "nothing was deleted"),
    ("DELETE", "/sessions/{id}?data=true", None, "nothing was deleted"),
])
def test_a_write_to_a_locked_capture_is_refused_and_not_done_later(
    stack: Stack, lock, method, path, body, outcome, noticed,  # noqa: F811
) -> None:
    with stack_client(stack) as c:
        run = c.post("/sessions", json={"name": "run"}).json()["session"]
        path = path.format(id=run["id"])
        lock.execute("BEGIN IMMEDIATE")
        if noticed:   # else this request is the first write to meet it, as on a quiet board
            _notice_the_lock(stack)
        started = time.monotonic()
        r = c.request(method, path, json=body)
        assert time.monotonic() - started < 5
        assert r.status_code == 503, r.text
        error = r.json()["error"]
        # Only a lock that a row has met has a known start.
        assert error.startswith("the capture is locked by another process"), error
        assert (" since " in error) is noticed, error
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
    stack: Stack, lock, monkeypatch,  # noqa: F811
) -> None:
    lock.execute("BEGIN IMMEDIATE")
    # Taken just after the route looked for it.
    monkeypatch.setattr(stack.app.state.store, "find_lock", lambda: None)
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


def test_a_stop_is_refused_while_one_the_lock_caught_midway_waits(
    stack: Stack, lock, monkeypatch,  # noqa: F811
) -> None:
    store = stack.app.state.store
    with stack_client(stack) as c, ThreadPoolExecutor(1) as pool:
        c.post("/sessions", json={"name": "run"})
        lock.execute("BEGIN IMMEDIATE")
        real = store.find_lock
        monkeypatch.setattr(store, "find_lock", lambda: None)
        caught = pool.submit(c.post, "/sessions/stop")
        _until(lambda: store.db_locked_since is not None)
        monkeypatch.setattr(store, "find_lock", real)
        started = time.monotonic()
        r = c.post("/sessions/stop")
        assert time.monotonic() - started < 5
        assert r.status_code == 503 and r.json()["error"].endswith(
            "; the session was not stopped"), r.text
        lock.rollback()
        assert caught.result(timeout=20).status_code == 200


def test_looking_for_a_lock_leaves_no_transaction_and_no_episode(stack: Stack) -> None:
    store = stack.app.state.store

    async def look():
        return store.find_lock(), store._conn.in_transaction, store.db_locked_since

    assert on_loop(stack, look()) == (None, False, None)


def _count_looks(store, monkeypatch) -> list:
    """The locks find_lock found, as it finds them; the wait for one is made long enough that a
    slow machine does not end it."""
    monkeypatch.setattr(server, "LOCK_PATIENCE_S", 10)
    found, real = [], store.find_lock
    monkeypatch.setattr(store, "find_lock",
                        lambda: (why := real()) and (found.append(why) or why))
    return found


def test_a_short_lock_refuses_nothing_and_leaves_no_trace(
    stack: Stack, lock, monkeypatch,  # noqa: F811
) -> None:
    store = stack.app.state.store
    looked = _count_looks(store, monkeypatch)
    lock.execute("BEGIN IMMEDIATE")
    with stack_client(stack) as c, ThreadPoolExecutor(1) as pool:
        asked = pool.submit(c.post, "/marker", json={"text": "brief"})
        _until(lambda: looked)
        lock.rollback()
        assert asked.result(timeout=20).status_code == 200
        assert len(_markers(c, "brief")) == 1
        assert store.db_locked_since is None
        held = c.get("/lines", params={"chan": "sys", "match": "locked by another"}).json()
        assert held["lines"] == [], "nothing was held up"


def test_a_refused_change_leaves_no_lock_episode_open(stack: Stack, lock) -> None:  # noqa: F811
    """No row waits for the lock, so no commit would come to close one on a quiet board."""
    lock.execute("BEGIN IMMEDIATE")
    with stack_client(stack) as c:
        assert c.post("/marker", json={"text": "x"}).status_code == 503
        assert c.get("/status").json()["db_locked_since"] is None


def test_a_transaction_a_lock_left_open_does_not_hide_the_next_one(
    stack: Stack, lock,  # noqa: F811
) -> None:
    store = stack.app.state.store
    with stack_client(stack) as c:
        run = c.post("/sessions", json={"name": "run"}).json()["session"]["id"]
        lock.execute("BEGIN IMMEDIATE")

        async def caught() -> bool:   # by a lock that came between the look and the write
            with pytest.raises(sqlite3.OperationalError):
                store.delete_session(run)
            return store._conn.in_transaction

        assert on_loop(stack, caught()), "setup: the refused statement left none open"
        r = c.delete(f"/sessions/{run}")
        assert r.status_code == 503 and r.json()["error"].endswith("; nothing was deleted"), r.text


def _while_waiting(
    stack: Stack, lock, monkeypatch, method: str, path: str, change,  # noqa: F811
):
    """The answer to a request that waited for a lock while `change` was made."""
    store = stack.app.state.store
    looked = _count_looks(store, monkeypatch)
    with stack_client(stack) as c, ThreadPoolExecutor(1) as pool:
        lock.execute("BEGIN IMMEDIATE")
        asked = pool.submit(c.request, method, path)
        _until(lambda: looked)

        with monkeypatch.context() as m:   # the request goes on waiting until the change is made
            m.setattr(store, "find_lock", lambda: "held")
            lock.rollback()
            made = on_loop(stack, change(store))
        return asked.result(timeout=20), made


def test_a_delete_that_waited_takes_no_line_of_a_session_started_meanwhile(
    stack: Stack, lock, monkeypatch,  # noqa: F811
) -> None:
    with stack_client(stack) as c:
        run = c.post("/sessions", json={"name": "a"}).json()["session"]["id"]
        r, (new, _closed) = _while_waiting(
            stack, lock, monkeypatch, "DELETE", f"/sessions/{run}?data=true",
            lambda store: store.replace_session("b"))
        assert r.status_code == 200, r.text
        assert any(x["id"] == new["start_id"] for x in _markers(c, "session start: b"))


def test_a_stop_that_waited_does_not_end_a_session_started_meanwhile(
    stack: Stack, lock, monkeypatch,  # noqa: F811
) -> None:
    with stack_client(stack) as c:
        c.post("/sessions", json={"name": "a"})
        r, (new, _closed) = _while_waiting(
            stack, lock, monkeypatch, "POST", "/sessions/stop",
            lambda store: store.replace_session("b"))
        assert r.status_code == 400 and "was left running" in r.json()["error"], r.text
        assert c.get("/sessions").json()["active"]["id"] == new["id"]


def test_a_delete_that_waited_finds_the_session_already_deleted(
    stack: Stack, lock, monkeypatch,  # noqa: F811
) -> None:
    with stack_client(stack) as c:
        run = c.post("/sessions", json={"name": "a"}).json()["session"]["id"]
        r, _ = _while_waiting(stack, lock, monkeypatch, "DELETE", f"/sessions/{run}",
                              lambda store: store.remove_session(run))
        assert (r.status_code, r.json()["error"]) == (400, f"no such session: {run}")
