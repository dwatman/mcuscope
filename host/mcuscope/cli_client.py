"""The `mcu` CLI's HTTP side: Settings, the Client wrapper, and the exit-code map.

The SPEC 4 mapping from transport failures to exit codes is stated once here
(_daemon_errors) and every request policy - request, download, stream_text - routes
through it; `probe` does not, since for `mcu daemon` any transport failure means "not
running". Commands and follow loops live in cli.py.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

from . import __version__
from .cli_output import (
    FAILED_NOT_REFUSED,
    AtomicOut,
    daemon_error_kind,
    die,
    die_daemon,
    err,
)

if TYPE_CHECKING:
    import httpx

# httpx is imported inside the functions that use it: it costs about 40 ms of a ~190 ms
# CLI start, which `--help`, `--version` and `ai-guide` should not pay.

# httpx's package __init__ does `from ._main import main`, which pulls in click and 55
# `rich` modules nothing here calls: 37 ms of its 66 ms import. A None entry makes that
# import raise ImportError, the branch httpx already handles by substituting a stub
# main(). Set at module level, before any function imports httpx.
sys.modules.setdefault("httpx._main", None)

DEFAULT_URL = "http://127.0.0.1:8558"

# No backward compatibility before 1.0: a daemon older than this client is refused, since
# FastAPI drops a parameter or field it does not declare and answers 200 without it.
DAEMON_MIN_VERSION = __version__
# Sent by the daemon on every HTTP response and the WebSocket handshake (SPEC 3.4).
VERSION_HEADER = "X-Mcuscope-Version"
# The id `mcu daemon start` hands its child, echoed on every response (SPEC 3.4).
START_ID_HEADER = "X-Mcuscope-Start-Id"

# probe_status's status for a peer that accepted the connection and never answered.
HUNG = -1

# The start of the daemon's shutdown answer (server._SHUTDOWN_MSG), the one 503 that is exit 3.
SHUTDOWN_PREFIX = "daemon is shutting down"


@dataclass
class Settings:
    url: str
    json_out: bool
    port: str | None
    token: str | None = None
    # Where `url` came from: "flag", "env", "config" or "default" (SPEC 4).
    url_from: str = "flag"
    # The config's [server] host when `url` came from it: `0.0.0.0` is connected to on
    # 127.0.0.1 but keys the daemon's pid record by the host it binds.
    bind_host: str | None = None
    # Never through a proxy: a daemon of this machine, reached at an address that is not
    # loopback (cli_daemonctl._running_daemons).
    direct: bool = False

    def headers(self) -> dict[str, str]:
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}


def bypasses_proxy(url: str) -> bool:
    """True for a loopback url, which goes to the daemon whatever proxy the environment
    names. A proxy cannot reach this machine's loopback, so honouring HTTP_PROXY without a
    matching NO_PROXY read a running daemon as absent."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# A wildcard bind is reached on loopback.
_CONNECT_HOST = {"0.0.0.0": "127.0.0.1", "::": "::1"}


def server_url(host: str, port: int) -> str:
    """The url that reaches a daemon bound to host:port."""
    connect = _CONNECT_HOST.get(host, host)
    if ":" in connect:
        connect = f"[{connect}]"   # an IPv6 literal
    return f"http://{connect}:{port}"


def config_file(config_path: str | None = None) -> str:
    """The config file a daemon started here with `config_path` runs on: it, else
    MCUSCOPED_CONFIG, else the default one."""
    from .dirs import user_dir

    return os.path.expanduser(config_path or os.environ.get("MCUSCOPED_CONFIG") or os.path.join(
        user_dir("config"), "config.toml"))


def config_url(config_path: str | None, strict: bool = False) -> tuple[str, str] | None:
    """`(url, bind host)` from a config's [server] table, or None with no config file.

    `config_path` None is MCUSCOPED_CONFIG, else the default config. A file that cannot be
    read is warned about and skipped, or refused when `strict` (a start that would run on
    it): skipping probed the default address, where another daemon could answer.
    """
    path = config_file(config_path)
    if not os.path.isfile(path):
        return None
    from .config import ConfigError, load_config

    try:
        server = load_config(path, warnings=[]).server   # its warnings are the daemon's
    except ConfigError as exc:
        if strict:
            die(f"error: {exc}", 1)
        err(f"warning: {exc}; using {DEFAULT_URL}")
        return None
    return server_url(server.host, server.port), server.host


def resolve_url(
    flag: str | None, config_path: str | None = None, strict: bool = False,
) -> tuple[str, str, str | None]:
    """`(url, where it came from, bind host)`: --url, then MCUSCOPE_URL, then the config's
    [server] host and port, then the default (SPEC 4). `strict` as for config_url."""
    if flag:
        return flag.rstrip("/"), "flag", None
    env = os.environ.get("MCUSCOPE_URL")
    if env:
        return env.rstrip("/"), "env", None
    from_config = config_url(config_path, strict)
    if from_config is not None:
        return from_config[0], "config", from_config[1]
    return DEFAULT_URL, "default", None


def error_text(resp: httpx.Response) -> str:
    """The daemon's `{"error": ...}` envelope, or the raw body when it is not one."""
    try:
        body = resp.json()
    except (json.JSONDecodeError, ValueError):
        return resp.text
    # A bare JSON list or string is a valid body and has no .get; only a dict carries the
    # envelope, and anything else is reported verbatim rather than as an AttributeError.
    return body.get("error", resp.text) if isinstance(body, dict) else resp.text


def start_hint(s: Settings) -> str:
    """How to get a daemon, appended to "unreachable" when the address is the one `mcu
    daemon start` would serve (the config's, or the default).

    A --url or MCUSCOPE_URL names a daemon the user set up elsewhere; telling them to start
    a local one would be wrong advice.
    """
    if s.url_from not in ("config", "default"):
        return ""
    from .cli_daemonctl import running_elsewhere

    elsewhere = running_elsewhere(s)
    if elsewhere.ours is not None:
        return (f"; the daemon on this config is running at {elsewhere.ours.named()}: "
                "'mcu daemon restart' brings it to the address the config has now")
    if elsewhere.found:
        return (f"; running elsewhere: {elsewhere.named()}. Reach one with --url, or start this "
                "config's with 'mcu daemon start'")
    return "; start it with 'mcu daemon start' (or run 'mcuscoped')"


def die_bad_url(url: str, exc: Exception) -> NoReturn:
    """A url no daemon can be reached at is exit 3 (SPEC 4), wherever it is noticed.

    Three sites parse or hand over a url: the request wrapper, the CAN follow poll (which
    must not route its other failures through that wrapper, since it retries them) and the
    pid-file host/port split. They answered with three spellings of the same sentence.
    """
    die(f"bad daemon url {url!r}: {exc}", 3)


# The daemon's request field names (server.py bodies and queries) as the CLI spells them.
_CLI_FLAGS = {
    "timeout_ms": "--timeout", "min_window_ms": "--min-window", "last_ms": "--last-ms",
    "repeat_ms": "--repeat-ms", "fresh_ms": "--fresh-ms", "expect": "--expect",
    "forbid": "--forbid", "chan": "--chan",
    "match": "--match", "send": "--send", "eol": "--eol", "session": "--session",
    "port": "-p", "since_id": "--since-id", "since_ts": "--from", "until_ts": "--to",
    "limit": "--limit", "ms": "--ms", "baud": "--baud", "alias": "--alias",
    "serial_number": "--serial", "names": "--names", "bus": "--bus", "id": "--id",
    "deadband": "--deadband", "note": "--note", "before_ts": "--before-days",
    "id_from": "--id-from", "id_to": "--id-to", "dest": "DEST",
}
# Words of the daemon's other refusals that name its REST API, as the CLI has them.
_CLI_WORDS = {
    "see /plot/channels": "see 'mcu plot channels'",
    "format=candump has": "--candump has",
    "choose one with port=": "choose one with -p",
}
# `field: ...` or `field.3: ...` at the start of each `; `-joined part of a 422's text.
_FIELD_RE = re.compile(r"(^|; )([a-z_]+)((?:\.[0-9]+)?): ")


def cli_field_names(msg: str) -> str:
    """A 422's daemon field names as the CLI's flags: `timeout_ms: ...` as `--timeout: ...`,
    `forbid.16: ...` as `--forbid #17: ...`."""
    def sub(m: re.Match[str]) -> str:
        flag = _CLI_FLAGS.get(m[2], m[2])
        index = f" #{int(m[3][1:]) + 1}" if m[3] else ""
        return f"{m[1]}{flag}{index}: "
    return _FIELD_RE.sub(sub, msg)


# A release with an optional a/b/rc pre-release, [0-9] rather than \d (any Unicode digit).
_ORDERABLE_VERSION = re.compile(r"([0-9]+(?:\.[0-9]+)*)(?:(a|b|rc)([0-9]+))?")
_PRE_RANK = {"a": 0, "b": 1, "rc": 2, None: 3}   # 3: the release itself


def _version_key(text: str) -> tuple | None:
    """A sort key for `text`, pre-releases before their release; None if it has no order."""
    m = _ORDERABLE_VERSION.fullmatch(text) if len(text) <= 64 else None
    if m is None:
        return None
    release = [int(part) for part in m[1].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()   # 0.5 == 0.5.0
    return tuple(release), _PRE_RANK[m[2]], int(m[3] or 0)


def check_daemon_version(url: str, headers: Any) -> None:
    """Exit 1 unless the server at `url` is an mcuscope daemon of DAEMON_MIN_VERSION or newer.

    A version with no order (a dev or local build) passes only when it equals the CLI's:
    passing it would admit an older daemon, the hole this check closes.
    """
    version = headers.get(VERSION_HEADER)
    if version is None:
        die_daemon(f"error: {url} is not an mcuscope daemon (no version header), or is one older "
                   f"than {DAEMON_MIN_VERSION}")
    have, need = _version_key(version), _version_key(DAEMON_MIN_VERSION)
    if version != DAEMON_MIN_VERSION and (have is None or need is None or have < need):
        die_daemon(f"error: daemon at {url} is mcuscope {version}, this mcu needs "
                   f">= {DAEMON_MIN_VERSION}; run 'mcu daemon restart'. If this command sends or "
                   f"changes something, the old daemon may have done it already")


@contextlib.contextmanager
def _daemon_errors(s: Settings, still_up: Callable[[], bool] | None = None):
    """Map the transport failures of one daemon call onto the SPEC 4 exit codes.

    This mapping IS the exit-code contract, so it is stated once, for every request policy.
    `still_up` is for a streamed body, which a running daemon can only cut short to report a
    failure past the 200: it asks whether the daemon is still there.
    """
    import httpx

    url = s.url
    try:
        yield
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        die(f"daemon unreachable at {url}: {exc}{start_hint(s)}", 3)
    except httpx.TimeoutException as exc:
        # Connected, then no answer: a stuck daemon, not a timeout it reported. Exit 2 on
        # `cmd` means "the board did not answer", so this must not read as that.
        die_daemon(f"the daemon at {url} accepted the request but stopped answering: {exc}")
    except httpx.InvalidURL as exc:
        # Not an httpx.HTTPError subclass, so this once escaped as a raw traceback while
        # every neighbouring bad-url form was handled.
        die_bad_url(url, exc)
    except httpx.HTTPError as exc:
        if still_up is not None and still_up():
            die_daemon(f"the daemon at {url} is running but broke off its answer part way "
                       f"({exc}); see its log or 'mcu status' for the reason. A slow --match "
                       "pattern can do this")
        die(f"daemon unreachable at {url}: {exc}{start_hint(s)}", 3)
    except ValueError as exc:
        # Not every failure of a request is an HTTPError: httpx raises UnicodeEncodeError
        # (a ValueError) while encoding a header or a query it cannot put on the wire, and
        # that escaped every handler as a traceback and a crash log. The sibling policy
        # (Client.probe) already catches ValueError; this is the mapped half.
        die(f"cannot send request to {url}: {exc}", 1)


class Client:
    def __init__(self, s: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self.s = s
        # Substituted, not inspected: the tests supply a transport the way UpdateChecker
        # takes one, instead of standing up a threaded HTTP server to control a body. One
        # way in, so a whole-command run patches `open` rather than a second global.
        self._transport = transport

    def open(self) -> httpx.Client:
        """A fresh httpx client on this invocation's transport. Use as a context manager.

        Every response is checked against DAEMON_MIN_VERSION before anything reads it, a
        stream's headers before its body (`probe` excepted).
        """
        import httpx

        def check(response: httpx.Response) -> None:
            check_daemon_version(self.s.url, response.headers)

        verify: Any = None
        if self.s.url[:7].lower() == "http://":
            # Loading the CA bundle costs about 5 ms per client and fails on a stale
            # SSL_CERT_FILE, for a url that needs no certificate. This context trusts none,
            # so a TLS connection made with it by mistake fails.
            import ssl

            verify = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            # create_ssl_context reads SSL_CERT_FILE itself, which trust_env=False turns off.
            return httpx.Client(
                transport=self._transport, event_hooks={"response": [check]},
                verify=verify if verify is not None else httpx.create_ssl_context(),
                trust_env=not (self.s.direct or bypasses_proxy(self.s.url)))
        except (ImportError, OSError, ValueError) as exc:
            # A SOCKS proxy without its package, an unreadable SSL_CERT_FILE, a malformed
            # proxy url: the environment's fault, and no daemon was asked.
            die(f"cannot connect to {self.s.url}: {exc} (check the proxy variables and "
                "SSL_CERT_FILE)", 1)

    def request(
        self, method: str, path: str, timeout: float = 30.0, **kw: Any,
    ) -> httpx.Response:
        """Issue a request, mapping transport failures onto the SPEC 4 exit codes."""
        with _daemon_errors(self.s):
            with self.open() as http:
                return http.request(
                    method, self.s.url + path, timeout=timeout,
                    headers=self.s.headers(), **kw
                )
        raise AssertionError("unreachable")  # for type-checkers; die() always raises

    def probe(self, method: str, path: str, timeout: float = 2.0) -> Any:
        """A call to a daemon that is allowed to be absent: the body, or None on failure.

        The third policy beside `request` (map onto an exit code) and `download`. The
        `mcu daemon` subcommands question a process that may not be there, so a refused
        connection, an unparseable url and a non-JSON answer all mean "not running"
        rather than an error. InvalidURL is named explicitly because it is not an
        HTTPError subclass, and once escaped as a traceback where every other unusable
        url counted as absent.
        """
        return self.probe_status(method, path, timeout)[1]

    def probe_status(
        self, method: str, path: str, timeout: float = 2.0, body: Any = None,
    ) -> tuple[int, Any, Mapping[str, str]]:
        """`probe` with the HTTP status and headers beside the body: (0, None, {}) when
        nothing answered (its headers when the answer was not JSON), (HUNG, None, {}) when
        something accepted and never answered."""
        import httpx

        try:
            with self.open() as http:
                # Any daemon, an older one included: `mcu daemon stop` must reach the daemon
                # an upgrade replaces, and nothing here sends an option it could drop.
                http.event_hooks = {"response": []}
                r = http.request(
                    method, self.s.url + path, timeout=timeout, headers=self.s.headers(),
                    json=body,
                )
                try:
                    return r.status_code, r.json(), r.headers
                except ValueError:      # not a daemon's answer; its headers say whose
                    return 0, None, r.headers
        except httpx.ConnectTimeout:
            return 0, None, {}
        except httpx.TimeoutException:
            return HUNG, None, {}
        except (httpx.InvalidURL, httpx.HTTPError, json.JSONDecodeError, ValueError):
            return 0, None, {}

    def _still_up(self) -> bool:
        """Whether the daemon is there after it cut a stream. Asked twice: one that is stopping
        ends its exports up to 0.1 s before it stops accepting (server._ClosingStream)."""
        for pause in (0.0, 0.5):
            time.sleep(pause)
            code, _, headers = self.probe_status("GET", "/status")
            if code != HUNG and VERSION_HEADER not in headers:
                return False
        return True

    def fail(self, resp: httpx.Response) -> NoReturn:
        """Exit 1 with the daemon's error."""
        # The daemon names its REST routes and parameters; a CLI user has commands and flags.
        msg = error_text(resp)
        for rest, flag in _CLI_WORDS.items():
            msg = msg.replace(rest, flag)
        if resp.status_code == 503 and msg.startswith(SHUTDOWN_PREFIX):
            # A daemon shutting down under a long poll (/wait, /assert) answers 503 rather
            # than letting uvicorn cancel the handler into a generic 500. From the caller's
            # side that is "the daemon is not there", which SPEC 4 codes 3. Every other 503
            # (the subscriber cap) comes from a live daemon and stays 1.
            die(f"error: {msg}", 3)
        if resp.status_code == 422:
            # A body or query the daemon's validation refused: named by the CLI's flags.
            die(f"error: {cli_field_names(msg)}", 1, "usage")
        kind = daemon_error_kind(msg)
        if (kind == "daemon_error" and resp.status_code in (400, 413)
                and not FAILED_NOT_REFUSED.match(msg)):
            kind = "usage"                 # a request the daemon refused as malformed
        if kind == "ambiguous_port":
            msg += " (with -p)"            # the daemon lists the aliases itself
        die(f"error: {msg}", 1, kind)
        raise AssertionError("unreachable")  # for type-checkers; die() always raises

    def json_or_die(self, resp: httpx.Response) -> Any:
        if resp.status_code >= 400:
            self.fail(resp)
        try:
            return resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            # A proxy, a captive portal, or the wrong port answering 200 with non-JSON.
            # Report it as an error with an exit code, not as a JSONDecodeError traceback.
            die_daemon(f"malformed response from {self.s.url}: {exc}")

    def get(self, path: str, **kw: Any) -> Any:
        return self.json_or_die(self.request("GET", path, **kw))

    def post(self, path: str, body: dict[str, Any], **kw: Any) -> Any:
        return self.json_or_die(self.request("POST", path, json=body, **kw))

    def put(self, path: str, body: dict[str, Any], **kw: Any) -> Any:
        return self.json_or_die(self.request("PUT", path, json=body, **kw))

    def delete(self, path: str, **kw: Any) -> Any:
        return self.json_or_die(self.request("DELETE", path, **kw))

    def download(self, path: str, out_file: str, timeout: float = 300.0, **kw: Any) -> int:
        """Stream a binary response to a file. Returns bytes written.

        Streamed rather than buffered because the thing being downloaded is a database:
        a long run's export can be larger than it is polite to hold in memory twice.
        """
        out: AtomicOut | None = None
        try:
            with _daemon_errors(self.s, self._still_up), self.open() as http, http.stream(
                "GET", self.s.url + path, timeout=timeout, headers=self.s.headers(), **kw
            ) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self.fail(resp)
                written = 0
                # Whole or not at all: a truncated .db reads like a whole one.
                out = AtomicOut(out_file, "wb")
                for chunk in resp.iter_bytes():
                    out.fh.write(chunk)
                    written += len(chunk)
                out.commit()
                out = None
                return written
        except OSError as exc:
            die(f"cannot write {out_file}: {exc}", 1)
        finally:
            if out is not None:
                out.discard()
        raise AssertionError("unreachable")  # for type-checkers; die() always raises

    def stream_text(
        self, path: str, sink: Callable[[str], None], what: str = "output",
        timeout: float = 300.0, **kw: Any,
    ) -> None:
        """Stream a text response through `sink`, chunk by chunk.

        `/plot/export` is the one endpoint that can answer with a very large body (a long
        run's channel history), so it is consumed incrementally like a session export
        rather than materialised whole with `resp.text`. `what` names the destination in
        the write-error message.
        """
        try:
            with _daemon_errors(self.s, self._still_up), self.open() as http, http.stream(
                "GET", self.s.url + path, timeout=timeout, headers=self.s.headers(), **kw
            ) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self.fail(resp)
                for chunk in resp.iter_text():
                    sink(chunk)
        except BrokenPipeError:
            raise                        # handled in cli.main(): the reader closed the pipe
        except OSError as exc:
            die(f"cannot write {what}: {exc}", 1)
