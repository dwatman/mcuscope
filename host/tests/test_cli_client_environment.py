"""What the environment does to the client: proxies, certificates, a token from a file (SPEC 4)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from mcuscope import cli
from mcuscope.cli_client import VERSION_HEADER, Client, Settings, bypasses_proxy
from tests.support import DEAD, STATUS, VERSION_HEADERS, canned


@pytest.fixture
def no_proxy_vars(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def daemon_url(no_proxy_vars):
    """A real listener on loopback that answers every GET as /status."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:   # noqa: N802 - the library's name
            body = json.dumps(STATUS).encode()
            self.send_response(200)
            self.send_header(VERSION_HEADER, VERSION_HEADERS[VERSION_HEADER])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    t.join()
    srv.server_close()


@pytest.mark.parametrize(("name", "value"), [
    ("HTTP_PROXY", DEAD), ("ALL_PROXY", DEAD), ("ALL_PROXY", "socks5://127.0.0.1:1"),
])
def test_a_loopback_daemon_is_reached_past_any_proxy(
    daemon_url, monkeypatch, capsys, name, value,
) -> None:
    monkeypatch.setenv(name, value)
    rc = cli.main(["--url", daemon_url, "daemon", "status"])
    out, err = capsys.readouterr()
    assert rc == 0, err
    assert out.startswith("running:")


def test_a_remote_daemon_still_goes_through_the_proxy(daemon_url, monkeypatch, capsys) -> None:
    """Positive control: `daemon_url` stands in for the proxy of a name nothing resolves."""
    monkeypatch.setenv("HTTP_PROXY", daemon_url)
    rc = cli.main(["--url", "http://bench.invalid:8558", "daemon", "status"])
    assert rc == 0, capsys.readouterr()


@pytest.mark.parametrize(("url", "direct"), [
    ("http://127.0.0.1:8558", True), ("http://127.1.2.3:1", True), ("http://[::1]:8558", True),
    ("http://LocalHost:8558", True), ("https://localhost", True),
    ("http://192.168.1.5:8558", False), ("http://127.example.com", False),
    ("http://[::1", False), ("127.0.0.1:8558", False),
])
def test_only_loopback_bypasses_the_proxy(url, direct) -> None:
    assert bypasses_proxy(url) is direct


@pytest.mark.parametrize(("url", "proxy"), [
    ("http://127.0.0.1:1", None), ("http://bench.invalid:1", True),
])
def test_the_live_follow_uses_the_same_rule(monkeypatch, url, proxy) -> None:
    import typer
    import websockets

    asked = []

    def connect(ws_url, **kw):
        asked.append(kw["proxy"])
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(websockets, "connect", connect)
    with pytest.raises(typer.Exit):
        cli._follow_ws(Settings(url=url, json_out=False, port=None), [], None)
    assert asked == [proxy]


def test_a_stale_ssl_cert_file_does_not_matter_to_an_http_url(
    daemon_url, monkeypatch, tmp_path, capsys,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "gone.pem"))
    assert cli.main(["--url", daemon_url, "status"]) == 0, capsys.readouterr().err


def test_an_http_url_loads_no_certificates(no_proxy_vars, monkeypatch) -> None:
    """The mechanism of the time saved: the CA bundle is loaded for https alone."""
    import ssl

    loaded = []
    real = ssl.SSLContext.load_verify_locations

    def load(self, *args, **kw):
        loaded.append(1)
        return real(self, *args, **kw)

    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", load)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    Client(Settings(url="http://127.0.0.1:1", json_out=False, port=None)).open().close()
    assert loaded == []
    Client(Settings(url="https://127.0.0.1:1", json_out=False, port=None)).open().close()
    assert loaded, "the probe never saw a load"


@pytest.mark.parametrize(("url", "name", "value"), [
    ("http://bench.invalid:8558", "ALL_PROXY", "nonsense://127.0.0.1:1"),
    ("https://bench.invalid:8558", "SSL_CERT_FILE", __file__),   # exists, holds no certificate
])
def test_a_client_the_environment_breaks_is_an_exit_code_not_a_traceback(
    no_proxy_vars, monkeypatch, capsys, url, name, value,
) -> None:
    monkeypatch.setenv(name, value)
    rc = cli.main(["--json", "--url", url, "status"])
    out, err = capsys.readouterr()
    assert rc == 1, err
    assert json.loads(out)["exit_code"] == 1
    assert "check the proxy variables" in err


@pytest.mark.parametrize("token", ["abc\r", "abc\n", "a\tb", " abc"])
def test_a_token_that_cannot_be_a_header_is_bad_usage(monkeypatch, capsys, token) -> None:
    """It read as "daemon unreachable", exit 3, with the daemon up."""
    monkeypatch.setenv("MCUSCOPE_TOKEN", token)
    assert cli.main(["status", "--url", DEAD]) == 1
    assert "no line ending" in capsys.readouterr().err


def test_a_token_with_an_inner_space_is_sent(monkeypatch, capsys) -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json=STATUS)

    canned(monkeypatch, handler)
    assert cli.main(["--token", "a b", "status", "--url", DEAD]) == 0, capsys.readouterr().err
    assert seen[0] == "Bearer a b"
