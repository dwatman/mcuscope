"""The edges of the origin, host and token guards (SPEC 3.4): each of these is one comparison
away from letting a web page or a network peer drive the target."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mcuscope.config import Config, ServerConfig, StorageConfig
from mcuscope.server import (
    TOKEN_FAIL_MAX,
    TOKEN_FAIL_TABLE_MAX,
    TOKEN_FAIL_WINDOW_S,
    _TokenGuard,
    create_app,
)

TOKEN = "sesame-open-0123456789"


@pytest.fixture
def peer(tmp_path):
    """A network client of a daemon that asks for a token. No lifespan: a refusal never
    reaches a route."""
    app = create_app(
        Config(server=ServerConfig(host="0.0.0.0", port=0, token=TOKEN),
               storage=StorageConfig(db_path=str(tmp_path / "cap.db"))),
        config_path=tmp_path / "config.toml")
    return TestClient(app, base_url="http://127.0.0.1", client=("203.0.113.5", 40000),
                      raise_server_exceptions=False)


def _marker(client: TestClient, **headers: str) -> int:
    return client.post("/marker", json={"text": "x"}, headers=headers).status_code


def test_a_page_on_another_port_of_this_machine_is_another_origin(client) -> None:
    """A dev server on localhost:3000 runs scripts the operator did not write."""
    assert _marker(client, host="127.0.0.1:8558", origin="http://127.0.0.1:8558") == 200
    assert _marker(client, host="127.0.0.1:8558", origin="http://127.0.0.1:3000") == 403


@pytest.mark.parametrize("name", ["evil-localhost", "evil.localhost", "localhost.evil.example"])
def test_a_host_name_that_only_contains_localhost_is_refused(client, name) -> None:
    """Anyone can register such a name and point it at 127.0.0.1."""
    assert _marker(client, host="localhost:8558") == 200
    assert _marker(client, host=f"{name}:8558") == 403


def test_a_token_in_the_url_is_not_taken_over_http(peer) -> None:
    """URLs end up in logs and histories; only the WebSocket, whose browser API can set no
    header, may carry one there."""
    assert peer.get("/status", params={"token": TOKEN}).status_code == 401


def test_a_websocket_to_a_ui_path_still_needs_the_token(peer) -> None:
    """The page's own files are served without one, which is for HTTP loads alone."""
    assert peer.get("/ui/").status_code == 200
    # Absolute: a bare path goes to the client's default host name, which is refused anyway.
    with (pytest.raises(WebSocketDisconnect) as ei,
          peer.websocket_connect("ws://127.0.0.1/ui/ws")):
        pass
    assert ei.value.code == 1008


def test_old_wrong_tokens_do_not_count_toward_a_lockout() -> None:
    """A mistyped token now and then, over months of uptime, is no guessing attack."""
    guard = _TokenGuard(app=None, token=TOKEN)
    now = 0.0
    for _ in range(3 * TOKEN_FAIL_MAX):
        now += TOKEN_FAIL_WINDOW_S + 1
        guard._register_failure("peer", now)
        assert not guard._locked_out("peer", now)
    # Positive control: the same number inside one window is.
    for _ in range(TOKEN_FAIL_MAX):
        guard._register_failure("peer", now)
    assert guard._locked_out("peer", now)


def test_a_full_failure_table_forgets_its_oldest_address() -> None:
    """Forgetting the newest would let a guesser push its own record out as it goes."""
    guard = _TokenGuard(app=None, token=TOKEN)
    step = TOKEN_FAIL_WINDOW_S / (10 * TOKEN_FAIL_TABLE_MAX)
    for i in range(TOKEN_FAIL_TABLE_MAX + 1):
        guard._register_failure(f"peer{i}", i * step)
    assert "peer0" not in guard._fails
    assert {"peer1", f"peer{TOKEN_FAIL_TABLE_MAX - 1}", f"peer{TOKEN_FAIL_TABLE_MAX}"} \
        <= guard._fails.keys()
