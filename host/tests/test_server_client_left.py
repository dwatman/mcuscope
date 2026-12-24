"""A client that left (SPEC 3.4): /wait, /assert and /cmd stop acting for it. Over real sockets
through uvicorn, since what counts as gone is the server's reading of the connection."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import httpx
import pytest

from mcuscope import server as server_mod
from tests.support import Stack, on_loop


def _request(path: str, **body) -> bytes:
    data = json.dumps(body).encode()
    return (f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\n\r\n").encode() + data


def _send(stack: Stack, data: bytes) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", stack.http_port), timeout=10)
    sock.sendall(data)
    return sock


def _until(what, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.01)


def _watches(stack: Stack) -> int:
    return len(stack.app.state.store._subscribers)


def test_a_repeating_wait_stops_writing_when_its_client_leaves(stack) -> None:
    def writes() -> int:
        return stack.sim.written.count(b"stop\n")

    sock = _send(stack, _request("/wait", match="NEVER", send="stop", send_mode="raw",
                                 repeat_ms=20, timeout_ms=60_000))
    _until(lambda: writes() >= 3)
    sock.close()
    _until(lambda: _watches(stack) == 0)      # the handler is over, not its window
    sent = writes()
    time.sleep(0.2)
    assert writes() == sent


@pytest.mark.parametrize("path,body", [
    ("/wait", {"match": "NEVER"}), ("/assert", {"forbid": ["NEVER"]})])
def test_an_abandoned_watch_gives_its_slot_back(stack, path, body) -> None:
    sock = _send(stack, _request(path, timeout_ms=60_000, **body))
    _until(lambda: _watches(stack) == 1)
    sock.close()
    _until(lambda: _watches(stack) == 0)


@pytest.mark.parametrize("path,body", [
    ("/cmd", {"cmd": "gpio set PA5 1"}),
    ("/wait", {"match": "NEVER", "send": "gpio set PA5 1"}),
    ("/assert", {"forbid": ["NEVER"], "send": "gpio set PA5 1"})])
def test_a_command_still_queued_is_not_sent_for_a_client_that_left(
    stack, monkeypatch, path, body
) -> None:
    port = stack.app.state.ports.get(stack.alias)
    asked, gone = [], []
    real_send, real_gone = server_mod._send_cmd, server_mod._client_gone
    monkeypatch.setattr(server_mod, "_send_cmd", lambda *a: asked.append(a) or real_send(*a))
    monkeypatch.setattr(server_mod, "_client_gone", lambda: gone.append(1) or real_gone())
    on_loop(stack, port._cmd_lock.acquire())      # another command holds the port

    async def release() -> None:
        port._cmd_lock.release()

    try:
        sock = _send(stack, _request(path, timeout_ms=60_000, **body))
        _until(lambda: asked)
        sock.close()
        _until(lambda: gone)
    finally:
        on_loop(stack, release())
    r = httpx.post(f"{stack.base_url}/cmd", json={"cmd": "ping"})
    assert r.json()["status"] == "ok"
    assert not [w for w in stack.sim.written if b"gpio" in w]


@pytest.mark.parametrize("path,body", [
    ("/cmd", {"cmd": "gpio set PA5 1"}),
    ("/send", {"line": "gpio set PA5 1"}),
    ("/wait", {"match": "NEVER", "send": "gpio set PA5 1"})])
def test_a_command_its_client_gave_up_on_while_the_daemon_was_frozen_is_not_sent(
    stack, path, body
) -> None:
    loop = stack.app.state.ports._loop
    frozen, thaw = threading.Event(), threading.Event()

    def freeze() -> None:       # as a suspended machine: the request and its end both wait
        frozen.set()
        thaw.wait(10)

    loop.call_soon_threadsafe(freeze)
    assert frozen.wait(10)
    try:
        _send(stack, _request(path, **body)).close()
    finally:
        thaw.set()
    # Positive control: the next client's is.
    r = httpx.post(f"{stack.base_url}/send", json={"line": "after"})
    assert r.json()["ok"] is True
    _until(lambda: b"after\n" in stack.sim.written)
    assert not [w for w in stack.sim.written if b"gpio" in w]


def test_a_client_that_sent_its_whole_body_is_still_there(stack) -> None:
    """Keep-alive with the next request already sent: neither is a client leaving."""
    one = _request("/wait", match="NEVER", timeout_ms=150)
    sock = _send(stack, one + one)
    got = b""
    for answers in (2, 3):
        while got.count(b'"timeout"') < answers:
            chunk = sock.recv(65536)
            assert chunk, got
            got += chunk
        if answers == 2:
            sock.sendall(one)     # and once more on the idle connection
    assert got.count(b"200 OK") == 3
    sock.close()


async def test_a_line_on_the_wire_is_seen_through() -> None:
    """Cut off, the line would go out with no tx row, or its answer meet the next command."""
    class Left:
        async def receive(self) -> dict:
            await left.wait()
            return {"type": "http.disconnect"}

    quiet, log, left = server_mod._quiet(), [], asyncio.Event()

    async def work() -> None:
        quiet.clear()
        left.set()
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            log.append("answered")
        finally:
            quiet.set()
        await asyncio.sleep(60)
        log.append("went on")

    out = await asyncio.wait_for(server_mod._while_client(Left(), quiet, work()), 5)
    assert log == ["answered"] and out.status_code == 499
