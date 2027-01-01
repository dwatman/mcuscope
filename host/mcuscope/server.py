"""FastAPI REST + WebSocket app (SPEC 3.4) and app assembly (lifespan wiring).

`create_app(config)` builds the app with a lifespan that starts the Store, attaches
autoconnect ports, and tears everything down on shutdown. Endpoints reach shared state
through `request.app.state` (store, ports, config, start_time).
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import heapq
import hmac
import ipaddress
import itertools
import json
import logging
import math
import mimetypes
import os
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
from collections.abc import Awaitable, Callable, Container, Coroutine, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple
from urllib.parse import parse_qs

# Third-party `regex`, not stdlib `re`, for every user-supplied pattern: it releases the
# GIL while matching and honours a timeout. See store._make_regexp.
import anyio
import regex
from fastapi import Depends, FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as PathParam  # aliased: `Path` here is pathlib's
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import HTTPConnection
from starlette.staticfiles import NotModifiedResponse

from . import __version__, disconnects, pjstream
from . import protocol as p
from .config import (
    ALIAS_RE,
    MAX_BAUD,
    MAX_DB_BYTES_MAX,
    MAX_DEVICE_LEN,
    MAX_SERIAL_LEN,
    MIN_DB_CAP_BYTES,
    MIN_SESSIONS_MAX,
    RETENTION_DAYS_MAX,
    Config,
    ConfigConflict,
    ConfigError,
    HeldPorts,
    PortConfig,
    ServerConfig,
    StorageConfig,
    check_host,
    config_dir,
    control_char_field,
    default_config_path,
    load_config,
    read_config,
    resolve_db_path,
    save_plotjuggler,
    save_ports,
    save_server,
    save_storage,
    save_update,
)
from .disconnects import Disconnect, LinkDown
from .link import Link
from .protocol import MAX_MATCH_LEN, MAX_MS, MAX_TIMEOUT_MS
from .render import fmt_line, fmt_local, same_day, without_sgr
from .serial_link import (
    PLOT_DEF_LOOKBACK,
    TX_ROW_WAIT_S,
    CaptureHeld,
    PortDropped,
    PortError,
    PortManager,
    RxMark,
    SerialPort,
    cached_comports,
    learn_stored_plot_defs,
    validate_device,
)
from .store import (
    CAN_IDS_MAX,
    DAEMON_START_ROW,
    DAEMON_STOP_ROW,
    MATCH_BUDGET_S,
    MATCH_TIMEOUT_S,
    READ_STOPPED_MSG,
    STOP_FLUSH_S,
    AmbiguousSession,
    CaptureLocked,
    CaptureMark,
    CaptureUnreadable,
    MatchBudgetExceeded,
    PatternTooLarge,
    ReadBudgetExceeded,
    ReadStopped,
    Store,
    StoreError,
    compile_user_regex,
    disk_full_advice,
    fold_breaks,
    session_name_refusal,
    wait_for,
)
from .update_check import UpdateChecker, in_daemon_thread

log = logging.getLogger("mcuscope.server")

# Most id ranges in one /can/frames `id`: each is a term of one SQL OR, whose depth is bounded.
MAX_CAN_RANGES = 100
# Most patterns accepted on one /assert call. Each pattern costs a query (retrospective)
# or a per-line search (live), so the count is bounded like the pattern length is.
MAX_ASSERT_PATTERNS = 16
# /plot/channels lists at most this many, the most recently sampled first to stay.
PLOT_CHANNELS_MAX = 1000


# Ceilings for every integer parameter that is not clamped (SPEC 3.3.1). A Python int is
# arbitrary precision, so an unbounded one reached either a float conversion or a SQLite
# bind and raised OverflowError there: a 500 with a traceback for the caller's own bad
# input. Ids are the SQLite INTEGER range; the ms ceiling is protocol.MAX_MS.
MAX_LINE_ID = 2**63 - 1
MIN_LINE_ID = -(2**63)   # `since_id` is a cursor, so below every row is legal down to here
# What the web UI draws of one kind, charts or lanes (SPEC 9.2), so what one request may ask for.
MAX_HISTORY_NAMES = 64
MAX_DECIMATE = 10**9

# How far into the future a purge `before_ts` may sit before it is refused. Small enough
# that only clock skew fits, because "older than T" with T in the future is a full wipe.
PURGE_FUTURE_SKEW_S = 60.0

# Most rows coalesced into one /ws frame. Bounds frame size (and the json.dumps behind
# it) while still collapsing a burst into a single write.
WS_BATCH_MAX = 500

# Idle keepalive interval for /ws. A subscriber whose client vanished without closing the
# TCP connection (LAN drop, laptop sleep, a killed browser) is only detected when a write
# to it fails, and on a quiet capture there may be no write for hours - until then its
# queue, its handler task and its fan-out slot are all still held. Writing an empty frame
# on an idle timer keeps that detection bounded by the network's own timeouts instead of
# by whether the target happens to be talking.
WS_KEEPALIVE_S = 20.0


def _enable_ws_backpressure() -> None:
    """Make `await websocket.send_text(...)` block once the peer stops reading.

    uvicorn's websockets-sansio protocol (what ws="auto" selects whenever websockets is
    installed) writes every frame straight to the asyncio transport, and gates its ASGI
    send on a `writable` Event that nothing ever clears: it defines no pause_writing or
    resume_writing, so the transport's high-water mark calls asyncio.Protocol's no-op.
    A client that stops reading then applies no backpressure at all - the /ws pump drains
    the subscriber queue as fast as rows arrive into an unbounded transport buffer, so
    drop-oldest never engages, no gap is announced and the daemon grows by the whole
    backlog (measured 2026-08-09: 1.34 MB of transport buffer for one stalled client after
    20k rows, with ws_dropped 0 and the queue empty; the keepalive ping does not shed it,
    because transport.close() cannot flush past the stalled peer).

    Wiring the two callbacks to the Event they already gate on restores the intended chain:
    transport over its high-water mark -> ASGI send blocks -> pump stops -> subscriber queue
    fills -> store sheds the oldest and counts it -> gap announced in-band on drain. Memory
    per connection is then the asyncio default 64 KiB write buffer plus the queue. A client
    that keeps up never reaches the high-water mark and is untouched.
    """
    try:
        from uvicorn.protocols.websockets.websockets_sansio_impl import (
            WebSocketsSansIOProtocol as proto,
        )
    except ImportError:   # a build without that impl (wsproto): nothing to wire
        log.warning("uvicorn has no websockets_sansio_impl: WS backpressure shedding is off")
        return
    if "pause_writing" in vars(proto):   # a uvicorn that does its own flow control wins
        return
    # `writable` is an instance attribute, so the class cannot be asked; the constructor
    # naming it is the closest thing to a check that it exists to gate on.
    code = getattr(proto.__init__, "__code__", None)
    if code is None or "writable" not in code.co_names:
        log.warning("uvicorn WebSocketsSansIOProtocol has no writable event: "
                    "WS backpressure shedding is off")
        return

    def pause_writing(self) -> None:
        self.writable.clear()

    def resume_writing(self) -> None:
        self.writable.set()

    proto.pause_writing = pause_writing
    proto.resume_writing = resume_writing


def _tolerate_closing_ws() -> None:
    """Keep a /ws client that is leaving from crashing the daemon's stop.

    A client that stopped reading and then closed leaves its connection half closed until the
    write buffer drains. uvicorn's shutdown sends every open connection a close frame, and
    websockets raises InvalidState for such a one (uvicorn 0.50 to 0.54 also fail an assertion on
    a refused handshake). That escaped from the server's shutdown, so the
    lifespan finaliser never ran: rows not yet stored were lost and no `daemon stop` was written.
    """
    try:
        from uvicorn.protocols.websockets.websockets_sansio_impl import (
            WebSocketsSansIOProtocol as proto,
        )
    except ImportError:   # as above: another impl
        return
    if proto.shutdown.__module__ == __name__:   # create_app ran before in this process
        return
    original = proto.shutdown

    def shutdown(self) -> None:
        try:
            original(self)
        except Exception:   # whatever it is, one connection must not cost the clean stop
            self.transport.abort()   # nobody reads it: a close would wait on its full buffer

    proto.shutdown = shutdown


# Failed-token rate limiting (see _TokenGuard): after TOKEN_FAIL_MAX wrong tokens from one
# client address within TOKEN_FAIL_WINDOW_S, further attempts from that address are refused
# for TOKEN_LOCKOUT_S without even comparing, throttling online brute force to a rate at
# which any realistic token is unguessable. The web UI prompts at most 3 times, so a
# legitimate typo never comes near the limit.
TOKEN_FAIL_MAX = 10
TOKEN_FAIL_WINDOW_S = 60.0
TOKEN_LOCKOUT_S = 60.0
TOKEN_FAIL_TABLE_MAX = 1024  # prune stale per-address records past this many entries

# -- request bodies -------------------------------------------------------------------


def _url_grammar(pattern: str, what: str) -> BeforeValidator:
    """A query or path parameter's own grammar, checked on the raw text before pydantic's
    lax parse, which reads `+2`, ` 3 `, `1_0` and `3.0` as ints and `yes`/`on` as true.
    ASCII, or `(?i:inf)` also admits U+0131 and U+0130."""
    rx = re.compile(pattern, re.ASCII)

    def check(value: Any) -> Any:
        if isinstance(value, str) and not rx.fullmatch(value):
            # Not ValueError, which pydantic words as "Value error, must be ...".
            raise PydanticCustomError("url_grammar", f"must be {what}")
        return value

    return BeforeValidator(check)


# Query and path parameter types (SPEC 3.4). Bounds stay on each parameter's Query(); a
# `-` only where a negative means something (a cursor, or a documented floor).
UrlUInt = Annotated[int, _url_grammar(r"[0-9]{1,20}", "ASCII digits")]
UrlInt = Annotated[int, _url_grammar(r"-?[0-9]{1,20}", "ASCII digits with an optional -")]
# The non-finite words pass here so `_check_window` answers them with SPEC 3.4's 400.
UrlFloat = Annotated[
    float,
    _url_grammar(r"-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]{1,4})?|(?i:-?(?:inf|infinity|nan))",
                 "an ASCII decimal number"),
]
UrlBool = Annotated[bool, _url_grammar("true|false|1|0", "true, false, 1 or 0")]


_SURROGATE_RE = re.compile("[\ud800-\udfff]")


class _Body(BaseModel):
    """Every request body. An unknown field is a 422 naming it, not dropped: a misspelled
    `session` or `timeout_ms` would otherwise answer over a window the caller did not select
    (SPEC 3.4). Strict: `{"ms": true}` is not a 1 ms break and `"yes"` is not true; a JSON
    integer still fills a float field."""

    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*", mode="before")
    @classmethod
    def _encodable(cls, value: Any) -> Any:
        """Refuse a lone surrogate (`"\\ud800"`), which SQLite and a UTF-8 answer both raise
        on. Pydantic does so itself only for a field with a bound or a pattern."""
        for item in value if isinstance(value, list) else (value,):
            if isinstance(item, str) and _SURROGATE_RE.search(item):
                raise PydanticCustomError("lone_surrogate", "must not hold a lone surrogate")
        return value


# The line ending appended to an outgoing line. A closed domain like SendMode below, and
# declared for the same reason: an unrecognised value must be a 422, never a silent LF.
# `None` on a request body means "the port's configured default".
Eol = Literal["none", "lf", "crlf"]


class PortAttach(_Body):
    alias: str = Field(pattern=ALIAS_RE.pattern)
    device: str | None = Field(default=None, max_length=MAX_DEVICE_LEN)
    serial_number: str | None = Field(default=None, max_length=MAX_SERIAL_LEN)
    baud: int = Field(default=115200, gt=0, le=MAX_BAUD)
    eol: Eol = PortConfig.eol
    identify: bool = True
    held: bool = False      # attach without opening, as POST /ports/{alias}/disconnect leaves it


class SendBody(_Body):
    port: str | None = None
    line: str
    eol: Eol | None = None


class CmdBody(_Body):
    port: str | None = None
    cmd: str
    timeout_ms: int = Field(default=1000, gt=0, le=MAX_TIMEOUT_MS)
    eol: Eol | None = None


class BreakBody(_Body):
    port: str | None = None
    # Bounded both ways: a 0 ms break is not a break, and an unbounded one parks a worker
    # thread (and the port's raw lock) for as long as the caller names. 2 s is far past
    # any receiver's break-detect threshold.
    ms: int = Field(default=250, ge=1, le=2000)


# The two closed domains a request can name. Declared rather than compared, because both
# were compared: `send_mode` was only ever tested `== "raw"`, so any other value silently
# sent as a *command* instead of failing, and `chan` was matched by equality against stored
# rows, so an unknown one simply never matched and the caller burned its whole timeout to be
# told "no match" rather than "no such channel". The primary consumer here is an agent, and
# a plausible negative answer to a typo is worse than an error (SPEC 3.4, and the `chan`
# domain is the one the lines table already CHECKs).
SendMode = Literal["cmd", "raw"]
Chan = Literal["debug", "cmd", "resp", "event", "marker", "sys"]


class WaitBody(_Body):
    port: str | None = None
    match: str
    timeout_ms: int = Field(default=2000, gt=0, le=MAX_TIMEOUT_MS)
    send: str | None = None
    send_mode: SendMode = "cmd"
    eol: Eol | None = None   # applies to `send`; None is the port default
    chan: Chan | None = None
    since: str = "now"  # only "now" is defined (SPEC 3.4); anything else is rejected
    # Look through the stored lines above this id first, then go on live.
    since_id: int | None = Field(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID)
    # Resend `send` every N ms until the match. Deliberately not a Field bound: an
    # out-of-range value gets a 400 naming the bound it broke (the ceiling is timeout_ms,
    # which a Field cannot see), not a 422 the caller has to decode.
    repeat_ms: int | None = None
    # A match that was already there this many ms before the window answers `stale`.
    fresh_ms: int | None = Field(default=None, gt=0, le=MAX_TIMEOUT_MS)


class AssertBody(_Body):
    port: str | None = None
    expect: list[str] = Field(default_factory=list, max_length=MAX_ASSERT_PATTERNS)
    forbid: list[str] = Field(default_factory=list, max_length=MAX_ASSERT_PATTERNS)
    # 0 means retrospective: judge lines already captured. > 0 opens a live window.
    timeout_ms: int = Field(default=0, ge=0, le=MAX_TIMEOUT_MS)
    # Hold a live window open this long even once every expectation is met, so a forbid
    # is judged over a stated span rather than however long the expects happened to take.
    min_window_ms: int = Field(default=0, ge=0, le=MAX_TIMEOUT_MS)
    send: str | None = None
    send_mode: SendMode = "cmd"
    eol: Eol | None = None   # applies to `send`; None is the port default
    chan: Chan | None = None
    session: str | None = None   # retrospective scope
    last_ms: int | None = Field(default=None, gt=0, le=MAX_MS)
    # Judge from the line after this id, in either mode: stored lines first, then live ones.
    since_id: int | None = Field(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID)
    # A window that checked no lines answers `empty`, not a vacuous `pass`; true restores it.
    allow_empty: bool = False
    # A window with a hole in it answers `incomplete`; true judges it anyway.
    allow_dropped: bool = False
    # Accept one disconnect: a board whose own USB is the port drops it at a planned reset.
    expect_reset: bool = False
    # A pass whose expected line was already there this many ms before the window is `stale`.
    fresh_ms: int | None = Field(default=None, gt=0, le=MAX_TIMEOUT_MS)


class PurgeBody(_Body):
    session: str | None = None
    before_ts: float | None = None
    id_from: int | None = Field(default=None, ge=1, le=MAX_LINE_ID)
    id_to: int | None = Field(default=None, ge=1, le=MAX_LINE_ID)
    all: bool = False
    dry_run: bool = False


def _stripped(v: str) -> str:
    """A text field's validator: stripped with str.strip, refused when that leaves nothing."""
    v = v.strip()
    if not v:
        raise ValueError("must not be blank")
    return v


def _space_stripped(v: str) -> str:
    """Marker text as stored: breaks folded, then only U+0020 is space (SPEC 2.5)."""
    v = fold_breaks(v).strip(" ")
    if not v:
        raise ValueError("must not be blank")
    return v


def _not_an_id(name: str) -> str:
    if refusal := session_name_refusal(name):
        raise ValueError(refusal)
    return name


class MarkerBody(_Body):
    port: str | None = None
    # Bounded like SessionBody.note. Unbounded, a handful of loopback requests could write
    # megabytes each straight into the capture, and the size cap that would eventually
    # reclaim it is opt-in and off by default.
    # Stripped of U+0020 only (SPEC 2.5) and refused when blank, as the web UI does, so
    # every client stores the same text for the same input (SPEC 3.4).
    text: Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_space_stripped)]


class SessionBody(_Body):
    # min_length judges the name before it is stripped, so "   " passed and was stored as
    # an empty name. Stripped here, with str.strip, the same whitespace the store sees.
    name: Annotated[str, Field(min_length=1, max_length=128), AfterValidator(_stripped),
                    AfterValidator(_not_an_id)]
    note: str = Field(default="", max_length=1024)


class SessionStopBody(_Body):
    # Stop only if this session is the running one; omitted, stop whichever runs.
    id: int | None = Field(default=None, ge=1, le=MAX_LINE_ID)


class ConfigServerBody(_Body):
    # On every PUT /config/* body: the GET /config revision the edit was based on (SPEC 3.3.1).
    revision: str | None = None
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)


class ConfigStorageBody(_Body):
    revision: str | None = None
    db_path: str = Field(default="", max_length=1024)
    # The loader's bounds (config.py), so a value the file holds can always be sent back.
    retention_days: int = Field(ge=1, le=RETENTION_DAYS_MAX)
    # 0 disables the size cap; the MIN_DB_CAP_BYTES floor above 0 is checked by the handler.
    max_db_bytes: int = Field(default=0, ge=0, le=MAX_DB_BYTES_MAX)
    min_sessions: int = Field(default=StorageConfig.min_sessions, ge=0, le=MIN_SESSIONS_MAX)
    auto_session: bool = StorageConfig.auto_session


class ConfigUpdateBody(_Body):
    revision: str | None = None
    check: bool


class PlotJugglerBody(_Body):
    """PUT /plotjuggler (runtime, SPEC 3.7): dest omitted means keep the current one."""
    enabled: bool
    dest: str | None = Field(default=None, min_length=1, max_length=255)


class ConfigPlotJugglerBody(_Body):
    revision: str | None = None
    enabled: bool
    dest: str = Field(min_length=1, max_length=255)


class ConfigPortEntry(_Body):
    alias: str = Field(pattern=ALIAS_RE.pattern)
    device: str | None = Field(default=None, max_length=MAX_DEVICE_LEN)
    serial_number: str | None = Field(default=None, max_length=MAX_SERIAL_LEN)
    baud: int = Field(default=115200, gt=0, le=MAX_BAUD)
    autoconnect: bool = True
    identify: bool | None = None   # omitted: keep the saved value for this alias
    eol: Eol | None = None          # same


class ConfigPortsBody(_Body):
    revision: str | None = None
    ports: list[ConfigPortEntry] = Field(max_length=64)


def _refuse_undeclared_query(conn: HTTPConnection) -> None:
    """422 on a query parameter the route does not declare (FastAPI drops one silently).

    `/lines?chans=sys` otherwise answered every channel, and a newer client's bound sent to
    an older daemon vanished the same way (class 53). The WebSocket (whose `token` the token
    guard reads) and the root redirect are left alone.
    """
    route = conn.scope.get("route")
    if conn.scope["type"] != "http" or route is None or route.path == "/":
        return
    declared = {param.alias for param in route.dependant.query_params}
    unknown = sorted(set(conn.query_params) - declared)
    if unknown:
        raise StarletteHTTPException(
            422, _error_list([f"{_excerpt(name)}: unknown query parameter" for name in unknown])
        )


def auto_session_name() -> str:
    """Name for a session the daemon opens for its own run.

    Local time, sortable, and free of characters that would need quoting when it is passed
    back as `--session`. The `auto-` prefix keeps these distinguishable at a glance from
    anything a person named.
    """
    return time.strftime("auto-%Y-%m-%d_%H-%M-%S", time.localtime())


# -- app assembly ---------------------------------------------------------------------

PJ_START_WAIT_S = 1.0   # how long startup waits for the configured PlotJuggler name


async def _start_plotjuggler(app: FastAPI) -> None:
    """Enable the configured stream, or record in `config_warnings` why it is off."""
    pj: pjstream.PlotJugglerStreamer = app.state.pj
    try:
        # Resolved once ahead of the lock: a dead resolver must not hold up config saves.
        await in_daemon_thread(pjstream._resolve, pj.dest)
        async with app.state.config_write_lock:
            await in_daemon_thread(pj.configure, True)
    except (ValueError, OSError) as exc:
        msg = f"plotjuggler: cannot enable for {pj.dest!r}: {exc}"
        log.warning("%s", msg)
        app.state.config_warnings.append(msg)


def create_app(
    config: Config,
    config_path: str | os.PathLike[str] | None = None,
    shutdown_cb: Callable[[], None] | None = None,
    open_link_fn: Callable[[str, int], Link] | None = None,
    config_warnings: list[str] | None = None,
    start_id: str | None = None,
    saved_server: ServerConfig | None = None,
    held_ports: HeldPorts = HeldPorts(),  # noqa: B008 - frozen
) -> FastAPI:
    """Build the app. `shutdown_cb`, when given, makes POST /shutdown live: the real
    daemon passes a callback that ends the process; without one (tests, embedding)
    the endpoint answers with an error instead of killing the host process.

    `open_link_fn` is how every port obtains its transport, defaulting to opening the
    device with pyserial. `mcuscoped --sim` passes the simulator's, so the demo needs no
    loopback socket; the test harness passes one for the same reason.

    `saved_server` is `[server]` as the config file held it, before `--host`/`--port`
    overrode it for this run (default: `config.server`, nothing overridden); see
    `_server_restart_required`.

    `held_ports` are the configured ports to attach without opening: those `mcu daemon restart`
    found released (SPEC 3.4).

    `start_id`, the id `mcu daemon start` handed this daemon, is echoed on every response.
    """
    _enable_ws_backpressure()
    _tolerate_closing_ws()
    identity = [*_VERSION_HEADERS]
    if start_id is not None:
        identity.append((START_ID_HEADER.lower().encode(), start_id.encode()))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        store = Store(resolve_db_path(config))
        # The daemon sets the capture lock before serving; tests and embedders hold none.
        lock = getattr(app.state, "capture_lock", None)
        if lock is not None:
            store.add_tick_check(lock.verify)
        await store.start(
            config.storage.retention_days,
            config.storage.max_db_bytes,
            config.storage.min_sessions,
        )
        # Everything after store.start() runs under the try, so a failure *during* startup
        # still tears the store down. It used to open immediately before the yield, so an
        # exception in between (a full or read-only disk on the first add_line, an
        # OperationalError from start_session) left the writer task, the retention task and
        # the SQLite connection running with nothing to stop them.
        ports: PortManager | None = None
        checker: UpdateChecker | None = None
        pj: pjstream.PlotJugglerStreamer | None = None
        pj_start: asyncio.Task | None = None
        try:
            # The loader's warnings for `config`, logged once by the caller (GET /status),
            # plus what startup itself could not apply.
            app.state.config_warnings = list(config_warnings or [])
            # Serializes read-modify-write config saves (SPEC 3.3.1).
            app.state.config_write_lock = asyncio.Lock()
            # PlotJuggler stream (SPEC 3.7), created before the manager so every port
            # it builds carries it. A bad configured dest only warns, and a resolver slower
            # than PJ_START_WAIT_S finishes in the background: the capture does not depend
            # on the viewer.
            pj = pjstream.PlotJugglerStreamer(dest=config.plotjuggler.dest)
            app.state.pj = pj
            if config.plotjuggler.enabled:
                pj_start = asyncio.create_task(_start_plotjuggler(app))
                await asyncio.wait({pj_start}, timeout=PJ_START_WAIT_S)
            app.state.pj_start = pj_start
            ports = PortManager(store, loop, open_link_fn=open_link_fn, pj=pj)
            app.state.store = store
            app.state.ports = ports
            app.state.config = config
            app.state.saved_server = saved_server or replace(config.server)
            app.state.config_path = (
                Path(config_path) if config_path else default_config_path()
            )
            # Serializes stop + automatic reopen: the store's lock covers neither the
            # "is it mine to stop?" check nor the session opened after the stop.
            app.state.session_stop_lock = asyncio.Lock()
            app.state.shutdown_cb = shutdown_cb
            app.state.start_time = time.time()
            # Session export/bundle builds in flight, and their temp files not yet removed.
            app.state.export_builds = 0
            app.state.export_waiters = 0               # `wait=1` requests parked on a full pool
            app.state.export_freed = asyncio.Event()   # set when a build frees its slot
            app.state.export_files = set()
            # The file the capture lock holds, whatever spelling the config used.
            app.state.db_realpath = await asyncio.to_thread(
                _db_realpath, resolve_db_path(config)
            )
            app.state.export_key = _export_key(app.state.db_realpath)
            await asyncio.to_thread(
                _sweep_export_orphans, app.state.db_realpath, app.state.export_key
            )
            # Release check (SPEC 3.6): one call here, then one per `GET /status`; see
            # update_check for why there is no timer.
            checker = UpdateChecker(enabled=config.update.check)
            app.state.update_checker = checker
            checker.maybe_check()
            try:
                await store.add_line(
                    ts=time.time(), port="", dir="-", chan="sys", seq=None, raw=DAEMON_START_ROW
                )
            except StoreError as exc:
                # A full disk opens fine and fails here, on the first commit.
                path = resolve_db_path(config)
                raise CaptureUnreadable(f"cannot write capture {path}: {exc}"
                                        f"{disk_full_advice(exc, path)}") from None
            open_session = store.active_session()
            if open_session is not None and not open_session["auto"]:
                # A named run outlives the daemon process: a restart mid-bench (config
                # change, upgrade) used to close it silently and file everything after
                # under an automatic session. Auto sessions are per daemon run and are
                # not resumed; Store.start() has already closed a crashed run's automatic one.
                log.info("resuming session %s", open_session["name"])
                await store.add_line(
                    ts=time.time(), port="", dir="-", chan="sys", seq=None,
                    raw=f"resuming session: {open_session['name']}",
                )
            elif config.storage.auto_session:
                await store.start_session(auto_session_name(), auto=True)
            for pc in config.ports:
                if pc.autoconnect:
                    try:
                        await ports.attach(
                            pc.alias, pc.device, pc.baud, pc.serial_number,
                            pc.identify, pc.eol, held=pc in held_ports, resolve=False,
                        )
                    except PortError as exc:
                        # One bad config entry must not abort startup: log it, record a
                        # sys row, and keep serving with the remaining ports.
                        log.error("autoconnect %s failed: %s", pc.alias, exc)
                        await store.add_line(
                            ts=time.time(), port="", dir="-", chan="sys", seq=None,
                            raw=f"autoconnect {pc.alias} failed: {exc}",
                        )
            yield
        finally:
            # Every step here is suppressed, because each one is the thing standing between
            # a failure in the step before it and store.stop(). An exception out of a port
            # detach used to skip the store shutdown entirely, leaking the writer task, the
            # retention task and the connection, and losing the daemon-stop row.
            if checker is not None:
                with suppress(Exception):
                    await checker.aclose()
            if pj_start is not None:
                pj_start.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await pj_start
            if pj is not None:
                with suppress(Exception):
                    pj.close()
            if ports is not None:
                with suppress(Exception):
                    await ports.stop_all()
            # A build whose handler the graceful-shutdown cap cancelled (and so abandoned)
            # may still be writing.
            with suppress(Exception):
                live = app.state.export_files
                await asyncio.to_thread(
                    lambda: [_remove_export_file(path, live) for path in list(live)]
                )
            # Close the run before the daemon-stop row, so a session spans exactly the
            # time the daemon was up rather than trailing past its own shutdown notice.
            # Only an automatic session belongs to this daemon run; a named one stays open
            # and is resumed by the next start (see startup above).
            async def end_run() -> None:
                with suppress(Exception):
                    active = store.active_session()
                    if active is not None and active["auto"]:
                        await store.stop_session()
                with suppress(Exception):
                    await store.add_line(
                        ts=time.time(), port="", dir="-", chan="sys", seq=None,
                        raw=DAEMON_STOP_ROW,
                    )

            # Both wait on a commit, which another process's write lock puts off for as long
            # as it is held. Without the rows the next start closes the session and says the
            # stop was not clean, which is then true.
            give_up = loop.time() + STOP_FLUSH_S
            with suppress(Exception):
                await asyncio.wait_for(end_run(), STOP_FLUSH_S)
            await store.stop(max(give_up - loop.time(), STOP_FLUSH_S / 10))

    app = FastAPI(
        title="mcuscoped", version=__version__, lifespan=lifespan,
        # The documentation pages load a script from a CDN into the daemon's own origin.
        docs_url=None, redoc_url=None,
        dependencies=[Depends(_refuse_undeclared_query)],
    )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # A sentence naming the field, not `str(exc.errors())`, which is a Python repr of a
        # list of dicts: it does contain the field name, buried in `'loc': ('body', 'chan')`
        # among quoting an agent then has to parse. CLAUDE.md names an agent as this API's
        # primary consumer, and it reads this string to decide what to fix.
        parts = []
        for err in exc.errors():
            # An unknown field's loc is the client's own key: cut like `got`.
            where = _excerpt(".".join(str(x) for x in err.get("loc", ())[1:])) or "request"
            msg = err.get("msg", "invalid")
            value = err.get("input")
            got = None if value is None else repr(value)
            if got is not None and len(got) > _GOT_MAX:
                # Cut: echoing a rejected value whole doubles an oversized request.
                n = len(value) if isinstance(value, str) else len(got)
                got = f"{got[:_GOT_MAX]}... ({n} characters)"
            parts.append(f"{where}: {msg}" + (f" (got {got})" if got is not None else ""))
        detail = _error_list(parts) or "invalid request"
        return JSONResponse(status_code=422, content={"error": detail})

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception):
        # SPEC 3.4: every error is a {"error": msg} JSON envelope, never a bare 500 page.
        # Log the traceback server-side; the client sees only the message.
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        # Sent by ServerErrorMiddleware, outside every app middleware: the headers those
        # add to each response are added here.
        headers = {k.decode(): v.decode() for k, v in (*_NO_FRAMING, *identity)}
        return JSONResponse(status_code=500, content={"error": str(exc)}, headers=headers)

    @app.exception_handler(StoreError)
    async def _store_error(request: Request, exc: StoreError):
        # A failed capture (file replaced, lock lost) refuses every read with its cause:
        # a 503 the client can act on, not a traceback per request. Sent inside the app
        # middleware, which adds the version and framing headers (class 87).
        # A read cut short says why: the daemon is stopping, or the capture failed.
        if isinstance(exc, (CaptureLocked, ReadStopped)):
            return JSONResponse(status_code=503, content={"error": str(exc)})
        if request.app.state.store.capture_error is None:
            raise exc   # a real fault: ServerErrorMiddleware logs it and answers 500
        return JSONResponse(status_code=503, content={"error": str(exc)})

    @app.exception_handler(AmbiguousSession)
    async def _ambiguous_session(request: Request, exc: AmbiguousSession):
        return _bad_request(str(exc))

    @app.exception_handler(ClientLeft)
    async def _client_left_error(request: Request, exc: ClientLeft):
        return _client_gone()

    _register_routes(app)
    _mount_webui(app)
    # Innermost: the guards refuse before any body is read.
    app.add_middleware(_BodyLimit)
    app.add_middleware(_SameOriginGuard, bind_host=config.server.host)
    app.add_middleware(_TokenGuard, token=config.server.token)
    app.add_middleware(_FrameDenial)
    app.add_middleware(_VersionHeader, headers=identity)
    return app


# Names that always denote this machine. Anything else must be an IP literal (which cannot
# be DNS-rebound) or the exact name the daemon was configured to bind.
_ALWAYS_ALLOWED_HOSTS = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


def _origin_matches_host(origin: bytes, host: bytes) -> bool:
    """True if a browser Origin header names the same host:port as the request's Host."""
    try:
        o = origin.decode("latin-1").strip().lower()
        h = host.decode("latin-1").strip().lower()
    except UnicodeDecodeError:
        return False
    if not o or o == "null":
        return False
    netloc = o.split("://", 1)[1] if "://" in o else o
    return netloc == h


def _hostname_of(host: bytes) -> str | None:
    """The hostname part of a Host header, lowercased, port and IPv6 brackets removed."""
    try:
        h = host.decode("latin-1").strip().lower()
    except UnicodeDecodeError:
        return None
    if not h:
        return None
    if "@" in h:                             # user info has no place in a Host header
        return None
    if h.startswith("["):                    # [::1]:8558 -> ::1
        end = h.find("]")
        return None if end < 0 else h[1:end]
    return h.split(":", 1)[0]                # 127.0.0.1:8558 -> 127.0.0.1


def _host_allowed(host: bytes, bind_host: str) -> bool:
    """True if the Host header names an address this daemon may legitimately answer to.

    This is the actual DNS-rebinding defence. Comparing Origin to Host cannot provide one:
    in a real rebinding attack the page's origin *is* the attacker's hostname and the Host
    header carries that same hostname, so the two match and the request passes. Worse, the
    browser runs on the operator's machine, so the connection is from 127.0.0.1 and is also
    exempt from the token guard and the config-write denial.

    Rebinding needs a DNS name, because the attack is making a name resolve to a new
    address. An IP literal cannot be rebound, so literals are accepted, along with
    `localhost` and whatever name the daemon was configured to bind. Everything else -
    `evil.example` pointed at 127.0.0.1 - is refused before it reaches any route.

    The unspecified address (0.0.0.0, ::) names no host: it is accepted only from a daemon
    bound to it.
    """
    name = _hostname_of(host)
    if name is None:
        return False
    if name in _ALWAYS_ALLOWED_HOSTS:
        return True
    bound = bind_host.strip().lower()
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name == bound
    return not address.is_unspecified or name == bound.strip("[]")


def _is_ui_path(path: str) -> bool:
    """The static UI and the root redirect, exactly: a prefix match on "/ui" would also
    cover any future route that merely starts with those letters."""
    return path == "/" or path == "/ui" or path.startswith("/ui/")


def _navigates_to_ui(scope, headers: dict[bytes, bytes]) -> bool:
    """A top-level navigation to the UI (a link or bookmark from another page)."""
    return (
        scope["type"] == "http"
        and headers.get(b"sec-fetch-mode", b"").strip().lower() == b"navigate"
        and _is_ui_path(scope.get("path", ""))
    )


class _SameOriginGuard:
    """Refuse cross-origin browser requests (CSRF, cross-site WebSocket, DNS rebinding).

    The REST/WS API is unauthenticated by design for the localhost workflow (SPEC 3.4), so a
    web page the operator merely visits could otherwise drive the hardware or read the capture
    stream via the browser. Browsers attach an `Origin` header to such cross-site fetches and
    to every WebSocket handshake; we reject any request whose Origin does not match its own
    Host. Non-browser clients (the `mcu` CLI, curl) send no Origin and are unaffected, and
    same-origin UI use - loopback or the LAN address the page was served from - always passes.
    A DNS-rebinding page keeps its original Origin, which no longer matches the rebound Host.

    A browser sends no Origin on a no-cors subresource load (`<img src>`, `<script src>`,
    `<iframe>`), and several GETs are not cheap (a session export writes a full copy beside
    the capture). Such a load does carry `Sec-Fetch-Site`, so `cross-site` and `same-site`
    (another port on this host is same-site) are refused too, except a top-level navigation
    to the UI itself. The UI's own requests are `same-origin`, a typed URL is `none`, and a
    non-browser client sends none.
    """

    def __init__(self, app, bind_host: str = "127.0.0.1") -> None:
        self.app = app
        self.bind_host = bind_host

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"")
            # Host is checked on every request, not just those carrying an Origin: a
            # rebound page's same-origin GETs, and its script/img loads, send no Origin
            # at all, so an Origin-gated check would wave them straight through.
            if not _host_allowed(host, self.bind_host):
                await self._deny(scope, send)
                return
            origin = headers.get(b"origin")
            if origin is not None and not _origin_matches_host(origin, host):
                await self._deny(scope, send)
                return
            site = headers.get(b"sec-fetch-site", b"").strip().lower()
            if site in (b"cross-site", b"same-site") and not _navigates_to_ui(scope, headers):
                await self._deny(scope, send)
                return
        await self.app(scope, receive, send)

    async def _deny(self, scope, send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})  # policy violation
            return
        body = b'{"error":"cross-origin request refused"}'
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


_LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def _throttle_key(host: str) -> str:
    """The unit a token-failure record is kept for: an IPv4 address, or an IPv6 /64.

    One IPv6 host is normally handed a whole /64, so per-address records would give it
    2**64 fresh budgets.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))
    return host


class _TokenGuard:
    """Require the configured access token from non-loopback clients (SPEC 3.4).

    Loopback clients are always exempt: the local machine is the existing trust
    boundary, and the `mcu` CLI keeps working with zero friction. Network clients
    must present the token as `Authorization: Bearer <token>`, an `X-Auth-Token`
    header, or (WebSocket only, where browsers cannot set headers) a `?token=`
    query parameter. When no token is configured the guard is inert; daemon startup
    warns loudly about non-loopback binds in that case.

    The static UI (`/` and `/ui/...`) is served without the token so a browser can
    load the page and then prompt for the token when its API calls get 401.

    Wrong tokens are rate limited per client address, an IPv6 client per /64
    (TOKEN_FAIL_* above): past the failure budget, requests from that address get a 429
    (WS: a 403 handshake) for the lockout period without the token even being compared.
    Attempts during a lockout do not extend it, so a web UI stuck retrying a stale token
    recovers on its own once the user fixes the token.
    """

    def __init__(self, app, token: str | None = None) -> None:
        self.app = app
        self.token = token
        # Compare as bytes: str compare_digest raises TypeError on non-ASCII input,
        # which a hostile header could trigger on every request.
        self._token_bytes = token.encode("utf-8") if token is not None else None
        # _throttle_key -> [failure count, window start, locked-until] (monotonic clock).
        # Only touched from the event loop thread, so no locking is needed.
        self._fails: dict[str, list[float]] = {}
        self._evicting = False   # inside an episode of live records evicted at the bound

    def _locked_out(self, host: str, now: float) -> bool:
        rec = self._fails.get(host)
        return rec is not None and now < rec[2]

    def _register_failure(self, host: str, now: float) -> None:
        if len(self._fails) >= TOKEN_FAIL_TABLE_MAX:
            self._prune(now)
        count, start, locked = self._fails.get(host) or [0, now, 0.0]
        if now - start > TOKEN_FAIL_WINDOW_S:
            count, start = 0, now
        count += 1
        if count >= TOKEN_FAIL_MAX:
            locked = now + TOKEN_LOCKOUT_S
        self._fails[host] = [count, start, locked]

    def _prune(self, now: float) -> None:
        """Drop records whose window and lockout have both expired (bounds the table).

        Expiry alone does not actually bound it: an attacker spraying from many source
        addresses keeps every record live, so nothing is ever eligible and the table grows
        past TOKEN_FAIL_TABLE_MAX regardless. When that happens, evict the oldest records
        as well - losing a lockout early is far better than unbounded memory, and the
        evicted client simply starts its window again.
        """
        expired = [
            host for host, (count, start, locked) in self._fails.items()
            if now - start > TOKEN_FAIL_WINDOW_S and now >= locked
        ]
        for host in expired:
            del self._fails[host]
        if len(self._fails) < TOKEN_FAIL_TABLE_MAX:
            self._evicting = False
            return
        if not self._evicting:
            # Once per episode: an address spray that clears lockouts is otherwise invisible.
            log.warning(
                "token guard: %d addresses with failed tokens; evicting the oldest, "
                "whose lockouts end early", len(self._fails),
            )
            self._evicting = True
        oldest = sorted(self._fails.items(), key=lambda kv: kv[1][1])
        for host, _rec in oldest[: len(self._fails) - TOKEN_FAIL_TABLE_MAX + 1]:
            del self._fails[host]

    def _provided_token(self, scope) -> str | None:
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization")
        if auth is not None:
            text = auth.decode("latin-1").strip()   # latin-1 decodes every byte
            if text.lower().startswith("bearer "):
                return text[7:].strip()
            # Another scheme (a Basic-auth proxy's own header) is not ours: fall through.
        xtok = headers.get(b"x-auth-token")
        if xtok is not None:
            try:
                return xtok.decode("latin-1").strip()
            except UnicodeDecodeError:
                return None
        if scope["type"] == "websocket":
            qs = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            vals = qs.get("token")
            if vals:
                return vals[0]
        return None

    async def __call__(self, scope, receive, send) -> None:
        if self.token is not None and scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            client_host = client[0] if client else ""
            static_ok = scope["type"] == "http" and _is_ui_path(scope.get("path", ""))
            if client_host not in _LOOPBACK_CLIENTS and not static_ok:
                now = time.monotonic()
                key = _throttle_key(client_host)
                if self._locked_out(key, now):
                    await self._deny_rate_limited(scope, send)
                    return
                provided = self._provided_token(scope)
                if provided is None or not hmac.compare_digest(
                    provided.encode("utf-8"), self._token_bytes
                ):
                    # A missing token is a client without credentials, not a guess; only
                    # wrong tokens count toward the brute-force budget.
                    if provided is not None:
                        self._register_failure(key, now)
                    await self._deny(scope, send)
                    return
                self._fails.pop(key, None)  # correct token: clear the slate
        await self.app(scope, receive, send)

    async def _deny(self, scope, send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})  # policy violation
            return
        body = b'{"error":"missing or invalid access token"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _deny_rate_limited(self, scope, send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})  # try again later
            return
        body = b'{"error":"too many failed token attempts; try again later"}'
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"retry-after", str(int(TOKEN_LOCKOUT_S)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


# Every body the API takes fits in this (64 ports of config, a 4096-character marker).
MAX_BODY_BYTES = 64 * 1024
# A rejected value is quoted in a 422 up to this many characters.
_GOT_MAX = 80
# A 422 lists this many errors, then counts the rest.
_ERRORS_MAX = 5
# RFC 6455: a close frame's payload is at most 125 bytes, 2 of them the code.
_WS_REASON_MAX = 123


def _excerpt(value: str) -> str:
    """A client string for an error message: whole up to _GOT_MAX characters, else cut and
    its length named, so an error never echoes an oversized request back."""
    if len(value) <= _GOT_MAX:
        return value
    return f"{value[:_GOT_MAX]}... ({len(value)} characters)"


def _error_list(parts: list[str]) -> str:
    """Join error sentences, the first _ERRORS_MAX of them, the rest as a count."""
    shown = "; ".join(parts[:_ERRORS_MAX])
    more = len(parts) - _ERRORS_MAX
    return shown + (f"; and {more} more" if more > 0 else "")


def _ws_reason(text: str) -> str:
    """A WebSocket close reason within the frame's 123 bytes: a longer one is a protocol
    error in the server, not a close the client sees."""
    raw = text.encode("utf-8")
    if len(raw) <= _WS_REASON_MAX:
        return text
    return raw[: _WS_REASON_MAX - 3].decode("utf-8", "ignore") + "..."


class _BodyLimit:
    """Refuse a request body over MAX_BODY_BYTES with 413, before a route buffers it.

    A declared `Content-Length` over the cap is refused before any body is read. Every
    body is then counted as received, up to the cap, and replayed to the app: the framing
    the parser chose (h11 takes chunked over a `Content-Length` sent beside it) cannot
    route around the count.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        length = headers.get("content-length")
        # The HTTP parser has already refused a length that is not digits.
        if length is not None and int(length) > MAX_BODY_BYTES:
            await self._deny(send)
            return
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break   # disconnect: let the app see it
            size += len(message.get("body", b""))
            if size > MAX_BODY_BYTES:
                await self._deny(send)
                return
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                message = {"type": "http.request", "body": b"".join(chunks), "more_body": False}
                break
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return message
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def _deny(send) -> None:
        body = json.dumps(
            {"error": f"request body over {MAX_BODY_BYTES} bytes refused"}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


_NO_FRAMING = [
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
]


# Every response names the serving version (SPEC 3.4), so a client can refuse a daemon too
# old for it without a /status round trip: a missing header is a daemon older than this rule.
VERSION_HEADER = "X-Mcuscope-Version"
_VERSION_HEADERS = [(VERSION_HEADER.lower().encode(), __version__.encode())]
# The id `mcu daemon start` handed this daemon: that start's proof the answer is its own.
START_ID_HEADER = "X-Mcuscope-Start-Id"


class _VersionHeader:
    """Add VERSION_HEADER (and START_ID_HEADER) to every HTTP response and WebSocket
    accept. Outermost, so the guards' refusals carry them; an unhandled error's 500 is
    answered outside every middleware (Starlette's ServerErrorMiddleware), so
    `_unhandled_error` adds them itself."""

    def __init__(self, app, headers: list[tuple[bytes, bytes]]) -> None:
        self.app, self.headers = app, headers

    async def __call__(self, scope, receive, send) -> None:
        async def send_versioned(message) -> None:
            if message["type"] in ("http.response.start", "websocket.accept"):
                message = {**message, "headers": [*message.get("headers", ()), *self.headers]}
            await send(message)

        await self.app(scope, receive, send_versioned)


class _FrameDenial:
    """Forbid framing on every HTTP response (SPEC 3.1).

    A click inside a framed UI is a request from the daemon's own origin, so the same-origin
    guard passes it: without this, any page could overlay the UI invisibly and turn one
    click into a detach. Outermost, so the guards' own refusals carry it too.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        # Every scope: only an HTTP response has an `http.response.start` to amend.
        async def send_unframed(message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), *_NO_FRAMING]}
            await send(message)

        await self.app(scope, receive, send_unframed)


class _NoCacheStatic(StaticFiles):
    """StaticFiles that asks browsers to always revalidate.

    The UI is small and local, and its files change between daemon versions. Without
    this, browsers apply heuristic caching and serve a stale index.html/app.js/style.css
    after an update. `no-cache` forces a conditional request; unchanged files still get a
    cheap 304 via the ETag StaticFiles already sets.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response

    def file_response(self, full_path, stat_result, scope, status_code=200):
        """index.html carries the serving version (`<meta name="mcuscope-version">`), so a
        page restored from cache knows which build it is; its ETag is the stamped body's."""
        if os.path.basename(full_path) != "index.html":
            return super().file_response(full_path, stat_result, scope, status_code)
        body = _stamped_index(str(full_path), stat_result.st_mtime_ns, stat_result.st_size)
        headers = Headers({"etag": f'"{hashlib.sha256(body).hexdigest()[:32]}"'})
        if self.is_not_modified(headers, Headers(scope=scope)):
            return NotModifiedResponse(headers)
        return Response(body, status_code, headers=dict(headers), media_type="text/html")


@functools.lru_cache(maxsize=4)
def _stamped_index(path: str, mtime_ns: int, size: int) -> bytes:
    """The file with `__MCUSCOPE_VERSION__` replaced; the stat pair keys the cache.

    Read on the loop, once per change of a small file in the package (class 1 accepted).
    """
    return Path(path).read_bytes().replace(b"__MCUSCOPE_VERSION__", __version__.encode())


def _pin_static_mimetypes() -> None:
    """Force the Content-Type of the assets the UI is served from.

    StaticFiles takes its Content-Type from `mimetypes`, which on Windows reads
    HKEY_CLASSES_ROOT\\<ext>\\Content Type and lets a registry entry *override* the
    built-in table. index.html loads app.js as `type="module"`, and browsers enforce a
    strict MIME check on module scripts, so a machine where some installer set .js to
    text/plain served the whole UI as a blank page with only a console error.
    add_type(strict=True) wins over the registry entry.
    """
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")


def _mount_webui(app: FastAPI) -> None:
    """Serve the static web UI (SPEC 9.1) at /ui and redirect / to it."""
    _pin_static_mimetypes()
    webui_dir = Path(__file__).parent / "webui"

    @app.get("/", include_in_schema=False)
    async def _root() -> RedirectResponse:
        return RedirectResponse(url="/ui/")

    if webui_dir.is_dir():
        app.mount("/ui", _NoCacheStatic(directory=webui_dir, html=True), name="webui")


def _store(request: Request) -> Store:
    return request.app.state.store


def _ports(request: Request) -> PortManager:
    return request.app.state.ports


def _update_status(request: Request) -> dict | None:
    """The release-check block for /status, starting a check first if one is owed (see
    update_check)."""
    checker = request.app.state.update_checker
    checker.maybe_check()
    return checker.status()


def _server_restart_required(request: Request, host: str, port: int) -> bool:
    """Whether a saved `[server]` waits for a restart: a value changed in the file since the
    daemon started, and not to the one already running. A `--host`/`--port` override differs
    from the file from the start, and restarting the same way would not change that."""
    at_start: ServerConfig = request.app.state.saved_server
    running: ServerConfig = request.app.state.config.server
    return (host not in (at_start.host, running.host)
            or port not in (at_start.port, running.port))


def _db_realpath(db_path: str) -> str:
    """The file a capture path names (`realpath`, as the capture lock keys it); `:memory:`
    as is. Blocking (symlinks are read): call from a worker thread."""
    return db_path if db_path == ":memory:" else os.path.realpath(db_path)


def _same_path(a: str, b: str) -> bool:
    """Whether two capture paths name the same file: a symlink or another spelling of the
    running capture is not a restart. normcase folds case and separators on Windows.
    Blocking: call from a worker thread. Hard links still compare as different files."""
    return os.path.normcase(_db_realpath(a)) == os.path.normcase(_db_realpath(b))


# Reserved Windows device names: unusable as a filename even with an extension, so a
# session called `com1` produced a download the browser could not save.
_WIN_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _safe_download_stem(name: str) -> str:
    """Sanitize a session name into a filename stem safe on every supported OS."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    # Windows silently strips trailing dots and spaces, which can empty the name outright.
    stem = stem.rstrip(". ")
    if not stem:
        return "session"
    if stem.split(".")[0].upper() in _WIN_RESERVED:
        stem = "_" + stem
    return stem


def _bad_request(msg: str) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": msg})


def _check_names(names: list[str]) -> JSONResponse | None:
    """400 for a `names=` selection that is empty or lists a channel twice, else None."""
    if not names:
        return _bad_request("names is required")
    twice = next((n for i, n in enumerate(names) if n in names[:i]), None)
    # Every value would be sent in two columns.
    return None if twice is None else _bad_request(f"names lists {_excerpt(twice)} twice")


def _unknown_port(request: Request, port: str | None) -> JSONResponse | None:
    """400 for a `port` that no attached port and no captured row carries (SPEC 3.4).

    A mistyped alias otherwise scoped a read, or a verdict, to nothing: an empty answer that
    reads like a quiet board. A detached board's history stays addressable.
    """
    if port is None or _ports(request).get(port) is not None:
        return None
    if _store(request).has_port_rows(port):
        return None
    return _bad_request(f"no such port: {_excerpt(port)}")


def _resolve_port(ports: PortManager, alias: str | None) -> SerialPort:
    """The port a write goes to: the named one, or the only one attached, whatever its state.

    With several attached an unnamed write is refused rather than sent to whichever is
    connected: a board power-cycling must not hand its commands to the other (SPEC 4).
    """
    if alias is not None:
        port = ports.get(alias)
        if port is None:
            raise PortError(f"no such port: {_excerpt(alias)}")
        return port
    attached = ports.list()
    if len(attached) == 1:
        return attached[0]
    if not attached:
        raise PortError("no ports attached")
    raise PortError(
        "port is ambiguous; specify one of: " + ", ".join(pt.alias for pt in attached)
    )


# -- routes ---------------------------------------------------------------------------


def _register_routes(app: FastAPI) -> None:  # noqa: C901 - one function per endpoint
    @app.get("/status")
    async def status(request: Request) -> dict[str, Any]:
        store = _store(request)
        ports = _ports(request)
        cfg: Config = request.app.state.config
        read_error = None

        def reading(read: Callable[[], Any], failed: Any) -> Any:
            """`read()`, or `failed` when the capture cannot be read: the health surface has
            to answer then of all times, with every field that needs no read."""
            nonlocal read_error
            try:
                return read()
            except sqlite3.Error as exc:
                read_error = str(exc) or type(exc).__name__
                return failed

        content_bytes = reading(store.content_bytes, 0)
        session = reading(store.active_session, None)
        return {
            "version": __version__,
            # The serving process itself. The pid file can name a launcher shim instead
            # (Windows venv launchers spawn the interpreter as a child), so this is the
            # pid `mcu daemon stop` must target when it has to fall back to a hard kill.
            "pid": os.getpid(),
            # A Windows venv launcher shim spawns the interpreter as a child, so the pid
            # `mcu daemon start` spawned and recorded is this process's parent.
            "ppid": os.getppid(),
            "uptime_s": time.time() - request.app.state.start_time,
            # The daemon's wall clock, the one every row's `ts` is stamped with: a client
            # measuring a row's age against its own clock is off by the skew between them.
            "now": time.time(),
            "db_path": resolve_db_path(cfg),
            # The config file this daemon runs from, so `mcu daemon restart` can come back
            # on the same one.
            "config_path": str(request.app.state.config_path),
            # What the loader warned about in the config this daemon started with (SPEC 3.3).
            "config_warnings": request.app.state.config_warnings,
            "db_size_bytes": store.db_size_bytes(),
            # Both numbers, because db_size_bytes (file + WAL) is not the one the cap is
            # measured against, and reporting it alone beside db_max_bytes made a cap that
            # was enforcing correctly read as broken: 24 MB against a 2 MiB cap, while the
            # enforced figure sat at 2.0 MB the whole time. db_content_bytes excludes the
            # freelist, which is what the trim converges on.
            "db_content_bytes": content_bytes,
            # The cap the store is enforcing, not the one config asked for: they are set
            # together today, but a health surface must report what is applied.
            "db_max_bytes": store.max_db_bytes(),
            # Free space beside the capture (null when it cannot be read), and the seconds until
            # the capture has used it up, null while that is more than 3 days off.
            "disk_free_bytes": store.disk_free_bytes(),
            "disk_full_in_s": store.disk_full_in_s,
            "lines_trimmed": store.lines_trimmed,
            # Lines the retention sweep deleted for age (retention_days).
            "lines_expired": store.lines_expired,
            # When another process began holding the capture's write lock, null when none.
            "db_locked_since": store.db_locked_since,
            # Why the store stopped writing (the capture file replaced or its lock lost),
            # null while it writes.
            "capture_error": store.capture_error,
            # Why SQLite refused this request's own reads (db_content_bytes and session are
            # then 0 and null), null when it answered them.
            "db_read_error": read_error,
            # Lines the capture was handed and could not store. Non-zero means received
            # lines were lost, which no other field on this response reveals.
            "write_errors": store.write_errors,
            "write_error_detail": store.write_error_detail,   # why the last one failed
            # False means the single store writer has exited: nothing is being captured at
            # all, and every further write fails fast. No other field here moves for it.
            "writer_alive": store.writer_alive,
            # Rows shed from slow WebSocket subscribers over this daemon's life. Separate
            # from rx_dropped, which is the capture side: this one means a *client* missed
            # rows the capture holds, so the capture is intact and a re-fetch recovers them.
            "ws_dropped": store.ws_dropped,
            # Identity of the capture's id space (SPEC 3.4): a client compares it to decide
            # whether the ids it holds still name the same rows.
            "capture": store.capture_id,
            "session": session,
            # Starts a release check if one is owed (SPEC 3.6); it runs detached, so this
            # response carries the previous answer, not this request's. That is why the
            # field is null on a fresh daemon's first status and populated on the next.
            "update": _update_status(request),
            # Running state of the UDP plot stream (SPEC 3.7), which the saved config
            # may disagree with: the runtime toggle does not write the file.
            "plotjuggler": request.app.state.pj.status(),
            "ports": [pt.status() for pt in ports.list()],
        }

    @app.post("/shutdown")
    async def shutdown(request: Request):
        # The graceful stop channel for `mcu daemon stop`. It exists because Windows has
        # no graceful signal that crosses console boundaries: os.kill maps everything
        # except the two console ctrl events onto TerminateProcess, and
        # GenerateConsoleCtrlEvent only reaches processes on the caller's console, which
        # a detached daemon never is. POSIX uses it too so both platforms stop the same
        # way, with SIGTERM as the fallback for an older daemon.
        client = request.client
        if client is None or client.host not in _LOOPBACK_CLIENTS:
            return JSONResponse(
                status_code=403,
                content={"error": "shutdown is a local operation; run mcu on the "
                         "daemon's machine"},
            )
        cb = request.app.state.shutdown_cb
        if cb is None:
            # No callback wired (tests, or the app embedded elsewhere): refusing beats
            # killing a process that only happens to host this app.
            return _bad_request("this server does not accept shutdown requests")
        # After the response is sent, not during the handler: uvicorn's graceful
        # shutdown would let the in-flight response finish anyway, but a short delay
        # makes the reply's delivery independent of that grace window.
        asyncio.get_running_loop().call_later(0.2, cb)
        return {"ok": True}

    @app.get("/ports")
    async def get_ports(request: Request) -> dict[str, Any]:
        store = _store(request)
        try:
            # Every port with stored rows, attached or not: a detached board's history
            # stays addressable with `port=`.
            stored = store.stored_ports()
        except (StoreError, sqlite3.Error):
            # /status says why. The ports still answer: `mcu daemon restart`, the way out of
            # a failed capture, attaches again the ones listed here.
            stored = []
        return {"ports": [pt.status() for pt in _ports(request).list()], "stored": stored}

    @app.post("/ports")
    async def attach_port(request: Request, body: PortAttach):
        # Held to the config-write bar (SPEC 3.4): a device string can name a network
        # destination (socket://, rfc2217://), so a tokenless network client could
        # point the daemon's serial traffic at a host of its choosing.
        if denied := _config_write_denied(request):
            return denied
        if not body.device and not body.serial_number:
            return _bad_request("attach requires device or serial_number")
        if field := control_char_field(body.device, body.serial_number):
            return _bad_request(f"invalid {field}")
        try:
            pt = await _ports(request).attach(
                body.alias, body.device, body.baud, body.serial_number, body.identify,
                body.eol, held=body.held,
            )
        except PortError as exc:  # rejected device scheme, port cap, etc.
            return _bad_request(str(exc))
        # An attached alias serves its meta from its own decoder, and the rows it is about
        # to store would make any learned copy stale the moment it detaches again.
        detached_meta.pop(pt.alias, None)
        return {"port": pt.status()}

    @app.delete("/ports/{alias}")
    async def detach_port(request: Request, alias: str):
        ok = await _ports(request).detach(alias)
        if not ok:
            return _bad_request(f"no such port: {_excerpt(alias)}")
        return {"ok": True}

    @app.post("/ports/{alias}/reconnect")
    async def reconnect_port(request: Request, alias: str):
        # Re-attach with the port's own parameters: tears down the old reader thread and
        # starts a fresh one, so a port sitting in max reconnect backoff (or one whose
        # reader wedged) retries immediately. A no-op-shaped action for connected ports.
        ports = _ports(request)
        pt = ports.get(alias)
        if pt is None:
            return _bad_request(f"no such port: {_excerpt(alias)}")
        try:
            # replaces: a detach, re-attach or disconnect during the prime is not undone.
            pt = await ports.attach(alias, pt.device, pt.baud, pt.serial_number,
                                    pt.identify, pt.eol, replaces=pt)
        except PortError as exc:
            return _bad_request(str(exc))
        return {"port": pt.status()}

    @app.post("/ports/{alias}/disconnect")
    async def disconnect_port(request: Request, alias: str):
        # Close and stop retrying, but keep the attachment: reconnect above resumes it.
        ports = _ports(request)
        twins = await ports.hold(alias)
        if twins is None:
            return _bad_request(f"no such port: {_excerpt(alias)}")
        return {"port": ports.get(alias).status(), "also_released": twins}

    @app.get("/devices")
    async def devices() -> dict[str, Any]:
        # Off the loop: enumerating ports is a sysfs walk on Linux but a setupapi query on
        # Windows, where a machine carrying Bluetooth virtual COM ports takes far longer
        # than a request should ever hold the loop. Blocking here stalls every WebSocket
        # feed and every serial callback for the duration, so it goes to a thread and
        # shares serial_link's short scan cache with the reader threads.
        return {"devices": await asyncio.to_thread(_enumerate_devices)}

    # -- config write-back (SPEC 3.3.1) ------------------------------------------------

    def _cfg_path(request: Request) -> Path:
        return request.app.state.config_path

    def _config_write_denied(request: Request) -> JSONResponse | None:
        # Config write includes the bind address and a file path, so it is held to a
        # higher bar than the rest of the API: non-loopback clients may edit config
        # only when a token is set (the token itself was already checked by the
        # middleware). Loopback is always allowed.
        client = request.client
        if client is not None and client.host in _LOOPBACK_CLIENTS:
            return None
        cfg: Config = request.app.state.config
        if cfg.server.token is not None:
            return None
        return JSONResponse(
            status_code=403,
            content={
                "error": "config editing from the network requires an access token; "
                "restart mcuscoped with MCUSCOPED_TOKEN set"
            },
        )

    def _save_error(exc: Exception) -> JSONResponse:
        if isinstance(exc, ConfigConflict):
            return JSONResponse(status_code=409, content={"error": str(exc)})
        return JSONResponse(status_code=500, content={"error": f"config save failed: {exc}"})

    @app.get("/config")
    async def get_config(request: Request) -> Any:
        path = _cfg_path(request)
        try:
            # Off the loop: the config directory can be a network mount, where one stat
            # blocks for the mount's timeout (class 1). Warnings were logged at startup.
            saved, revision = await asyncio.to_thread(read_config, path, warnings=[])
        except ConfigError as exc:
            return JSONResponse(status_code=500, content={"error": str(exc)})
        running: Config = request.app.state.config
        same_db = await asyncio.to_thread(
            _same_path, resolve_db_path(saved), request.app.state.db_realpath
        )
        restart_required = (
            _server_restart_required(request, saved.server.host, saved.server.port)
            or not same_db
        )
        return {
            "path": str(path),
            "exists": revision != "",
            # Sent back on a PUT /config/* to refuse a save over a file changed since.
            "revision": revision,
            "server": {"host": saved.server.host, "port": saved.server.port},
            "storage": {
                "db_path": saved.storage.db_path,
                "retention_days": saved.storage.retention_days,
                "max_db_bytes": saved.storage.max_db_bytes,
                "min_sessions": saved.storage.min_sessions,
                "auto_session": saved.storage.auto_session,
            },
            "update": {"check": saved.update.check},
            "plotjuggler": {
                "enabled": saved.plotjuggler.enabled,
                "dest": saved.plotjuggler.dest,
            },
            "ports": [
                {
                    "alias": pc.alias,
                    "device": pc.device,
                    "serial_number": pc.serial_number,
                    "baud": pc.baud,
                    "eol": pc.eol,
                    "autoconnect": pc.autoconnect,
                    "identify": pc.identify,
                }
                for pc in saved.ports
            ],
            "token_set": running.server.token is not None,
            "restart_required": restart_required,
        }

    @app.put("/config/server")
    async def put_config_server(request: Request, body: ConfigServerBody):
        if denied := _config_write_denied(request):
            return denied
        try:
            host = check_host(body.host)
        except ValueError as exc:
            return _bad_request(f"host {_excerpt(str(exc))}")
        try:
            async with request.app.state.config_write_lock:
                revision = await asyncio.to_thread(
                    save_server, _cfg_path(request), host, body.port, body.revision
                )
        except (ConfigConflict, ConfigError, OSError) as exc:
            return _save_error(exc)
        restart = _server_restart_required(request, host, body.port)
        return {"ok": True, "restart_required": restart, "revision": revision}

    @app.put("/config/storage")
    async def put_config_storage(request: Request, body: ConfigStorageBody):
        if denied := _config_write_denied(request):
            return denied
        db_path = body.db_path.strip()
        if any(ord(c) < 0x20 for c in db_path):
            return _bad_request("invalid db_path")
        if body.max_db_bytes and body.max_db_bytes < MIN_DB_CAP_BYTES:
            return _bad_request(
                f"max_db_bytes must be 0 (no cap) or at least {MIN_DB_CAP_BYTES} bytes"
            )
        try:
            async with request.app.state.config_write_lock:
                revision = await asyncio.to_thread(
                    save_storage, _cfg_path(request), db_path, body.retention_days,
                    body.max_db_bytes, body.min_sessions, body.auto_session, body.revision,
                )
        except (ConfigConflict, ConfigError, OSError) as exc:
            return _save_error(exc)
        running: Config = request.app.state.config
        # Everything but db_path applies live; db_path only on restart.
        store = _store(request)
        store.set_retention_days(body.retention_days)
        store.set_max_db_bytes(body.max_db_bytes)
        store.set_min_sessions(body.min_sessions)
        running.storage.retention_days = body.retention_days
        running.storage.max_db_bytes = body.max_db_bytes
        running.storage.min_sessions = body.min_sessions
        running.storage.auto_session = body.auto_session
        # Turning it on mid-run starts covering the capture now rather than at the next
        # restart; turning it off leaves the current automatic session to close normally,
        # since ending it early would fragment the run for no benefit.
        if body.auto_session:
            await store.open_auto_session(auto_session_name())
        saved_view = Config(
            storage=StorageConfig(db_path=db_path), base_dir=config_dir(_cfg_path(request))
        )
        restart = not await asyncio.to_thread(
            _same_path, resolve_db_path(saved_view), request.app.state.db_realpath
        )
        return {"ok": True, "restart_required": restart, "revision": revision}

    @app.put("/config/update")
    async def put_config_update(request: Request, body: ConfigUpdateBody):
        if denied := _config_write_denied(request):
            return denied
        try:
            async with request.app.state.config_write_lock:
                revision = await asyncio.to_thread(
                    save_update, _cfg_path(request), body.check, body.revision
                )
        except (ConfigConflict, ConfigError, OSError) as exc:
            return _save_error(exc)
        running: Config = request.app.state.config
        running.update.check = body.check
        # Applies live: turning it on checks on the cache's normal schedule (so enabling it
        # twice in a day still makes one request), turning it off stops the next request.
        request.app.state.update_checker.set_enabled(body.check)
        return {"ok": True, "restart_required": False, "revision": revision}

    @app.put("/config/plotjuggler")
    async def put_config_plotjuggler(request: Request, body: ConfigPlotJugglerBody):
        if denied := _config_write_denied(request):
            return denied
        try:
            pjstream.parse_dest(body.dest)   # at least as strict as the loader (3.3.1)
            if body.enabled:
                # The runtime's own check (unicast, resolvable), or a saved `enabled = true`
                # comes back from a restart as a stream that is off.
                await in_daemon_thread(pjstream._resolve, body.dest)
        except (ValueError, OSError) as exc:
            return _bad_request(str(exc))
        try:
            async with request.app.state.config_write_lock:
                revision = await asyncio.to_thread(
                    save_plotjuggler, _cfg_path(request), body.enabled, body.dest.strip(),
                    body.revision,
                )
        except (ConfigConflict, ConfigError, OSError) as exc:
            return _save_error(exc)
        # Saves the file only: the running stream is PUT /plotjuggler's job (SPEC 3.7),
        # so "save as default" and "apply now" stay two deliberate acts.
        return {"ok": True, "restart_required": False, "revision": revision}

    @app.get("/plotjuggler")
    async def get_plotjuggler(request: Request) -> dict[str, Any]:
        pj: pjstream.PlotJugglerStreamer = request.app.state.pj
        return pj.status()

    @app.put("/plotjuggler")
    async def put_plotjuggler(request: Request, body: PlotJugglerBody):
        # Held to the config-write bar (SPEC 3.7): this names the address capture data
        # is sent to, so a tokenless non-loopback client may not redirect it.
        if denied := _config_write_denied(request):
            return denied
        pj: pjstream.PlotJugglerStreamer = request.app.state.pj
        try:
            # The lock serializes concurrent toggles (configure is not thread-safe
            # against itself): without it two racing PUTs can pair one request's dest
            # with the other's resolved address, and every surface then reports a
            # destination the datagrams do not go to.
            async with request.app.state.config_write_lock:
                await in_daemon_thread(pj.configure, body.enabled, body.dest)
                if request.app.state.pj_start is not None:
                    # This request outranks a start still resolving the configured dest.
                    request.app.state.pj_start.cancel()
        except (ValueError, OSError) as exc:
            # ValueError is a malformed dest; OSError a dest whose host will not resolve.
            # Both are this request's fault and leave the previous state in force.
            return _bad_request(str(exc))
        return pj.status()

    @app.put("/config/ports")
    async def put_config_ports(request: Request, body: ConfigPortsBody):
        if denied := _config_write_denied(request):
            return denied
        seen: set[str] = set()
        entries: list[PortConfig] = []
        for entry in body.ports:
            if entry.alias in seen:
                return _bad_request(f"duplicate alias: {entry.alias}")
            seen.add(entry.alias)
            device = (entry.device or "").strip() or None
            serial_number = (entry.serial_number or "").strip() or None
            if not device and not serial_number:
                return _bad_request(f"port {entry.alias}: device or serial_number required")
            if field := control_char_field(entry.device, entry.serial_number):
                # As /config/server and /config/storage refuse them: tomlkit writes ESC as
                # `\e`, which no TOML 1.0 reader accepts.
                return _bad_request(f"port {entry.alias}: invalid {field}")
            try:
                validate_device(device)
            except PortError as exc:
                return _bad_request(f"port {entry.alias}: {_excerpt(str(exc))}")
            entries.append(
                PortConfig(
                    alias=entry.alias,
                    device=device,
                    serial_number=serial_number,
                    baud=entry.baud,
                    autoconnect=entry.autoconnect,
                )
            )
        try:
            async with request.app.state.config_write_lock:
                # A save that omits `identify` or `eol` (an older client, or a hand-built
                # body) must not flip a hand-written `identify = false` or `eol` back to the
                # default. Read under the lock, or it undoes a save that lands in between.
                saved = await asyncio.to_thread(load_config, _cfg_path(request), warnings=[])
                kept = {pc.alias: pc for pc in saved.ports}
                for pc, entry in zip(entries, body.ports, strict=True):
                    old = kept.get(pc.alias, pc)
                    pc.eol = old.eol if entry.eol is None else entry.eol
                    pc.identify = old.identify if entry.identify is None else entry.identify
                revision = await asyncio.to_thread(
                    save_ports, _cfg_path(request), entries, body.revision
                )
        except (ConfigConflict, ConfigError, OSError) as exc:
            return _save_error(exc)
        return {"ok": True, "restart_required": False, "revision": revision}

    # -- sessions (named spans of the capture timeline) ---------------------------------

    @app.get("/sessions")
    async def list_sessions(
        request: Request,
        limit: Annotated[UrlUInt, Query(ge=0)] = 50,  # noqa: B008
        name: str | None = None,
    ) -> dict[str, Any]:
        store = _store(request)
        if name is not None:
            # One indexed lookup (idx_sessions_name), so a client resolving a reference does
            # not have to page the list and hope the session is on the page it asked for.
            # `name` is a session ref, resolved like `session=` everywhere else
            # (Store.resolve_session).
            session = store.resolve_session(name)
            sessions = []
            if session is not None:
                lo, hi = store.session_span(session)
                lines = await store.count_lines_safe(id_from=lo, id_to=hi)
                sessions = [dict(session, lines=lines, trimmed=store.session_trimmed(session))]
            return {"sessions": sessions, "active": store.active_session()}
        # Off the loop: the per-session count steps every id in that session's range, so the
        # cost follows the capture and `limit` reaches 1000.
        return {
            "sessions": await _for_client(request, store.list_sessions_safe(limit)),
            "active": store.active_session(),
        }

    @app.post("/sessions")
    async def start_session(request: Request, body: SessionBody):
        # `closed` comes from the start itself: a client reading the running session first
        # would miss one that another client started in between.
        await _refuse_unrecorded(_store(request), "no session was started")
        session, closed = await _store(request).replace_session(body.name.strip(), body.note)
        named = closed is not None and not closed["auto"]
        return {"session": session,
                "closed": {"id": closed["id"], "name": closed["name"]} if named else None}

    @app.post("/sessions/stop")
    async def stop_session(request: Request, body: SessionStopBody | None = None):
        # An automatic session is not something the caller started, so it is not theirs to
        # stop: it belongs to the daemon run and closes with it. Reporting "no session is
        # running" keeps `session start` / `session stop` a matched pair.
        store = _store(request)
        active = store.active_session()
        wanted = body.id if body is not None else None
        if active is not None and not active["auto"]:
            # The run this stop is for, or it could end one started during the wait below.
            wanted = active["id"] if wanted is None else wanted
            # Ahead of the lock below too: a stop the write lock caught midway holds it.
            await _refuse_unrecorded(store, "the session was not stopped")
        async with request.app.state.session_stop_lock:
            active = store.active_session()
            if active is not None and active["auto"]:
                return _bad_request("no session is running")
            # The verdict is stop_session's own result, not the read above it: two
            # concurrent stops both pass a pre-check, and the loser must not get a
            # success envelope carrying a null session.
            # Reopened under the same lock hold, so the automatic session abuts the named
            # run and the retention floor keeps protecting everything after it.
            reopen = auto_session_name() if request.app.state.config.storage.auto_session else None
            session = await store.stop_session(reopen_auto=reopen, only_id=wanted)
            if session is None:
                active = store.active_session()
                if wanted is not None and active is not None and not active["auto"]:
                    return _bad_request(
                        f"session {wanted} is not running; session {active['id']} "
                        f"({_excerpt(active['name'])}) is, and was left running")
                return _bad_request("no session is running")
        return {"session": session}

    @app.delete("/sessions/{session_id}")
    async def delete_session(
        request: Request,
        session_id: Annotated[UrlUInt, PathParam(ge=1, le=MAX_LINE_ID)],
        data: UrlBool = False,
    ):
        """Delete a session. `data=true` also deletes the lines it covers.

        The label and the capture are separable on purpose: forgetting a mislabelled run
        should not destroy what was recorded, and deleting a run's data is destructive
        enough to deserve saying so explicitly.
        """
        store = _store(request)
        # Look up by id only. resolve_session() falls back to a *name* match, so a request
        # for an id that does not exist could land on a session merely *named* that number
        # and then delete a different session's lines (the route deletes by the raw path
        # id, so the label was left behind pointing at the deleted range). The path param
        # is typed int, so the contract here is "address by id".
        session = store.get_session(session_id)
        if session is None:
            return _bad_request(f"no such session: {session_id}")
        await _refuse_unrecorded(store, "nothing was deleted")
        # Read again: another client can have ended or deleted it during that wait, and lines
        # past its end are another session's.
        session = store.get_session(session_id)
        if session is None:
            return _bad_request(f"no such session: {session_id}")
        deleted = 0
        if data:
            end_id = session["end_id"] if session["end_id"] is not None else store.max_id()
            deleted = await store.delete_range(session["start_id"], end_id)
        # If the deleted session was the running one, reopen as POST /sessions/stop does, or
        # the run carries on with no active session and no retention floor protecting it.
        auto = request.app.state.config.storage.auto_session
        await store.remove_session(session_id, auto_session_name() if auto else None)
        return {"ok": True, "lines_deleted": deleted}

    @app.get("/sessions/{ref}/export")
    async def export_session(
        request: Request, ref: str, wait: UrlBool = False, check: UrlBool = False
    ):
        """Download one session as a standalone capture database (SPEC 3.4).

        Built into a temp file beside the capture database on a worker thread, streamed,
        then removed. The copy is a normal capture file, so the archive of a run is
        queryable with the same tools as the live capture rather than being a dead format.

        Beside the capture, not in the system temp dir (SPEC 3.4): the copy is as large as
        the session, `/tmp` is RAM on many Linux installs, and a world-writable directory
        is the wrong place for a file this process is about to create and open.
        """
        store = _store(request)
        session = store.resolve_session(ref)
        if session is None:
            return _bad_request(f"no such session: {_excerpt(ref)}")
        if check:
            # The refusal this request would get now, without building: a browser
            # navigation cannot show one, so the web UI asks first.
            return _admission_refusal(request.app.state, wait) or {"ok": True}

        def build(job: _ExportJob) -> str:
            # Every filesystem call on the worker thread, the temp file's included: the
            # capture directory can be a network mount (class 1).
            tmp_path = job.mkstemp("session", ".db")
            store.export_session_db(
                tmp_path,
                id_from=session["start_id"],
                id_to=session["end_id"],
                session=session,
                on_open=job.on_open,
                def_lookback=PLOT_DEF_LOOKBACK,
            )
            return tmp_path

        try:
            built = await _run_export(request, build, wait)
        except ReadStopped:
            raise   # a 503, not a fault of this export (_store_error)
        except Exception as exc:
            log.error("session export failed: %s", exc)
            return _bad_request(f"export failed: {exc}")
        if isinstance(built, JSONResponse):
            return built
        safe = _safe_download_stem(session["name"])
        return _TempFileResponse(
            built,
            live=request.app.state.export_files,
            media_type="application/vnd.sqlite3",
            filename=f"{safe}.db",
        )

    @app.get("/sessions/{ref}/bundle")
    async def bundle_session(request: Request, ref: str, wait: UrlBool = False):
        """Download one session as a zip: capture.db, lines.txt, the plot CSVs, can.csv
        when the session carried frames, and manifest.json (SPEC 3.4).

        Built into a temp file beside the capture and streamed like the db export, for the
        same reason: a bundle is as large as the session it covers. Every generator is
        opened here on the loop (`open_*` applies the in-memory rule) and drained inside
        the builder on a worker thread.
        """
        store = _store(request)
        session = store.resolve_session(ref)
        if session is None:
            return _bad_request(f"no such session: {_excerpt(ref)}")
        held: dict[str, Any] = {}

        async def prepare() -> Any:
            # Re-read under the lock: what held it may have been the deletion of this very
            # session, and a bundle built from the stale row resurrects its label.
            fresh = store.get_session(session["id"])
            if fresh is None:
                return _bad_request(f"no such session: {_excerpt(ref)}")
            held["session"] = fresh
            hi = fresh["end_id"] if fresh["end_id"] is not None else store.max_id()
            return await _bundle_builder(request, store, fresh, fresh["start_id"], hi)

        # Every member is drained at a different moment, the last of them seconds into
        # `build`, so a retention sweep or a POST /purge landing in between would leave
        # the members disagreeing with each other and with the manifest - silently, since
        # each one is individually well formed. The sweeps and `delete_range` already
        # serialise on this lock; the bundle joins them for the whole of its build, so a
        # purge of a span being bundled waits for the zip (SPEC 3.4). Taken once the slot
        # is held, so retention never waits behind a bundle queued for one.
        try:
            built = await _run_export(request, wait=wait, lock=store._sweep_lock,
                                      prepare=prepare)
        except ReadStopped:
            raise   # a 503, not a fault of this export (_store_error)
        except Exception as exc:
            log.error("session bundle failed: %s", exc)
            return _bad_request(f"export failed: {exc}")
        if isinstance(built, JSONResponse):
            return built
        session = held["session"]
        return _TempFileResponse(
            built,
            live=request.app.state.export_files,
            media_type="application/zip",
            filename=export_filename(
                "bundle", session["name"], session["started_ts"], session["ended_ts"], "zip"
            ),
        )

    async def _bundle_builder(
        request: Request, store: Store, session: dict, lo: int, hi: int
    ) -> Any:
        """The zip's members, and the builder that writes them (or a refusal), under the
        caller's `_sweep_lock`."""
        entries: list[tuple[str, Iterable[str]]] = [
            # Undecoded: decoding is a plot concern, and lines.txt is the run's console log.
            ("lines.txt", _text_lines(await store.open_lines_export(id_from=lo, id_to=hi),
                                      show_port=_several_ports(request),
                                      show_date=await _spans_days(store, id_from=lo, id_to=hi))),
        ]
        stems: dict[str, str] = {}
        plots: list[_PlotMember] = []
        for port, sid, names in await store.plot_streams_safe(id_from=lo, id_to=hi):
            # One member per (port, stream): a sid is unique only within a port (2.5).
            stem = f"plot_{_port_stem(stems, port)}_"
            rows = await store.open_plot_export(names=names, port=port, id_from=lo, id_to=hi)
            # Name-selected, so a name another stream of this port also uses would
            # otherwise land in this file; the rows are filtered back to their stream.
            mine = _stream_rows(rows, sid)
            if sid is None:
                plots.append(_PlotMember(f"{stem}adhoc.csv", port, sid, names, names, {}))
                entries.append((plots[-1].file, _csv_long(_export_rows(mine))))
                continue
            first_id = await store.first_export_line_id_safe(
                names=names, port=port, id_from=lo, id_to=hi
            )
            decs, defs, header = {}, [], names
            declared: _Declared = {}
            if first_id is not None:
                decs, defs, header = await _plot_export_defs(
                    store, port=port, names=names, first_id=first_id, id_to=hi, sid=sid
                )
            plots.append(_PlotMember(
                f"{stem}{_safe_download_stem(sid)}.csv", port, sid, names, header, declared))
            entries.append((
                plots[-1].file,
                _csv_wide(_export_rows(mine, decs, defs, declared=declared), names, header)))
        can_ports = []
        for port in store.stored_ports():
            frames, _ = await store.query_can_frames_safe(
                limit=1, port=port, id_from=lo, id_to=hi)
            if frames:
                can_ports.append(port)
        if can_ports:
            entries.append(
                ("can.csv", _csv_can(await store.open_can_export(id_from=lo, id_to=hi)))
            )
        for port in can_ports:   # one log per port: the format cannot name a board
            entries.append((
                f"can_{_port_stem(stems, port)}.log",
                _candump_lines(await store.open_can_export(port=port, id_from=lo, id_to=hi)),
            ))
        # Before the query, as in _stored_gaps: a row committing in between is seen by one.
        pending = _ports(request).unrecorded_loss()
        found, first, last = await store.rx_loss_safe(
            port=None, ended=session["end_id"] is not None, id_from=lo, id_to=hi, floor_ts=None)
        lost = {port: {"notices": n, "first": raw} for port, (raw, n) in found.items()}
        lost.update((port, {"notices": 0, "first": text})
                    for port, text in _loss_without_row(pending, found, first, last).items())
        trimmed = store.session_trimmed(session)

        def build(job: _ExportJob) -> str:
            tmp_path = job.mkstemp("bundle", ".zip")
            db_path = job.mkstemp("bundle", ".db")
            try:
                # `hi`, not session["end_id"]: for a session still running that is None,
                # and export_session_db would re-resolve it to MAX(id) inside the worker
                # thread, seconds after every other member froze its span. The copied
                # session row keeps end_id NULL - the session is still open in the copy.
                store.export_session_db(
                    db_path, id_from=lo, id_to=hi, session=session, on_open=job.on_open,
                    def_lookback=PLOT_DEF_LOOKBACK,
                )
                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    written = ["capture.db"]
                    zf.write(db_path, "capture.db")
                    for arcname, lines in entries:
                        # force_zip64: the size is not known here, and without it zipfile
                        # fails the whole bundle once a member passes 2 GiB.
                        with zf.open(_zip_member(arcname), "w", force_zip64=True) as fh:
                            for chunk in _chunked(lines):
                                job.checkpoint()   # a member can take as long as the copy
                                fh.write(chunk.encode())
                        written.append(arcname)
                    written.append("manifest.json")
                    manifest = {
                        "session": session["name"],
                        "id": session["id"],
                        "from_ts": session["started_ts"],
                        "to_ts": session["ended_ts"],
                        # The id span every member covers, which for an open session is
                        # narrower than the session itself and is otherwise unrecoverable
                        # from the zip. Not the first line still stored: that would make a
                        # trimmed run read as a whole, shorter one; `trimmed` says so.
                        "from_id": lo,
                        "to_id": hi,
                        "trimmed": trimmed,
                        "daemon_version": __version__,
                        # Notices of lost lines, by port. One can be stored after the session
                        # ended, and then no other member of the zip shows it.
                        "lost": lost,
                        # After the members are written, so the decoders have learned every
                        # definition in the span.
                        "plots": [m.manifest() for m in plots],
                        "files": written,
                    }
                    zf.writestr(_zip_member("manifest.json"), json.dumps(manifest, indent=2))
            finally:
                job.remove(db_path)
            return tmp_path

        return build

    @app.post("/purge")
    async def purge(request: Request, body: PurgeBody):
        """Delete captured lines by session, time, or id range (SPEC 3.4).

        Exactly one selector is required. `dry_run` reports what would go without touching
        anything, which is what makes this safe to offer at all: a purge is not recoverable,
        so the count is available before the delete rather than only after it.
        """
        store = _store(request)
        selectors = [
            body.session is not None,
            body.before_ts is not None,
            body.id_from is not None or body.id_to is not None,
            body.all,
        ]
        if sum(selectors) != 1:
            return _bad_request(
                "exactly one of session, before_ts, id_from/id_to, all is required"
            )
        if body.session is not None:
            session = store.resolve_session(body.session)
            if session is None:
                return _bad_request(f"no such session: {_excerpt(body.session)}")
            lo, hi = store.session_span(session)
        elif body.before_ts is not None:
            # JSON `NaN` and `-Infinity` parse as floats and select nothing: a silent `deleted: 0`.
            if not math.isfinite(body.before_ts):
                return _bad_request("before_ts must be a finite number")
            # "Older than T" with T in the future selects the whole capture, including the
            # running session, which is what `all` is for. A minute of slack covers clock
            # skew between a client and the daemon.
            if body.before_ts > time.time() + PURGE_FUTURE_SKEW_S:
                return _bad_request(
                    "before_ts is in the future; use all: true to delete the whole capture"
                )
            # By `ts`, not as an id range: `ts` is not monotonic in id, so `1..newest id
            # before T` also covered newer rows and missed older ones (CAPTURE-1).
            n, lo_id, hi_id = await store.before_ts_span_safe(body.before_ts)
            # n == 0 must return here: hi_id is None then, which would unbound the delete.
            if body.dry_run or n == 0:
                return {"deleted": n, "id_from": lo_id, "id_to": hi_id, "dry_run": body.dry_run}
            # Bounded by the span just counted, so a row committed since (before_ts can be
            # up to a minute ahead) is not deleted outside the span this reports (class 17).
            deleted = await store.delete_before_ts(body.before_ts, max_id=hi_id)
            log.warning("storage: purged %d lines older than %s on request", deleted,
                        body.before_ts)
            return {"deleted": deleted, "id_from": lo_id, "id_to": hi_id, "dry_run": False}
        elif body.all:
            lo, hi = 1, store.max_id()
        else:
            lo = body.id_from if body.id_from is not None else 1
            hi = body.id_to if body.id_to is not None else store.max_id()
        if hi < lo:
            return {"deleted": 0, "id_from": lo, "id_to": hi, "dry_run": body.dry_run}
        if body.dry_run:
            # Off the loop: this counts the whole selected range. count_lines drops a
            # bound that spans the capture itself, so the range goes across as selected.
            n = await store.count_lines_safe(id_from=lo, id_to=hi)
            return {"deleted": n, "id_from": lo, "id_to": hi, "dry_run": True}
        deleted = await store.delete_range(lo, hi)
        log.warning("storage: purged %d lines (ids %d-%d) on request", deleted, lo, hi)
        return {"deleted": deleted, "id_from": lo, "id_to": hi, "dry_run": False}

    @app.post("/send")
    async def send(request: Request, body: SendBody):
        try:
            port = _resolve_port(_ports(request), body.port)
        except PortError as exc:
            return _bad_request(str(exc))
        quiet = _quiet()
        try:
            row = await _while_client(
                request, quiet, _send_raw(_store(request), port, body.line, body.eol, quiet))
        except PortError as exc:
            return _send_refused(exc)
        if isinstance(row, JSONResponse):
            return row
        # The tx row's id: a `since_id` anchor for reading what the board answered.
        out = {"ok": True, "line_id": row["id"]}
        return {**out, "not_recorded": row["not_recorded"]} if "not_recorded" in row else out

    @app.post("/break")
    async def send_break(request: Request, body: BreakBody):
        try:
            port = _resolve_port(_ports(request), body.port)
        except PortError as exc:
            return _bad_request(str(exc))
        try:
            _refuse_if_locked(_store(request))
            await port.send_break(body.ms)
        except PortError as exc:
            return _send_refused(exc)
        return {"ok": True}

    @app.post("/cmd")
    async def cmd(request: Request, body: CmdBody):
        try:
            port = _resolve_port(_ports(request), body.port)
        except PortError as exc:
            return _bad_request(str(exc))
        quiet, store = _quiet(), _store(request)

        async def run() -> dict[str, Any]:
            return await _until_stopped(
                store, _send_cmd(store, port, body.cmd, body.timeout_ms, body.eol, quiet),
                _CMD_SHUTDOWN_MSG)

        try:
            return await _while_client(request, quiet, run())
        except PortError as exc:
            return _send_refused(exc)
        except CaptureStopped:
            return JSONResponse(status_code=503, content={"error": _CMD_SHUTDOWN_MSG})

    @app.get("/lines")
    async def lines(
        request: Request,
        port: str | None = None,
        chan: list[Chan] | None = Query(default=None),  # noqa: B008 - FastAPI query param
        match: str | None = None,
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        since_ts: UrlFloat | None = None,
        until_ts: UrlFloat | None = None,
        last_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
        session: str | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        limit: Annotated[UrlUInt, Query(ge=0)] = 100,  # noqa: B008 - 0 is the no-backfill probe
        order: Literal["desc", "asc"] = "desc",
        data: UrlBool = True,
        context: Annotated[UrlUInt, Query(ge=0, le=p.CONTEXT_MAX)] = 0,
    ) -> dict[str, Any]:
        bad = (
            await _check_match(match) or _check_window(since_ts, until_ts)
            or _unknown_port(request, port)
        )
        if bad is None and context and (
            refusal := p.context_refusal(context, limit, has_match=bool(match))
        ):
            bad = _bad_request(refusal)
        if bad is not None:
            return bad
        store = _store(request)
        win = await _resolve_window(store, session, id_to, since_ts, until_ts, last_ms)
        try:
            rows, truncated = await _for_client(request, store.query_lines_safe(
                port=port, chans=chan, match=match, since_id=since_id, limit=limit,
                order=order, data=data, context=context, **win.scope,
            ))
        except MatchBudgetExceeded as exc:
            return _bad_request(str(exc))
        body = {"lines": rows, "truncated": truncated}
        # A context answer can hold 21 times a page, and FastAPI's own encoding of a dict walks
        # every value in Python on the loop.
        return JSONResponse(body) if context else body

    @app.get("/lines/export")
    async def lines_export(
        request: Request,
        port: str | None = None,
        chan: list[Chan] | None = Query(default=None),  # noqa: B008 - FastAPI query param
        match: str | None = None,
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        since_ts: UrlFloat | None = None,
        until_ts: UrlFloat | None = None,
        last_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
        session: str | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        format: str = "text",
        data: UrlBool = True,
    ):
        """Every matching line, ascending by id, streamed. No limit and no row cap: a
        truncated stream cannot be signalled once the headers are away, and both clients
        (CLI, browser fetch) see a broken stream as an error."""
        if format not in _LINES_EXPORT:
            return _bad_request("format must be 'text', 'jsonl' or 'csv'")
        bad = (
            await _check_match(match) or _check_window(since_ts, until_ts)
            or _unknown_port(request, port)
        )
        if bad is not None:
            return bad
        store = _store(request)
        win = await _resolve_window(
            store, session, id_to, since_ts, until_ts, last_ms, freeze=True
        )
        win = await _named_by_ids(store, win, since_id)
        try:
            rows = await store.open_lines_export(
                port=port, chans=chan, match=match, since_id=since_id, data=data,
                **win.scope,
            )
            pulled = await _pull_first(rows)
        except MatchBudgetExceeded as exc:
            return _bad_request(str(exc))
        render, media, ext = _LINES_EXPORT[format]
        if format == "text":
            out = _text_lines(
                pulled, show_port=port is None and _several_ports(request),
                show_date=await _spans_days(store, port=port, since_id=since_id, **win.scope),
            )
        else:
            out = render(pulled)
        return _ClosingStream(
            _chunked(out),
            store=store,
            source=rows,
            media_type=media,
            headers=_attachment(export_filename("lines", win.name, win.lo, win.hi, ext)),
        )

    @app.get("/can/frames")
    async def can_frames(
        request: Request,
        port: str | None = None,
        bus: UrlUInt | None = Query(default=None, ge=p.CAN_BUS_MIN, le=p.CAN_BUS_MAX),  # noqa: B008
        id: str | None = None,
        last_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
        since_ts: UrlFloat | None = None,
        until_ts: UrlFloat | None = None,
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        session: str | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        limit: Annotated[UrlUInt, Query(ge=0)] = 100,  # noqa: B008 - 0 is the no-backfill probe
        format: str = "json",
    ):
        if format not in ("json", *_CAN_EXPORT):
            return _bad_request("format must be 'json', 'csv' or 'candump'")
        bad = _check_window(since_ts, until_ts) or _unknown_port(request, port)
        if bad is not None:
            return bad
        if format == "candump" and port is None and _several_ports(request):
            return _bad_request("format=candump has no port column, and this capture has several "
                                "ports: choose one with port=")
        can_ids: list[int] = []
        can_ranges: list[tuple[int, int]] = []
        if id is not None:
            for element in id.split(","):
                if not element:
                    return _bad_request("empty can id in list")
                ends = element.split("-")
                try:
                    if len(ends) > 2:
                        raise p.ProtocolError("more than one dash")
                    low, high = p.parse_hex_int(ends[0]), p.parse_hex_int(ends[-1])
                except p.ProtocolError:
                    return _bad_request(f"bad can id: {_excerpt(element)}")
                if max(low, high) > p.CAN_ID_MAX_EXT:
                    return _bad_request(f"can id out of range: {element}")
                if low > high:
                    return _bad_request(f"can id range is reversed: {element}")
                if len(ends) == 1:
                    can_ids.append(low)
                else:
                    can_ranges.append((low, high))
            if len(can_ranges) > MAX_CAN_RANGES:
                return _bad_request(f"at most {MAX_CAN_RANGES} can id ranges")
        store = _store(request)
        win = await _resolve_window(
            store, session, id_to, since_ts, until_ts, last_ms, freeze=format in _CAN_EXPORT
        )
        window = dict(port=port, bus=bus, can_ids=can_ids, can_ranges=can_ranges,
                      since_id=since_id, **win.scope)
        if format in _CAN_EXPORT:
            win = await _named_by_ids(store, win, since_id)
            frames = await store.open_can_export(**window)
            render, media, ext = _CAN_EXPORT[format]
            return _ClosingStream(
                _chunked(render(frames)),
                store=store,
                source=frames,
                media_type=media,
                headers=_attachment(export_filename("can", win.name, win.lo, win.hi, ext)),
            )
        rows, truncated, next_since_id = await _for_client(
            request, store.can_frames_page_safe(limit=limit, **window))
        return {"frames": rows, "truncated": truncated, "next_since_id": next_since_id}

    @app.get("/can/ids")
    async def can_ids(
        request: Request,
        port: str | None = None,
        bus: UrlUInt | None = Query(default=None, ge=p.CAN_BUS_MIN, le=p.CAN_BUS_MAX),  # noqa: B008
        last_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
        since_ts: UrlFloat | None = None,
        until_ts: UrlFloat | None = None,
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        session: str | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        limit: Annotated[UrlUInt, Query(ge=0, le=MAX_LINE_ID)] = CAN_IDS_MAX,  # noqa: B008
        gap_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
    ) -> Any:
        bad = _check_window(since_ts, until_ts) or _unknown_port(request, port)
        if bad is not None:
            return bad
        store = _store(request)
        win = await _resolve_window(store, session, id_to, since_ts, until_ts, last_ms)
        try:
            rows, truncated = await _for_client(request, store.query_can_ids_safe(
                port=port, bus=bus, since_id=since_id, limit=limit, gap_ms=gap_ms, **win.scope,
            ))
        except ReadBudgetExceeded as exc:
            return _bad_request(str(exc))
        return {"ids": rows, "truncated": truncated}

    # Meta learned from stored `!pd` rows for a port the manager has no decoder for, kept
    # per alias: the scan behind it covers PLOT_DEF_LOOKBACK ids and the web UI's seed makes
    # one call per port. A detached board stores no new rows, so the entry stays true until
    # the capture is replaced (cleared below) or the alias attaches (dropped in POST /ports).
    detached_meta: dict[str, dict[str, dict[str, Any]]] = {}
    detached_capture = ""

    @app.get("/plot/channels")
    async def plot_channels(
        request: Request,
        port: str | None = None,
        limit: Annotated[UrlUInt, Query(ge=0, le=MAX_LINE_ID)] = PLOT_CHANNELS_MAX,  # noqa: B008
    ) -> Any:
        nonlocal detached_capture
        if bad := _unknown_port(request, port):
            return bad
        store = _store(request)
        manager = _ports(request)
        by_port = manager.plot_channel_meta_by_port()
        if store.capture_id != detached_capture:
            detached_meta.clear()
            detached_capture = store.capture_id
        out = []
        # `port` narrows to one board. Channel names are unique only within a port, so
        # two boards declaring "temp" otherwise merge into one channel carrying both
        # boards' samples under whichever unit was declared last (SPEC 9.2).
        rows = await store.query_plot_channels_safe(port=port)
        limit = min(limit, PLOT_CHANNELS_MAX)
        truncated = len(rows) > limit
        if truncated:
            # The most recently sampled, still listed by name.
            rows = sorted(
                heapq.nlargest(limit, rows, key=lambda r: r["last_line_id"]),
                key=lambda r: r["name"],
            )
        for ch in rows:
            # Always the row's own board's definitions (class 57). A board with no decoder
            # (detached, or mid-reconnect) has them learned from its own stored `!pd` rows.
            row_port = ch.get("port")
            if row_port not in by_port:
                meta = detached_meta.get(row_port)
                if meta is None:
                    dec = p.PlotDecoder()
                    await learn_stored_plot_defs(store, row_port, dec)
                    meta = detached_meta[row_port] = dec.channel_meta()
                by_port[row_port] = meta
            m = by_port[row_port].get(ch["name"], {})
            out.append(
                {
                    "name": ch["name"],
                    "port": ch.get("port"),
                    "sid": ch["sid"],
                    "type": m.get("type"),
                    "unit": m.get("unit"),
                    "scale": m.get("scale"),
                    "kind": m.get("kind", "analog"),
                    "labels": m.get("labels"),
                    "group": m.get("group"),
                    "bit": m.get("bit"),
                    "last_value": ch["last_value"],
                    "last_tick": ch["last_tick"],
                    "last_ts": ch["last_ts"],
                    "count": ch["count"],
                }
            )
        # Every port with stored points, whatever `port` selected: an unfiltered row names
        # only the newest sample's port, so a board shadowed on every name is listed here.
        return {"channels": out, "truncated": truncated, "ports": await store.plot_ports_safe()}

    @app.get("/plot/series")
    async def plot_series(
        request: Request,
        name: str,
        port: str | None = None,
        last_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        session: str | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        limit: Annotated[UrlUInt, Query(ge=0)] = 10000,  # noqa: B008
        decimate: Annotated[UrlInt, Query(le=MAX_DECIMATE)] = 1,  # noqa: B008
    ) -> Any:
        if bad := _unknown_port(request, port):
            return bad
        span = _session_range(_store(request), session)
        id_from, id_to = span.id_from, _upper_bound(span.id_to, id_to)
        points = await _for_client(request, _store(request).query_plot_series_safe(
            name=name, port=port, last_ms=last_ms, since_id=since_id,
            id_from=id_from, id_to=id_to, limit=limit, decimate=decimate,
        ))
        return {"name": name, "port": port, "points": points}

    @app.get("/plot/history")
    async def plot_history(
        request: Request,
        names: str,
        port: str,
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        from_ts: UrlFloat | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        bucket_ms: Annotated[UrlUInt, Query(ge=0, le=MAX_MS)] = 0,  # noqa: B008
    ) -> Any:
        name_list = [n for n in names.split(",") if n]
        if from_ts is not None and not math.isfinite(from_ts):
            return _bad_request("from_ts must be a finite number")
        bad = _check_names(name_list) or _unknown_port(request, port)
        if bad is not None:
            return bad
        if len(name_list) > MAX_HISTORY_NAMES:
            return _bad_request(f"names: at most {MAX_HISTORY_NAMES}")
        page = await _store(request).query_plot_history_safe(
            names=name_list, port=port, id_from=None if since_id is None else since_id + 1,
            id_to=id_to, from_ts=from_ts, bucket_ms=bucket_ms,
        )
        return {"names": name_list, "port": port, **page}

    @app.get("/plot/export")
    async def plot_export(
        request: Request,
        names: str | None = None,
        last_ms: UrlUInt | None = Query(default=None, ge=0, le=MAX_MS),  # noqa: B008
        since_id: UrlInt | None = Query(default=None, ge=MIN_LINE_ID, le=MAX_LINE_ID),  # noqa: B008
        since_ts: UrlFloat | None = None,
        until_ts: UrlFloat | None = None,
        session: str | None = None,
        id_to: UrlUInt | None = Query(default=None, ge=0, le=MAX_LINE_ID),  # noqa: B008
        format: str = "long",
        port: str | None = None,
        decode: UrlBool = False,
        changes: UrlBool = False,
        deadband: str | None = None,
    ):
        # `port` scopes to one board: channel names are unique only within a port (SPEC
        # 9.2), so two boards declaring the same name otherwise interleave in one column.
        store = _store(request)
        if names is not None:
            name_list = [n for n in names.split(",") if n]
            if (bad := _check_names(name_list)) is not None:
                return bad
        if format not in ("long", "wide"):
            return _bad_request("format must be 'long' or 'wide'")
        bad = _check_window(since_ts, until_ts) or _unknown_port(request, port)
        if bad is not None:
            return bad
        if names is None:   # every channel
            name_list = store.stored_plot_names()
        wanted = None if names is None else name_list
        if changes and not decode:
            return _bad_request("changes requires decode")
        if deadband is not None and not changes:
            return _bad_request("deadband requires changes")
        try:
            bands = _parse_deadband(deadband, name_list)
        except ValueError as exc:
            return _bad_request(str(exc))
        # One window for every store call below: the capture keeps growing, so the
        # definitions and the anchor would otherwise describe a different window from the
        # one the CSV then streams.
        win = await _resolve_window(
            store, session, id_to, since_ts, until_ts, last_ms, freeze=True
        )
        id_to = win.scope["id_to"]
        win = await _named_by_ids(store, win, since_id)
        if since_id is not None:
            # Exclusive, as on /lines, folded into the scope's inclusive lower id. Clamped
            # so the bound still binds as an SQLite integer: nothing follows the last id.
            lower = min(since_id, MAX_LINE_ID - 1) + 1
            win.scope["id_from"] = max(lower, win.scope["id_from"] or lower)
        if wanted is None and bands:
            # Of every channel in the capture, only those of this window are exported. An
            # empty window has none, and is a header whatever the band names.
            here = {n for sid in await store.export_sids_safe(names=None, port=port, **win.scope)
                    for n in await store.export_names_safe(port=port, sid=sid, **win.scope)}
            if here and (stray := [n for n in bands if n not in here]):
                return _bad_request(f"deadband names no exported channel: {_excerpt(stray[0])}")
        stream: str | None = None   # the one a wide file is of
        if format == "wide":
            sids = await store.export_sids_safe(names=wanted, port=port, **win.scope)
            if len(sids) > 1:
                parts = [f"{'ad-hoc !p' if sid is None else f'stream {sid}'}: " + ", ".join(
                    await store.export_names_safe(port=port, sid=sid, **win.scope))
                    for sid in sids]
                return _bad_request("wide export requires all channels to share one stream; "
                                    + "; ".join(parts))
            stream = sids[0] if sids else None
            if wanted is None:
                name_list = await store.export_names_safe(
                    port=port, sid=stream, **win.scope) if sids else []
        # Every requested name is checked on every path, not only when the selection is
        # empty: the summary lookup is cheap. A name with no points in this window is still
        # known, so an empty window remains a header-only 200.
        known = {ch["name"] for ch in await store.query_plot_channels_safe(port=port)}
        unknown = [n_ for n_ in wanted or () if n_ not in known]
        if unknown:
            return _bad_request(
                "no such plot channel: " + _excerpt(", ".join(unknown)) + "; see /plot/channels"
            )
        first_id = await store.first_export_line_id_safe(
            names=wanted, port=port, **win.scope
        )
        decs: dict[str, p.PlotDecoder] | None = None
        defs: list[tuple[int, str, str]] = []
        header = name_list
        # `long` carries each channel's unit, which only its definition says.
        if (decode or format == "long") and first_id is not None:
            decs, defs, labels = await _plot_export_defs(
                store, port=port, names=name_list, first_id=first_id, id_to=id_to,
                sid=stream,
            )
            header = labels if decode else name_list
            # Judged over the window's own definitions too: a channel first declared inside
            # it is absent from the primed set, and the band would pass and do nothing.
            judged = [*decs.values(), *_def_decoders(raw for _id, _port, raw in defs)]
            label_bands = [n for n in bands if _renders_as_label(judged, n)]
            if label_bands:
                return _bad_request(
                    "deadband is numeric, but " + ", ".join(label_bands)
                    + " renders as a label (an enum or a decoded bit lane)"
                )
        # open_plot_export, not iter_plot_export: an in-memory capture has no private read
        # connection, so its generator must be drained on the loop (see store.py).
        rows = await store.open_plot_export(names=wanted, port=port, **win.scope)
        rendered = _export_rows(rows, decs, defs, decode)
        if format == "wide":
            lines = _csv_wide(rendered, name_list, header, changes=changes, bands=bands)
        else:
            lines = _csv_long(_changes_long(rendered, bands) if changes else rendered)
        return _ClosingStream(
            _chunked(lines),
            store=store,
            source=rows,
            media_type="text/csv",
            headers=_attachment(export_filename("plot", win.name, win.lo, win.hi, "csv")),
        )

    @app.post("/wait")
    async def wait(request: Request, body: WaitBody):
        return await _judge(request, body, _do_wait)

    @app.post("/assert")
    async def assert_(request: Request, body: AssertBody):
        return await _judge(request, body, _do_assert)

    @app.post("/marker")
    async def marker(request: Request, body: MarkerBody):
        # /marker is the only path whose `port` reaches store.add_line without passing
        # through _resolve_port(), so the alias grammar is enforced here instead.
        # Unchecked, the max_length on `text` is defeated through the field beside it: the
        # port is stored verbatim on the row, so a 100k-char or control-byte port writes
        # exactly the garbage into the capture that bounding `text` exists to keep out.
        # Empty or omitted stays legal, a marker need not name a port (SPEC 3.5).
        if body.port and not ALIAS_RE.fullmatch(body.port):
            return _bad_request(f"invalid port: {body.port[:64]!r}")
        if bad := _unknown_port(request, body.port or None):
            return bad
        store = _store(request)
        await _refuse_unrecorded(store, "no marker was stored")
        row = asyncio.ensure_future(store.add_line(
            ts=time.time(),
            port=body.port or "",
            dir="-",
            chan="marker",
            seq=None,
            raw=body.text,
        ))
        row.add_done_callback(lambda f: f.cancelled() or f.exception())   # nobody may read it
        # A lock that began with this row holds it for as long as it lasts, past any client's
        # patience. The row is queued by then, so the answer says that it will be stored.
        while not (await asyncio.wait({row}, timeout=TX_ROW_WAIT_S))[0]:
            if why := store.lock_text():
                raise StarletteHTTPException(
                    503, f"{why}; the marker is queued and is stored once it is released")
        return {"line_id": row.result()["id"]}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket, port: str | None = None):
        await websocket.accept()
        if port is not None and websocket.app.state.ports.get(port) is None:
            # Live-only surface: no row can ever carry an unattached alias, so the client
            # would sit on a healthy socket forever. The read endpoints are exempt - a
            # detached port's lines are still in the capture.
            await websocket.close(code=1008, reason=_ws_reason(f"no such port: {_excerpt(port)}"))
            return
        store: Store = websocket.app.state.store
        try:
            q = store.subscribe(port, as_json=True)   # rows arrive as their JSON text
            # The capture the queue's first row will belong to: read with no await since the
            # subscribe, so no change can fall between. Later changes arrive in the queue.
            head_capture = store.capture_id
        except StoreError as exc:
            if store.subscribers_closed:
                await websocket.close(code=1001, reason=str(exc))   # going away
            else:
                await websocket.close(code=1013)  # try again later: subscriber cap reached
            return

        # Two concurrent halves: a pump pushing rows out, and a receive loop whose only
        # job is to notice the disconnect. Without the receive loop, a client that goes
        # away while no rows are flowing leaks its queue and handler task until the
        # next broadcast happens to fail (Starlette surfaces disconnects via receive()).
        async def pump() -> None:
            nonlocal head_capture
            sent_capture: str | None = None
            while True:
                rows: list[Any] = []
                stopping = False
                try:
                    rows.append(await wait_for(q.get(), timeout=WS_KEEPALIVE_S))
                except asyncio.TimeoutError:  # not builtin TimeoutError on 3.10
                    # Idle keepalive (see WS_KEEPALIVE_S). An empty array is a well-formed
                    # frame under SPEC 3.4 - every client already loops over the rows - so
                    # no client needs to know this is a probe, and a vanished peer surfaces
                    # here as a failing send rather than never.
                    pass
                else:
                    # Coalesce whatever else is already queued into one frame (SPEC 3.4:
                    # each message is an array). A frame - and a json.dumps, and a TCP
                    # write - per row is what an attached subscriber costs at high line
                    # rates; every client renders on a timer anyway, so the coalescing is
                    # free on their side.
                    while len(rows) < WS_BATCH_MAX:
                        try:
                            rows.append(q.get_nowait())
                        except asyncio.QueueEmpty:
                            break
                    if None in rows:
                        # store.stop_subscribers()'s sentinel: the capture is closing. The
                        # rows queued ahead of it are still sent.
                        stopping = True
                        rows = rows[:rows.index(None)]
                    # A gap object at the head of the frame if rows were shed for this
                    # subscriber since the last one. In-band because an id gap cannot be
                    # inferred: `port=` filtering makes gaps legitimate. Clients that do not
                    # know the object skip it, having no "id", which is what they already do
                    # with anything unrecognised.
                    dropped = store.take_dropped(q)
                    if dropped:
                        rows.insert(0, _ws_json({"gap": dropped}))
                # The capture identity: on the first frame, ahead of everything else, so a
                # client can compare it against what it held before the socket opened, and
                # again where it changes under a live connection (a purge that took the
                # highest id). A client reads a change as "the ids you hold name nothing
                # now" and re-seeds. Keepalives carry the first one too, so a silent target
                # still tells a reconnected client within WS_KEEPALIVE_S.
                # A change arrives in the queue (store.CaptureMark) at the point it happened:
                # rows queued ahead of it are the old capture's, and a token put in front of
                # them had a client take their ids as the new capture's. One shed from a full
                # queue had nothing older behind it, so it names the whole frame.
                shed = store.take_shed_capture(q)
                if shed is not None:
                    head_capture = shed
                rows, head_capture, sent_capture = _capture_frame(
                    rows, head_capture, sent_capture)
                # Every element is already JSON text (the store serialised each row once
                # for all subscribers), so the frame is a join, not a second encode.
                await websocket.send_text("[" + ",".join(rows) + "]")
                if stopping:
                    return

        async def watch() -> None:
            try:
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
            except (WebSocketDisconnect, RuntimeError):
                return

        pump_task = asyncio.create_task(pump())
        watch_task = asyncio.create_task(watch())
        try:
            # FIRST_COMPLETED: either half ending ends the connection. Waiting on the
            # receive loop alone left a socket that had lost its pump open and looking
            # healthy while delivering nothing for the rest of its life.
            await asyncio.wait({pump_task, watch_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (pump_task, watch_task):
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            store.unsubscribe(q)
            with suppress(Exception):
                if store.capture_error and not store.subscribers_closed:
                    # No row will come again. A client that connects anew is let in: the web
                    # UI does, and shows why the capture stopped.
                    await websocket.close(code=1011, reason=_ws_reason(store.capture_error))
                else:
                    await websocket.close()


class _ClosingStream(StreamingResponse):
    """StreamingResponse that closes its row source however the response ends.

    A client that leaves mid-stream, or the web UI's preflight (headers, then abort), left
    the source generator suspended until collected, holding a read snapshot that stops every
    WAL checkpoint meanwhile. `source` is the store's generator under the rendering chain.

    It also ends when the daemon stops, without the final chunk, so the client sees a broken
    download. A long export would only be cut later, at the end of the graceful wait. With a
    client that has stopped reading it still is: uvicorn waits for what was sent to drain.
    """

    def __init__(
        self, content: Iterable[str], *, store: Store, source: Any, **kwargs: Any
    ) -> None:
        super().__init__(content, **kwargs)
        self._source = source
        self._stopped = store._subscribers_stopped

    async def __call__(self, scope, receive, send) -> None:
        # anyio's cancel, not the task's own: it waits for a page being read on a worker.
        body = anyio.CancelScope()
        stop = asyncio.ensure_future(self._stopped.wait())
        stop.add_done_callback(lambda f: None if f.cancelled() else body.cancel())
        try:
            with body, suppress(ReadStopped):   # the page the stop cut, before the cancel
                await super().__call__(scope, receive, send)
        finally:
            stop.cancel()
            # No worker is inside next() here: starlette's threadpool hop is not abandoned
            # on cancellation, so the page in progress has returned before this runs.
            close = getattr(self._source, "close", None)   # a list (in-memory) has none
            if close is not None:
                with suppress(ValueError):   # "generator already executing"
                    close()


# (port, sid, channel name) -> (type, unit), from the last `!pd` that declared it.
_Declared = dict[tuple[str, Any, str], tuple[str, str | None]]


class _PlotMember(NamedTuple):
    """One plot CSV of a bundle, as the manifest describes it."""

    file: str
    port: str
    sid: str | None
    names: list[str]
    header: list[str]
    declared: _Declared   # filled as the member is written

    def manifest(self) -> dict[str, Any]:
        """The units are here because a wide CSV has no place for them. A channel redefined
        during the session shows its last type and unit."""
        channels = []
        for name, column in zip(self.names, self.header, strict=True):
            type_, unit = self.declared.get((self.port, self.sid, name), (None, None))
            channels.append({"name": name, "column": column, "type": type_, "unit": unit})
        return {"file": self.file, "port": self.port, "sid": self.sid, "channels": channels}


def _port_stem(stems: dict[str, str], port: str) -> str:
    """`port` as part of a bundle member's name.

    Two stored ports differing only outside [A-Za-z0-9._-] sanitise to one stem (stored rows
    are not held to the alias grammar), and a zip written twice under one name reads back only
    the second board's rows. The first port keeps the plain stem, the next gets -2.
    """
    if port not in stems:
        base = safe = _FILENAME_UNSAFE.sub("_", port)
        n = 1
        while base in stems.values():
            n += 1
            base = f"{safe}-{n}"
        stems[port] = base
    return stems[port]


def _zip_member(name: str) -> zipfile.ZipInfo:
    """A deflated member dated now: zipfile dates one opened by name 1980-01-01."""
    info = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


_END = object()


async def _pull_first(rows: Iterable[Any]) -> Iterable[Any]:
    """`rows` with its first item fetched now, off the loop.

    The first page runs before the 200 goes out, so a refusal it raises (a pattern over its
    budget) is a real 400 instead of a body cut after the headers (SPEC 3.1).
    """
    it = iter(rows)
    first = await asyncio.to_thread(next, it, _END)
    return it if first is _END else itertools.chain((first,), it)


def _capture_frame(
    items: list[Any], head: str, sent: str | None
) -> tuple[list[Any], str, str | None]:
    """One /ws frame's items with the capture identity placed (SPEC 3.4).

    `head` is the capture the first item belongs to and `sent` the last one this socket
    named. The token goes first when they differ, and each store.CaptureMark stays where it
    was queued, unless it names the capture already sent. Returns the items, the capture the
    next frame starts in, and the one now sent.
    """
    out: list[Any] = []
    if head != sent:
        out.append(_ws_json({"capture": head}))
        sent = head
    for item in items:
        if isinstance(item, CaptureMark):
            head = item.capture
            if head == sent:
                continue
            sent = head
        out.append(item)
    return out, head, sent


def _ws_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _match_timeout(deadline: float) -> float:
    """Timeout for one search() call: the per-call ceiling, or what is left of the budget.

    A per-call ceiling alone is unbounded across millions of rows; a whole-query budget
    alone lets a single row spend all of it. Both are needed.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MatchBudgetExceeded(
            "match pattern exceeded the matching time budget; simplify the regex"
        )
    return min(MATCH_TIMEOUT_S, remaining)


def _line_matches(pattern: Any, text: str, deadline: float) -> bool:
    """Whether a user pattern matches a line as captured, or without its colour codes.

    The live half of the rule store._make_regexp applies in SQL (SPEC 3.4): either, not
    stripped only, so a pattern that names an escape still matches. Each search has its own
    per-call ceiling.
    """
    try:
        if pattern.search(text, timeout=_match_timeout(deadline)) is not None:
            return True
        plain = without_sgr(text)
        return (plain is not None
                and pattern.search(plain, timeout=_match_timeout(deadline)) is not None)
    except TimeoutError:
        # regex raises the builtin TimeoutError when a single search is interrupted.
        # Translate it here, or it escapes the executor and becomes an opaque 500.
        raise MatchBudgetExceeded(
            "match pattern exceeded the matching time budget; simplify the regex"
        ) from None


def _search_batch(pattern, texts: list[str]) -> int | None:
    """Return the index of the first text matching `pattern`, or None.

    Called off the event loop so a slow pattern cannot stall it; batched so a burst of
    lines costs one executor hop, not one per row (per-row hops fall behind at high
    line rates, the subscriber queue then drops oldest, and a real match can be lost).

    The deadline is computed here rather than passed in so the signature stays (pattern,
    texts). Raises MatchBudgetExceeded rather than skipping the batch: silently dropping
    lines a hostile pattern was too slow to test would fabricate a "no match" verdict.
    """
    deadline = time.monotonic() + MATCH_BUDGET_S
    for i, text in enumerate(texts):
        if _line_matches(pattern, text, deadline):
            return i
    return None


# Live /wait and /assert scans get their own pool: on store.match_executor they queued
# behind analytics (plot series, counts, history regexes) and reported a match late.
LIVE_MATCH_WORKERS = 4
# How long past its window a live scan may take before its rows count as unjudged. Covers
# the post-deadline drain (a send can spend the whole window) and a short queue.
LIVE_SCAN_GRACE_S = 1.0
_UNJUDGED = object()


async def _live_scan(fn: Callable[..., Any], *args: Any, deadline: float) -> Any:
    """`fn(*args)` on the live pool, or _UNJUDGED once the window (plus grace) is over.

    Bounded by the window, not only by the match budget: a /wait of 2 s must not answer
    25 s later because the scan queued. The caller reports the unjudged rows in `dropped`,
    which already means "the window has holes, retry" (SPEC 3.4).
    """
    loop = asyncio.get_running_loop()
    work = loop.run_in_executor(_pool("live-match", LIVE_MATCH_WORKERS), fn, *args)
    try:
        return await wait_for(
            work, timeout=max(0.0, deadline - loop.time()) + LIVE_SCAN_GRACE_S
        )
    except asyncio.TimeoutError:   # not builtin TimeoutError on 3.10
        return _UNJUDGED


_SHUTDOWN_MSG = "daemon is shutting down; the wait was cut short"
_CMD_SHUTDOWN_MSG = "daemon is shutting down; the command was cut short"


async def _until_stopped(store: Store, aw: Awaitable[Any], msg: str) -> Any:
    """Await `aw`, raising CaptureStopped(msg) if the capture closes first.

    A send can hold a handler for its whole timeout, so a shutdown would wait past uvicorn's
    graceful wait and the call be cancelled into a 500.
    """
    work = asyncio.ensure_future(aw)
    stop = asyncio.ensure_future(store._subscribers_stopped.wait())
    try:
        await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()
        await _end_work(work)
    if work.cancelled():
        raise CaptureStopped(msg)
    return work.result()


async def _end_work(work: asyncio.Future) -> None:
    """Cancel `work` if it still runs, and wait until it has cleaned up."""
    if not work.done():
        work.cancel()
        await asyncio.wait({work})
    if not work.cancelled():
        # Retrieved on every exit: when the caller was cancelled in the tick `work`
        # failed, nothing else reads it and asyncio logs it as never retrieved.
        work.exception()


def _quiet() -> asyncio.Event:
    """Clear while a request has a line of its own on the wire (see _while_client)."""
    quiet = asyncio.Event()
    quiet.set()
    return quiet


_LEFT_PASSES = 5


async def _while_client(
    request: Request, quiet: asyncio.Event, aw: Coroutine[Any, Any, Any]
) -> Any:
    """Await `aw`, cancelling it once the client has left: uvicorn does not, and a request
    nobody waits for would go on writing to the board and holding its subscriber slot.

    Not while `quiet` is clear: a write cut off would leave a line on the wire with no tx row,
    and a command cut off would let the next one overlap its answer.
    """
    gone = asyncio.ensure_future(_client_left(request))
    work: asyncio.Future | None = None
    try:
        # A daemon that was suspended finds the request and its client's leaving together, and
        # the leaving is read a pass or two later: looked for first, or a command nobody waits
        # for any more would go out.
        for _ in range(_LEFT_PASSES):
            await asyncio.sleep(0)
        if gone.done():
            return _client_gone()
        work = asyncio.ensure_future(aw)
        await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            await quiet.wait()   # set again however the send ends
    finally:
        gone.cancel()
        if work is None:
            aw.close()
        else:
            await _end_work(work)
    return _client_gone() if work.cancelled() else work.result()


def _refuse_if_locked(store: Store) -> None:
    """Refuse a send the capture could not record, nor its answer, while another process
    holds the write lock."""
    if why := store.still_locked():
        raise CaptureHeld(f"{why}; nothing was sent")


async def _refuse_unrecorded(store: Store, outcome: str) -> None:
    """Refuse a write to the capture itself while another process holds the write lock: it
    would wait for the lock, and be carried out after the client had given up on it. A lock
    that is gone within LOCK_PATIENCE_S, one short write of another program, refuses nothing."""
    deadline = time.monotonic() + LOCK_PATIENCE_S
    while why := store.find_lock():
        if time.monotonic() >= deadline:
            raise StarletteHTTPException(503, f"{why}; {outcome}")
        await asyncio.sleep(0.05)


def _send_refused(exc: PortError) -> JSONResponse:
    """A send's failure: a 503 when the capture is what failed it, else the request's 400."""
    if isinstance(exc, CaptureHeld):
        return JSONResponse(status_code=503, content={"error": str(exc)})
    return _bad_request(str(exc))


async def _send_cmd(
    store: Store, port: SerialPort, cmd: str, timeout_ms: int, eol: str | None,
    quiet: asyncio.Event, window: list[float] | None = None, watch: CaptureWatch | None = None,
) -> dict[str, Any]:
    """send_command, with `quiet` clear from when it goes out until it is over, and that
    moment appended to `window`, where `watch` opens again."""
    def locked() -> None:
        _refuse_if_locked(store)
        quiet.clear()
        if window is not None:
            window.append(asyncio.get_running_loop().time())
        if watch is not None:
            watch.reopen()

    try:
        return await port.send_command(cmd, timeout_ms, eol, locked=locked)
    finally:
        quiet.set()


async def _send_raw(
    store: Store, port: SerialPort, line: str, eol: str | None, quiet: asyncio.Event,
) -> dict[str, Any]:
    """send_raw, with `quiet` clear throughout: it waits for nothing longer than a write."""
    _refuse_if_locked(store)
    quiet.clear()
    try:
        row = await port.send_raw(line, eol)
        assert row is not None
        return row
    finally:
        quiet.set()


async def _judge(
    request: Request, body: WaitBody | AssertBody, handler: Callable[..., Awaitable[Any]]
) -> Any:
    """Run /wait or /assert. The watch is closed here, however the handler ends."""
    watch = CaptureWatch(_store(request), chan=body.chan, ports=_ports(request))
    try:
        return await _while_client(request, watch.quiet, handler(request, body, watch))
    except MatchBudgetExceeded as exc:
        # 400, not 408 or 500: the fault is the submitted pattern, and the CLI must map it
        # to exit 1. Exit 2 already means "pattern valid, nothing matched in the window",
        # and conflating a killed pattern with a real timeout would corrupt scripted flows.
        return _bad_request(str(exc))
    except CaptureStopped as exc:
        store = _store(request)
        why = None if store.subscribers_closed else store.capture_error
        return JSONResponse(status_code=503, content={"error": why or str(exc)})
    finally:
        watch.close()


class CaptureStopped(Exception):
    """The capture closed (store.stop()) or failed under a long poll, cutting its window short."""


def _verdict_rows(chan: str | None) -> dict[str, Any]:
    """The rows a verdict (/wait, /assert, live or retrospective) judges, as store filter terms.

    With no `chan`, only what the target sent (`dir` rx): the host's own rows (the call's
    send and earlier tx rows, markers, sys notices) describe the stimulus, so they would
    match their own text or make a silent window non-empty. A `chan` judges every row of
    that channel, whoever wrote it (SPEC 3.4). Either way only the named port's rows: a
    board's read also carries the daemon's port '' rows, a verdict's does not.
    """
    rows = {"chans": [chan], "dir": None} if chan else {"chans": None, "dir": "rx"}
    return {**rows, "own_rows": False}


def _in_rows(row: dict[str, Any], terms: dict[str, Any]) -> bool:
    """`row` against _verdict_rows' terms, as store._window_terms applies them in SQL."""
    return (not terms["chans"] or row["chan"] in terms["chans"]) and (
        terms["dir"] is None or row["dir"] == terms["dir"]
    )


# How long past its end a live window waits until what the ports had received by then is
# stored: two commit holds of the store, with room for a slow disk.
WINDOW_SETTLE_S = 0.5
# How long a marker or session change waits for another program's write lock on the capture.
LOCK_PATIENCE_S = 0.5
_SETTLE_POLL_S = 0.01
# A port settles its marks a loop pass or two after its rows are broadcast: a row is kept
# back that long before it is handed out behind later ones.
_SETTLE_PASSES = 5


class _WindowStart(NamedTuple):
    """What had been received when a live window opened: none of it is in the window."""

    marks: dict[str, RxMark]         # per port, what it had received
    queued: asyncio.Future | None    # Store.barrier: the rows already handed to the store
    cuts: dict[str, int]             # PortManager.cuts then
    ts: float                        # the host clock then


class _WindowEnd(NamedTuple):
    """What had been received when a live window ended."""

    last_id: int                 # with no `queued`: the newest id a row handed over can get
    marks: dict[str, RxMark]     # per port, what it still held
    queued: asyncio.Future | None   # Store.barrier: the rows already handed to the store
    host: bool                   # whether `chan` judges the host's own rows
    seen: Any                    # CaptureWatch.on_end's

    def unsettled(self) -> dict[str, int]:
        """Lines not stored yet, per port; "" for the host's own rows."""
        left = {alias: mark.left for alias, mark in self.marks.items() if mark.left}
        done = not self.host or self.queued is None or self.queued.done()
        return left if done else {**left, "": 1}

    def holds(self, row: dict[str, Any]) -> bool:
        """Whether `row` was received by then. Asked of rows already broadcast, so with
        `queued` not done they were all ahead of that barrier."""
        mark = self.marks.get(row["port"]) if row["dir"] == "rx" else None
        if mark is not None and mark.cut is not None:
            return row["id"] <= mark.cut
        if self.queued is None:
            return row["id"] <= self.last_id
        return not self.queued.done() or row["id"] <= self.queued.result()


# The channels that hold rows the host writes, and those only it writes.
_HOST_CHANS = ("cmd", "sys", "marker")


def _judges_board(chan: str | None) -> bool:
    """Whether a line lost on its way from the board can be missing from a verdict on `chan`."""
    return chan not in ("cmd", "sys")


class CaptureWatch:
    """A live view of the rows committed after the watch opened, for /wait and /assert.

    Both endpoints watch the same feed and differ only in the verdict they reach, so the
    ordering rules that make the watch correct live here rather than in each handler:
    the watermark is read before subscribing, a burst is drained past the deadline, the
    shed-row count follows the subscriber, and a window is judged over what was received
    from when it opened (unless it continues a stored search) until it ended by the clock,
    whenever that was stored. `_judge` closes it.
    """

    def __init__(
        self,
        store: Store,
        *,
        port: str | None = None,
        chan: str | None = None,
        maxsize: int = 2000,
        ports: PortManager | None = None,
    ) -> None:
        self._store = store
        self._ports = ports
        self.quiet = _quiet()
        self.port = port
        # Read as the window ends, by the clock: a verdict takes its counters from there.
        self.on_end: Callable[[], Any] = lambda: None
        self.end: _WindowEnd | None = None
        self._end_at: float | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._held: list[dict[str, Any]] = []   # rows that came since `end`
        self.start: _WindowStart | None = None
        self._continues = False
        self._early: list[dict[str, Any]] = []  # stored, their side of `start` not known yet
        self.unsettled: dict[str, int] = {}     # what last_batch could not wait for
        self._rows = _verdict_rows(chan)
        self._maxsize = maxsize   # only the drop-accounting tests pass a small one
        self._q: asyncio.Queue[dict[str, Any]] | None = None
        self._start_id = 0
        self._dropped = 0
        self._stopped = False

    def open(self) -> None:
        """Subscribe. Raises StoreError, which both callers answer with a 503.

        The window opens here unless it continues a stored search (open_after): a line
        received before this is not in it, however late the store commits it (a commit is
        held up to 100 ms, a write lock longer)."""
        # Read the watermark BEFORE subscribing: subscribe can only enqueue newer ids, so a
        # line committed between the two calls is still delivered. The other order could
        # enqueue a row and then read a max_id that already covers it, dropping a real match.
        if self._store.capture_error:       # failing just now: its feeds have been ended
            raise StoreError(self._store.capture_error)
        self._start_id = self._store.max_id()
        self._q = self._store.subscribe(self.port, maxsize=self._maxsize, own_rows=False)
        self._store.watching += 1
        self._store.hurry()     # a hold already running was set at the longer interval
        if not self._continues:
            self._mark_start()

    def _mark_start(self) -> None:
        ports = self._ports
        self.start = _WindowStart(
            ports.mark_rx(self.port) if ports is not None else {}, self._store.barrier(),
            ports.cuts(self.port) if ports is not None else {}, time.time())

    def reopen(self) -> None:
        """The window opens only now (a queued command got its turn): what came since open()
        is not in it either. Nothing for a window that continues a stored search."""
        q = self._q
        if q is None or self.start is None:
            return
        while not q.empty():
            if q.get_nowait() is None:     # store.stop_subscribers()'s sentinel
                self._stopped = True
        self._store.take_dropped(q)        # shed ahead of the window: not a hole in it
        self._early = []
        self._start_id = self._store.max_id()
        self._mark_start()

    def _sift(self) -> list[dict[str, Any]]:
        """Take from `_early` the rows whose side of the start is known; those in the window."""
        early, self._early, rows = self._early, [], []
        for row in early:
            since = self._from_start(row)
            if since is None:
                self._early.append(row)
            elif since:
                rows.append(row)
        return rows

    def _from_start(self, row: dict[str, Any]) -> bool | None:
        """Whether `row`, just broadcast, came since the window opened; None when its port
        has not yet stored everything it had received by then."""
        if self.start is None:
            return True
        mark = self.start.marks.get(row["port"]) if row["dir"] == "rx" else None
        if mark is not None:
            return None if mark.cut is None else row["id"] > mark.cut
        queued = self.start.queued
        return queued is None or (queued.done() and row["id"] > queued.result())

    async def already_there(
        self, pattern: str, hit: dict[str, Any], fresh_ms: int
    ) -> dict[str, Any] | None:
        """The newest line of `hit`'s port that matched `pattern` in the `fresh_ms` before the
        window opened, None if there is none. `hit` came in the window, so what its port had
        received before is stored."""
        start = self.start
        assert start is not None
        mark = start.marks.get(hit["port"]) if hit["dir"] == "rx" else None
        if mark is not None and mark.cut is not None:
            before = mark.cut
        elif start.queued is not None and start.queued.done():
            before = start.queued.result()
        else:
            before = self._start_id
        try:
            rows, _ = await self._store.query_lines_safe(
                match=pattern, limit=1, order="desc", port=hit["port"], id_to=before,
                since_ts=start.ts - fresh_ms / 1000.0,
                # Lines stamped before the clock stepped back are not recent ones.
                until_ts=start.ts + p.WINDOW_TS_SLACK_S, **self._rows)
        except MatchBudgetExceeded as exc:
            raise MatchBudgetExceeded(
                "the match came, and fresh_ms's search of the lines before the window took too "
                "long; shorten fresh_ms or simplify the regex") from exc
        return rows[0] if rows else None

    async def open_after(
        self, since_id: int, search: Callable[[dict[str, Any]], Awaitable[bool]]
    ) -> int:
        """`search` the rows already stored above `since_id`, then open(); the last id searched.

        `search` takes store filter terms and answers True to stop there, without opening. It
        runs twice: a long search is over before the subscription starts, or its queue would
        shed what arrives meanwhile, and the second covers only what the first one's time
        added. With next_batch's rows that is every candidate above `since_id`, once each.
        """
        async def done(id_from: int, id_to: int) -> bool:
            scope = {"port": self.port, **self._rows, "id_from": id_from, "id_to": id_to}
            return id_from <= id_to and await self.until_stopped(search(scope))

        top = self._store.max_id()
        if await done(since_id + 1, top):
            return top
        self._continues = True    # the window began at `since_id`
        self.open()
        await done(max(since_id, top) + 1, self._start_id)
        return self._start_id

    @property
    def opened_at(self) -> int:
        """The newest stored line when it opened: the live rows are the ones above."""
        return self._start_id

    def close(self) -> None:
        if self._q is not None:
            self._store.unsubscribe(self._q)
            self._store.watching -= 1
            self._q = None
        self._withdraw_end()

    def _withdraw_end(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self.end is not None and self.end.queued is not None:
            self.end.queued.cancel()
        self._timer = self.end = self._end_at = None

    def end_at(self, when: float) -> None:
        """The window ends at loop time `when`. On a timer, since the handler can be in a scan
        then; one that is over and is given a later end goes on as if it had not been."""
        if when == self._end_at:
            return
        self._withdraw_end()
        self._end_at = when
        self._timer = asyncio.get_running_loop().call_at(when, self._fix_end)

    def _fix_end(self) -> None:
        if self.end is not None:    # once: the handler can get here ahead of the timer
            return
        chans = self._rows["chans"] or ()
        host = any(c in _HOST_CHANS for c in chans)
        board = self._ports is not None and all(_judges_board(c) for c in chans)
        self.end = _WindowEnd(
            # A store that has stopped writing holds nothing back.
            self._store.max_queued_id() if self._store.writer_alive else MAX_LINE_ID,
            self._ports.mark_rx(self.port) if board else {},
            self._store.barrier(), host, self.on_end())

    async def last_batch(self) -> list[dict[str, Any]]:
        """The candidates still to judge of a window that has ended: next_batch's, once what
        had been received by the end is stored (`unsettled`: what was not in time), and none
        received later."""
        loop = asyncio.get_running_loop()
        if self.end is None:
            self._fix_end()
        assert self.end is not None
        until = loop.time() + WINDOW_SETTLE_S
        while True:
            self.unsettled = self.end.unsettled()
            # After that look, so what it found stored is in the queue. Kept drained
            # meanwhile, or a busy port's later rows shed the ones waited for.
            await self.next_batch(0)
            if not (self.unsettled or self._early) or self._stopped or loop.time() >= until:
                return [r for r in self._held if self.end.holds(r)]
            await asyncio.sleep(_SETTLE_POLL_S)

    def dropped_total(self) -> int:
        """Rows the feed shed for this subscriber, collecting anything shed since the last take.

        A scan is an await, so the writer keeps broadcasting during it and a burst past the
        queue can drop the very line being watched for. Reporting the count is what stops a
        hole in the window from reading as a clean "no match" or a clean "pass" (class 12).

        One property, not two: the earlier pair had a bare `dropped_so_far` reading only what
        the last batch had taken, and `/wait`'s match return used it, so rows shed during the
        scan that found the match went unreported.
        """
        if self._q is not None:
            self._dropped += self._store.take_dropped(self._q)
        # And the rows stored with their side of the window's start still not known.
        return self._dropped + len(self._early)

    async def until_stopped(self, aw: Awaitable[Any]) -> Any:
        """Await `aw` (the call's send), raising CaptureStopped if the capture closes first."""
        return await _until_stopped(self._store, aw, _SHUTDOWN_MSG)

    async def next_batch(self, remaining: float) -> list[dict[str, Any]] | None:
        """One wake-up's worth of candidate rows, or None if nothing arrived at all.

        Waits up to `remaining` seconds for a first row, then drains whatever else is
        already queued so a whole burst costs one executor hop. **The drain runs even when
        `remaining <= 0`**: `send` is given the same timeout as the whole window, so a
        command that consumes all of it leaves the deadline expired with a match already
        sitting in the queue, and answering "timeout" there is exit 2 on a run that
        actually matched.

        An empty list is not None: rows arrived but none cleared the watermark and channel
        filter, so the window is still live and the caller keeps waiting. Rows that came after
        the window's end are kept for last_batch, which tells what was received before it.
        """
        q = self._q
        if q is None:
            raise RuntimeError("CaptureWatch.next_batch before open()")
        if self.end is None and self._held:   # the end they came after was withdrawn
            held, self._held = self._held, []
            return held
        if self._stopped:
            raise CaptureStopped(_SHUTDOWN_MSG)
        rows: list[dict[str, Any]] = []
        if self._early:     # looked at again shortly: their port wakes after this handler
            remaining = min(remaining, _SETTLE_POLL_S)
        if remaining > 0:
            with suppress(asyncio.TimeoutError):  # not builtin TimeoutError on 3.10
                rows.append(await wait_for(q.get(), timeout=remaining))
        while True:
            try:
                rows.append(q.get_nowait())
            except asyncio.QueueEmpty:
                break
        self._dropped += self._store.take_dropped(q)
        if None in rows:
            # store.stop_subscribers()'s sentinel. The window cannot be judged to its end,
            # and saying "timeout" here reads to a caller as "the board stayed silent" - a
            # verdict over a window that was cut short. The rows ahead of it are handed out
            # first, since one of them may be the match; the next call raises.
            self._stopped = True
            rows = rows[:rows.index(None)]
            if not rows:
                raise CaptureStopped(_SHUTDOWN_MSG)
        if not rows and not self._early:
            return None
        self._early += [r for r in rows if r["id"] > self._start_id and _in_rows(r, self._rows)]
        rows = self._sift()
        for _ in range(_SETTLE_PASSES):
            if not self._early:
                break
            await asyncio.sleep(0)
            rows += self._sift()
            rows.sort(key=lambda r: r["id"])
        shed = len(self._early) - self._maxsize
        if shed > 0:    # counted, as the queue's own are
            del self._early[:shed]
            self._dropped += shed
        if self.end is not None:
            self._held += rows
            return []
        return rows


class _SendTally:
    """Writes attempted by one /wait, counted for the response.

    Mutable and shared with the repeat task, which is the only writer; the handler reads
    it after cancelling that task, or (on the match path) while it is still running, where
    a slightly stale count is preferable to holding a lock across the match scan.
    """

    __slots__ = ("sends", "failures")

    def __init__(self) -> None:
        self.sends = 0
        self.failures = 0


async def _repeat_send(
    ports: PortManager, alias: str, line: str, period_s: float, tally: _SendTally,
    eol: str | None, quiet: asyncio.Event,
) -> None:
    """Write `line` now, then every `period_s`, until cancelled.

    A failed write is counted, not fatal: the caller is typically racing a bootloader's
    autoboot window and starts the wait *before* powering the target, so "port is not
    connected" is the expected state for the first few ticks (SPEC 3.4).

    Only the first write that succeeds is stored as a tx row (see SerialPort.send_repeat).
    It counts when it is written: a capture that cannot store the row is not a failed write.

    The port is looked up by alias every tick, not captured once: an attach (which is what
    `POST /ports/{alias}/reconnect` performs) replaces the SerialPort object, and a
    captured one would go on failing against a dead handle for the rest of the window.
    """
    loop = asyncio.get_running_loop()
    next_at = loop.time()
    row: asyncio.Future | None = None
    while True:
        port = ports.get(alias)
        try:
            if port is None:   # detached mid-wait
                raise PortError(f"no such port: {alias}")
            quiet.clear()
            try:
                row = await port.send_repeat(line, eol, row)
            finally:
                quiet.set()
        except Exception as exc:
            # A write that fails is this tick's failure, not the loop's end, whatever it
            # raises. Logged once per task, so a dead port does not fill the log at 100 Hz.
            if tally.failures == 0:
                log.warning("repeat send on %s failed: %s", alias, exc)
            tally.failures += 1
        else:
            tally.sends += 1
        # Re-anchor rather than backfill (class 36): a write that blocked out several
        # periods must not be followed by that many writes back to back.
        next_at = max(next_at + period_s, loop.time())
        await asyncio.sleep(next_at - loop.time())


def _send_only_fields(body: WaitBody | AssertBody) -> str | None:
    """Refuse a field only `send` reads, given without `send`: accepted and ignored, the
    request would read as if it had been applied."""
    if body.send is None:
        if body.eol is not None:
            return "eol applies to send; set send too"
        if "send_mode" in body.model_fields_set:
            return "send_mode applies to send; set send too"
    return None


def _since_id_refusal(store: Store, body: WaitBody | AssertBody) -> str | None:
    """Why this `since_id` is unacceptable, or None if it is fine or not given."""
    if body.since_id is None:
        return None
    if body.send is not None:
        # A line older than the send would answer for it.
        return ("since_id does not combine with send; send first, then use the line_id of "
                "that send as since_id")
    newest = store.max_id()
    if body.since_id > newest:
        # A purge of the newest lines frees their ids, so no line may pass this one for hours.
        return f"since_id {body.since_id} is past the newest line ({newest}); was it purged?"
    return None


def _fresh_refusal(body: WaitBody | AssertBody) -> str | None:
    """Why this `fresh_ms` is unacceptable, or None if it is fine or not given."""
    if body.fresh_ms is None:
        return None
    if body.timeout_ms == 0:
        return "fresh_ms needs a live window (set timeout_ms too; --timeout on the CLI)"
    if body.since_id is not None:
        # That window begins at a line, and what came before it is what the caller left out.
        return "fresh_ms does not combine with since_id"
    if isinstance(body, AssertBody) and not body.expect:
        return "fresh_ms applies to expect; set expect too"
    return None


async def _stored_match(
    store: Store, watch: CaptureWatch, body: WaitBody
) -> dict[str, Any] | None:
    """The first stored line above `since_id` that matches; None once `watch` is open."""
    found: list[dict[str, Any]] = []

    async def search(scope: dict[str, Any]) -> bool:
        rows, _ = await store.query_lines_safe(match=body.match, limit=1, order="asc", **scope)
        found.extend(rows)
        return bool(rows)

    assert body.since_id is not None
    await watch.open_after(body.since_id, search)
    return found[0] if found else None


class _Losses:
    """The received lines a live window lost, per port: rx_dropped's rise. Made before the
    watch opens, with its port set."""

    def __init__(self, ports: PortManager, watch: CaptureWatch) -> None:
        self._ports, self._watch = ports, watch
        self._before = ports.rx_dropped_before(watch.port)
        self._opened = time.monotonic()
        self._watched = [pt for pt in ports.list() if watch.port in (None, pt.alias)]

    def _at_start(self) -> dict[str, int]:
        """rx_dropped per port without the window's own losses. A window that opened at the
        call has a mark per port, which also follows the lines received before it."""
        start = self._watch.start
        marks = start.marks if start is not None else {}
        return {**self._before, **{alias: mark.dropped for alias, mark in marks.items()}}

    def lost(self) -> dict[str, int]:
        """Per now."""
        before = self._at_start()
        lost = {alias: n - before.get(alias, 0)
                for alias, n in self._ports.rx_dropped(self._watch.port).items()}
        for pt in self._watched:   # a line counted before the window, still arriving inside it
            if pt.discarded_at >= self._opened:
                lost[pt.alias] = max(lost.get(pt.alias, 0), 1)
        return lost

    def at_end(self, seen: dict[str, int] | None = None) -> dict[str, int]:
        """As the window ended (`seen`, by default what the watch noted then), and what was
        lost since of the lines it had."""
        end = self._watch.end
        if end is None:
            return self.lost()
        before, seen = self._at_start(), end.seen if seen is None else seen
        return {**seen, **{alias: max(seen.get(alias, 0), mark.dropped - before.get(alias, 0))
                           for alias, mark in end.marks.items()}}


async def _do_wait(request: Request, body: WaitBody, watch: CaptureWatch) -> Any:
    store = _store(request)
    ports = _ports(request)
    loop = asyncio.get_running_loop()
    from_board = _judges_board(body.chan)

    port_obj = None
    if body.port is not None or body.send is not None:
        try:
            port_obj = _resolve_port(ports, body.port)
            watch.port = port_obj.alias
        except PortError as exc:
            return _bad_request(str(exc))

    if body.since != "now":
        return _bad_request('only since="now" is supported; since_id names a line')
    if body.since_id is not None and "since" in body.model_fields_set:
        return _bad_request('since="now" and since_id contradict each other; give one')
    if refusal := (_send_only_fields(body) or _since_id_refusal(store, body)
                   or _fresh_refusal(body)):
        return _bad_request(refusal)
    if body.repeat_ms is not None:
        refusal = p.repeat_refusal(
            body.repeat_ms, body.timeout_ms,
            has_send=body.send is not None, raw=body.send_mode == "raw",
        )
        if refusal is not None:
            return _bad_request(refusal)
    pattern, bad = await _compile_match(body.match)
    if bad is not None:
        return bad

    started = loop.time()
    trimmed = False
    losses = _Losses(ports, watch)
    cuts_before = ports.cuts(watch.port, before=True)
    stored_lost = 0

    def counted() -> tuple[dict[str, int], dict[str, int]]:
        """Per now: the lines lost, and those of them that a disconnect cut off part way. A
        reset does that, and a line that never ended is no reason to doubt a timeout."""
        cuts = cuts_before if watch.start is None else watch.start.cuts
        return losses.lost(), {alias: n - cuts.get(alias, 0)
                               for alias, n in ports.cuts(watch.port).items()}

    try:
        if body.since_id is None:
            watch.open()
        elif (row := await _stored_match(store, watch, body)) is not None:
            return {
                "status": "match",
                "line": row,
                "waited_ms": (loop.time() - started) * 1000.0,
                "cmd_result": None,
                "dropped": 0,   # nothing the feed shed is older than this line
                "trimmed": store.trimmed_above(body.since_id),
                "before": None,
                "sends": 0,
                "send_failures": 0,
            }
        else:
            trimmed = store.trimmed_above(body.since_id)   # after the search, which it can cut
            if from_board:
                _, stored_lost = await _losses_in(store, ports, watch.port, {
                    "id_from": body.since_id, "id_to": watch.opened_at, "floor_ts": None,
                    "ceil_ts": None}, skip_cut=True)
    except MatchBudgetExceeded:   # a StoreError too, but the pattern's 400
        raise
    except StoreError as exc:
        return JSONResponse(status_code=503, content={"error": str(exc)})
    repeater: asyncio.Task | None = None
    tally = _SendTally()
    window = [started]   # when the window opens: `started`, or a queued command's turn
    try:
        cmd_result = None
        if body.send is not None and port_obj is not None:
            if body.repeat_ms is not None:
                # A body the wire encoder refuses (embedded newline, non-ASCII, too long)
                # is a 400 on the non-repeat path, and must not become a full-window
                # timeout with every tick counted as a failed write.
                try:
                    port_obj._encode_wire(body.send, body.eol or port_obj.eol)
                except PortError as exc:
                    return _bad_request(str(exc))
                # Off the handler: a write that blocks for the port's whole write timeout
                # must not delay the match this call exists to catch.
                repeater = asyncio.create_task(
                    _repeat_send(
                        ports, port_obj.alias, body.send, body.repeat_ms / 1000.0, tally,
                        body.eol, watch.quiet,
                    )
                )
            else:
                try:
                    if body.send_mode == "raw":
                        await watch.until_stopped(
                            _send_raw(store, port_obj, body.send, body.eol, watch.quiet))
                    else:
                        # The window counts from the command's turn, not from a wait
                        # behind another client's command.
                        cmd_result = await watch.until_stopped(_send_cmd(
                            store, port_obj, body.send, body.timeout_ms, body.eol, watch.quiet,
                            window, watch))
                except PortDropped:     # sent, and the link went before the answer
                    cmd_result = {"status": "disconnected"}
                except PortError as exc:
                    return _send_refused(exc)
                tally.sends = 1
                if cmd_result is not None and cmd_result["status"] != "ok":
                    # The stimulus was refused or unanswered: a match now would answer a
                    # question the caller never got to ask, and waiting on is pointless.
                    return {
                        "status": "send_failed",
                        "line": None,
                        "waited_ms": (loop.time() - started) * 1000.0,
                        "cmd_result": cmd_result,
                        "dropped": watch.dropped_total(),
                        "trimmed": trimmed,
                        "before": None,
                        "sends": tally.sends,
                        "send_failures": tally.failures,
                    }

        deadline = window[-1] + body.timeout_ms / 1000.0
        watch.on_end = counted
        watch.end_at(deadline)
        unjudged = 0
        while True:
            remaining = deadline - loop.time()
            if remaining > 0:
                candidates = await watch.next_batch(remaining)
            else:
                candidates = await watch.last_batch()
            if candidates:
                idx = await _live_scan(
                    _search_batch, pattern, [r["raw"] for r in candidates], deadline=deadline
                )
                if idx is _UNJUDGED:
                    unjudged = len(candidates)
                    break
                if idx is not None:
                    # Both before the look back: what is shed during it is no hole.
                    waited_ms = (loop.time() - started) * 1000.0
                    dropped = watch.dropped_total()
                    before = None if body.fresh_ms is None else await watch.already_there(
                        body.match, candidates[idx], body.fresh_ms)
                    return {
                        "status": "match" if before is None else "stale",
                        "line": candidates[idx],
                        "waited_ms": waited_ms,
                        "cmd_result": cmd_result,
                        "dropped": dropped,
                        "trimmed": trimmed,
                        "before": before,
                        "sends": tally.sends,
                        "send_failures": tally.failures,
                    }
            if remaining <= 0:
                break
        lost = stored_lost
        if from_board:
            seen, cut = watch.end.seen if watch.end is not None else counted()
            lost += sum(max(0, n - cut.get(alias, 0)) for alias, n in losses.at_end(seen).items())
        return {
            "status": "timeout",
            "line": None,
            "waited_ms": (loop.time() - started) * 1000.0,
            "cmd_result": cmd_result,
            "dropped": watch.dropped_total() + unjudged + sum(watch.unsettled.values()) + lost,
            "trimmed": trimmed,
            "before": None,
            "sends": tally.sends,
            "send_failures": tally.failures,
        }
    finally:
        # Consumed on every exit, the exceptional ones included (class 39): _while_client
        # cancels this handler when its client leaves, and a repeater left running would keep
        # writing to the port long after the response it belonged to.
        if repeater is not None:
            repeater.cancel()
            # A repeater that died of anything but cancellation must not re-raise over
            # the response this handler already built.
            with suppress(Exception, asyncio.CancelledError):
                await repeater


# Session export and bundle builds run on their own pool, never the default executor: a few
# concurrent multi-second copies there queued every device write behind them (class 1).
EXPORT_WORKERS = 2
# Builds admitted to wait for a worker; one more is refused 503 rather than queued.
EXPORT_QUEUE_MAX = 2
_EXPORT_BUSY_MSG = "too many session exports in progress; try again shortly"
# `wait=1` requests parked on a full pool; one more is refused 503 despite its wait.
EXPORT_WAITERS_MAX = EXPORT_WORKERS * 4
_EXPORT_WAITERS_MSG = "too many session exports waiting for a slot; try again shortly"

_pools: dict[str, ThreadPoolExecutor] = {}
_pools_lock = threading.Lock()


def _pool(name: str, workers: int) -> ThreadPoolExecutor:
    """A process-wide pool, created on first use and kept, like store.match_executor."""
    with _pools_lock:
        pool = _pools.get(name)
        if pool is None:
            pool = _pools[name] = ThreadPoolExecutor(workers, thread_name_prefix=f"mcu-{name}")
        return pool


def _export_dir(db_path: str) -> str | None:
    """Directory for an export's temp copy: the one holding the capture database.

    None (the system temp dir) only when that directory does not exist, which in practice
    means an in-memory capture. Blocking (a stat): call from a worker thread.
    """
    if db_path in (":memory:", ""):
        return None
    parent = Path(db_path).parent
    return str(parent) if parent.is_dir() else None


def _export_key(db_path: str) -> str:
    """The part of a temp copy's name that says which capture it belongs to, so the startup
    sweep of a shared directory removes only this capture's leftovers."""
    return hashlib.sha256(os.path.normcase(os.path.abspath(db_path)).encode()).hexdigest()[:8]


def _remove_export_file(path: str, live: set[str]) -> None:
    for name in (path, path + "-journal"):
        with suppress(OSError):
            os.unlink(name)
    live.discard(path)


def _sweep_export_orphans(db_path: str, key: str) -> None:
    """Remove the temp copies an earlier run of this capture left (killed mid-build)."""
    directory = _export_dir(db_path)
    if directory is None:
        return
    own = re.compile(rf"mcuscope-(session|bundle)-{key}-[a-z0-9_]+\.(db|zip)(-journal)?")
    with suppress(OSError):
        for name in os.listdir(directory):
            if own.fullmatch(name):
                with suppress(OSError):
                    os.unlink(os.path.join(directory, name))


class _ExportJob:
    """The temp files of one session export or bundle build, until a response owns them.

    A build stops soon after an abandon, not at once, so a handler cancelled under it
    (client gone, the graceful-shutdown cap) abandons the job and whichever of the two
    finishes second removes the files. Every file is listed in `live`
    (app.state.export_files) until removed, which is what the lifespan's finaliser clears on
    a stop.
    """

    def __init__(self, live: set[str], db_path: str, key: str) -> None:
        self._live = live
        self._db_path = db_path
        self._key = key
        self._lock = threading.Lock()
        self._abandoned = False
        self._finished = False
        self._paths: list[str] = []

    def on_open(self, conn: sqlite3.Connection) -> None:
        """Store.export_session_db's hook: the copy's statements stop (OperationalError
        "interrupted") within 1000 VM steps of an abandon; an export opened after the
        abandon does not start at all. A progress handler, not `interrupt()`, which is
        lost when it lands between two statements."""
        with self._lock:
            if self._abandoned:
                raise _ExportAbandoned
        conn.set_progress_handler(lambda: self._abandoned, 1000)

    def checkpoint(self) -> None:
        """Stop a build between steps once its request is gone."""
        if self._abandoned:
            raise _ExportAbandoned

    def mkstemp(self, kind: str, suffix: str) -> str:
        """A new temp file beside the capture (worker thread: it touches the filesystem)."""
        fd, path = tempfile.mkstemp(
            prefix=f"mcuscope-{kind}-{self._key}-", suffix=suffix,
            dir=_export_dir(self._db_path),
        )
        # Closed but kept: sqlite3.connect opens a zero-length file as an empty database,
        # and unlinking it first left a known unclaimed path for anything watching the dir.
        os.close(fd)
        self._live.add(path)
        self._paths.append(path)
        return path

    def remove(self, path: str) -> None:
        _remove_export_file(path, self._live)

    def _remove_all(self) -> None:
        for path in self._paths:
            self.remove(path)

    def run(self, build: Callable[[_ExportJob], str]) -> str:
        try:
            result = build(self)
        except BaseException as exc:
            self._remove_all()
            if self._abandoned and isinstance(exc, sqlite3.OperationalError):
                # A stop landing while ATTACH opens the capture reads "unable to open
                # database: <path>"; every cut-off reports the same "interrupted".
                raise sqlite3.OperationalError("interrupted") from exc
            raise
        with self._lock:
            self._finished = True
            if self._abandoned:
                self._remove_all()
        return result

    def abandon(self) -> None:
        """Called on the loop. A build still running is stopped by the copy's progress
        handler or checkpoint(), and its own failure path removes the files; a finished
        one's files are removed here, on a worker, since unlinking is filesystem work."""
        with self._lock:
            self._abandoned = True
            finished = self._finished
        if finished:
            _pool("export-cleanup", 1).submit(self._remove_all)


class _ExportAbandoned(Exception):
    """A build stopped because its request was cancelled or the daemon is stopping."""


async def _run_export(
    request: Request,
    build: Callable[[_ExportJob], str] | None = None,
    wait: bool = False,
    *,
    lock: asyncio.Lock | None = None,
    prepare: Callable[[], Awaitable[Callable[[_ExportJob], str] | JSONResponse]] | None = None,
) -> str | JSONResponse:
    """Run `build` on the export pool; its temp file's path, or a 503 when the pool is full.

    With `wait`, a full pool is waited out instead (at most EXPORT_WAITERS_MAX waiters): a
    browser `<a download>` cannot show a refusal.
    uvicorn does not cancel a handler whose client left, so the wait and the build both
    race a watcher for `http.disconnect`: a waiter that loses its client starts no build,
    and a build that loses it is abandoned. The daemon stopping ends both the same way.
    Admission is counted until the build itself returns, not the handler: a cancelled
    handler leaves its build running, and freeing its slot early would let builds pile up.
    `prepare` (instead of `build`) makes the builder once the slot is held, under `lock` if
    given: a bundle takes store._sweep_lock only then, so retention never waits on a bundle
    that is itself waiting for a slot.
    """
    over = asyncio.ensure_future(_export_over(request))
    try:
        if (refused := await _admit(request, wait, over)) is not None:
            return refused
        state, held = request.app.state, True
        try:
            async with lock or nullcontext():
                if prepare is not None:
                    made = await prepare()
                    if isinstance(made, JSONResponse):
                        return made
                    build = made
                assert build is not None
                held = False   # _build_admitted owns the slot from its first statement
                return await _build_admitted(request, build, over)
        finally:
            if held:
                state.export_builds -= 1
                state.export_freed.set()
    finally:
        over.cancel()


def _admission_refusal(state: Any, wait: bool) -> JSONResponse | None:
    """What an export asking now would be told, or None when it would build or queue: the
    refusal `_admit` answers, and what `?check=1` reports without taking a slot."""
    if state.export_builds < EXPORT_WORKERS + EXPORT_QUEUE_MAX:
        return None
    if not wait:
        return JSONResponse(status_code=503, content={"error": _EXPORT_BUSY_MSG})
    if state.export_waiters >= EXPORT_WAITERS_MAX:
        return JSONResponse(status_code=503, content={"error": _EXPORT_WAITERS_MSG})
    return None


async def _admit(request: Request, wait: bool, over: asyncio.Future) -> JSONResponse | None:
    """Claim an export slot (waiting for one with `wait`), or return the refusal."""
    state = request.app.state
    while state.export_builds >= EXPORT_WORKERS + EXPORT_QUEUE_MAX:
        if (refused := _admission_refusal(state, wait)) is not None:
            return refused
        # No await between this check and the claim below, so a woken waiter re-checks.
        state.export_freed.clear()
        state.export_waiters += 1
        freed = asyncio.ensure_future(state.export_freed.wait())
        try:
            await asyncio.wait((freed, over), return_when=asyncio.FIRST_COMPLETED)
        finally:
            state.export_waiters -= 1
            freed.cancel()
        if over.done():
            return over.result()
    state.export_builds += 1
    return None


async def _client_left(request: Request) -> None:
    """Return once the client has disconnected (a GET has no body to lose)."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _export_over(request: Request) -> JSONResponse:
    """What an export still waiting or building answers, once its client has left or the
    daemon is stopping."""
    try:
        await _until_stopped(_store(request), _client_left(request), READ_STOPPED_MSG)
    except CaptureStopped as exc:
        return JSONResponse(status_code=503, content={"error": str(exc)})
    return _client_gone()


class ClientLeft(Exception):
    """The client disconnected before its answer; nobody reads the 499 this becomes."""


async def _for_client(request: Request, read: Awaitable[Any]) -> Any:
    """Await a stored read, stopping it (the store does, on a cancel) if the client leaves
    first: uvicorn does not cancel the handler, and each scan holds one of a few workers.

    For a read made for this request alone. /plot/channels is not one: its rebuild is shared,
    and one cut by every impatient client would never finish.
    """
    work = asyncio.ensure_future(read)
    gone = asyncio.ensure_future(_client_left(request))
    try:
        await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            raise ClientLeft
        return work.result()
    finally:
        gone.cancel()
        if not work.done():
            work.cancel()
        elif not work.cancelled():
            work.exception()   # retrieved, also when this was cancelled as `work` failed


def _client_gone() -> JSONResponse:
    return JSONResponse(status_code=499, content={"error": "client disconnected"})


async def _build_admitted(
    request: Request, build: Callable[[_ExportJob], str], over: asyncio.Future
) -> str | JSONResponse:
    """Run `build` on the slot `_admit` claimed, which the build's end releases."""
    state = request.app.state
    loop = asyncio.get_running_loop()
    job = _ExportJob(state.export_files, state.db_realpath, state.export_key)

    def release(_f: Any) -> None:
        def dec() -> None:
            state.export_builds -= 1
            state.export_freed.set()
        with suppress(RuntimeError):   # the loop already closed (daemon stopped)
            loop.call_soon_threadsafe(dec)

    cf = _pool("export", EXPORT_WORKERS).submit(job.run, build)
    cf.add_done_callback(release)
    built = asyncio.wrap_future(cf)
    try:
        await asyncio.wait((built, over), return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        # A build still queued in the pool never starts. On a build that already failed,
        # cancel() is a no-op that also marks its exception retrieved, so nothing is logged.
        built.cancel()
        job.abandon()
        raise
    if not built.done():
        built.cancel()
        job.abandon()
        return over.result()
    return built.result()


class _TempFileResponse(FileResponse):
    """FileResponse that removes its file when the response ends, sent or not.

    A `BackgroundTask` runs only after the body has been sent, so a client disconnecting
    mid-download (an ordinary cancelled browser download) left the copy on disk forever.

    Load-bearing assumption (class 24): the ASGI server must not implement the
    `http.response.pathsend` extension, or starlette hands it the path and returns
    before the file is sent, and the finally would delete it first. uvicorn does not
    implement pathsend; re-check on any server swap.
    On Windows an unlink can lose to a still-open handle (suppressed OSError); the copy is
    then removed by the next start's sweep of this capture's export prefixes.
    """

    def __init__(self, path: str, *, live: set[str], **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._live = live

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(_remove_export_file, str(self.path), self._live)


def _scan_batch(patterns: list[Any], texts: list[str]) -> list[tuple[int, int]]:
    """Every (pattern index, text index) first hit in this batch, evaluated off the loop.

    One executor hop per burst per direction, like `_search_batch`: an assertion carries
    several patterns, and a hop per pattern per line would fall behind a fast capture and
    lose rows to the subscriber queue's drop-oldest.
    """
    hits: list[tuple[int, int]] = []
    deadline = time.monotonic() + MATCH_BUDGET_S   # one budget across all patterns x texts
    for pi, pattern in enumerate(patterns):
        for ti, text in enumerate(texts):
            if _line_matches(pattern, text, deadline):
                hits.append((pi, ti))
                break
    return hits


async def _compile_patterns(patterns: list[str]) -> tuple[list[Any] | None, str]:
    out = []
    for pat in patterns:
        if len(pat) > MAX_MATCH_LEN:
            return None, f"regex too long (max {MAX_MATCH_LEN} chars): {pat[:40]}..."
        try:
            out.append(await asyncio.to_thread(compile_user_regex, pat))
        except PatternTooLarge as exc:
            return None, f"regex too large {pat!r}: {exc}"
        except regex.error as exc:
            return None, f"bad regex {pat!r}: {exc}"
    return out, ""


async def _do_assert(request: Request, body: AssertBody, watch: CaptureWatch) -> Any:
    """Judge a capture window against expected and forbidden patterns (SPEC 3.4).

    Two modes, one verdict shape. With `timeout_ms = 0` the assertion is retrospective:
    already-stored lines are judged, so a run that has finished (or a named session from
    last week) can be checked without having watched it happen. With `timeout_ms > 0` it
    is live: the window opens now, optionally sends something first, and closes as soon as
    every expectation is met - or when the timeout expires.

    Forbidden patterns are judged over whatever window actually elapsed. Absence cannot be
    proven early, so an assertion with no expectations always runs its window to the end;
    one with expectations ends when they are met, and the forbid verdict then covers
    exactly the span the expectations needed. `min_window_ms` decouples the two: it holds
    the window open for a stated span even after every expectation is met, which is what
    "boot, then watch for errors for ten more seconds" needs - without it the forbid
    verdict silently covers only the two seconds the boot happened to take. Any forbidden
    match still fails immediately: there is no reason to keep waiting once the verdict is
    decided.
    """
    store = _store(request)
    if not body.expect and not body.forbid:
        return _bad_request("at least one expect or forbid pattern is required")
    # SPEC 3.4 bounds the total per call, not each list: `max_length` on the two fields
    # separately let 16 + 16 through, and each pattern costs a query or a scan.
    if len(body.expect) + len(body.forbid) > MAX_ASSERT_PATTERNS:
        return _bad_request(
            f"at most {MAX_ASSERT_PATTERNS} expect and forbid patterns in total"
        )
    if body.min_window_ms:
        if body.timeout_ms == 0:
            return _bad_request(
                "min_window_ms needs a live window (set timeout_ms too; --timeout on the CLI)"
            )
        if body.min_window_ms > body.timeout_ms:
            return _bad_request("min_window_ms cannot exceed timeout_ms (--timeout on the CLI)")
    # The mirror of the guard above, in both directions: a field that only one of the two
    # modes reads is refused by the other, or the scope judged is not the scope asked for and
    # the verdict still reads authoritative.
    if body.timeout_ms > 0:
        if body.session is not None:
            return _bad_request(
                "session needs a retrospective window "
                "(leave timeout_ms at 0; drop --timeout on the CLI)"
            )
        if body.last_ms is not None:
            return _bad_request(
                "last_ms needs a retrospective window "
                "(leave timeout_ms at 0; drop --timeout on the CLI)"
            )
    elif body.send is not None:
        # Only the live branch sends, so a retrospective assert was quietly judging a board
        # that had never been given the command it was being judged on.
        return _bad_request("send needs a live window (set timeout_ms too; --timeout on the CLI)")
    if refusal := (_send_only_fields(body) or _since_id_refusal(store, body)
                   or _fresh_refusal(body)):
        return _bad_request(refusal)
    expect_pats, err_msg = await _compile_patterns(body.expect)
    if expect_pats is None:
        return _bad_request(err_msg)
    forbid_pats, err_msg = await _compile_patterns(body.forbid)
    if forbid_pats is None:
        return _bad_request(err_msg)

    expect_hits: list[dict[str, Any] | None] = [None] * len(body.expect)
    forbid_hits: list[dict[str, Any] | None] = [None] * len(body.forbid)
    before: list[dict[str, Any] | None] = [None] * len(body.expect)   # fresh_ms's look back

    def accepts(down: list[Disconnect]) -> bool:
        return body.expect_reset and disconnects.planned_reset(down)

    def verdict(
        checked: int, elapsed_ms: float, dropped: int = 0,
        cmd_result: dict[str, Any] | None = None, gaps: list[str] | None = None,
        resets: int = 0, down: list[Disconnect] | None = None,
    ) -> dict[str, Any]:
        down = down or []
        accepted = accepts(down)
        gaps = [*([] if accepted else disconnects.gap_texts(down, body.expect_reset)),
                *(gaps or [])]
        ok = all(h is not None for h in expect_hits) and all(h is None for h in forbid_hits)
        status, reason = ("pass" if ok else "fail"), None
        if cmd_result is not None and cmd_result["status"] not in ("ok", "disconnected"):
            # The stimulus never happened, so a forbid-only window would pass for nothing.
            status, reason = "fail", _send_failure(cmd_result, body.timeout_ms)
        elif checked == 0 and dropped:
            # Lines came and none was judged (shed, or a scan cut at the deadline): that is
            # not the quiet window allow_empty accepts.
            status, reason = "empty", f"no lines were judged: {dropped} dropped unjudged"
        elif checked == 0 and gaps and not body.allow_dropped:
            # Lines came and the capture lost them all: not a quiet window either.
            status, reason = "incomplete", "; ".join(gaps)
        elif checked == 0 and not body.allow_empty:
            # Every forbid holds vacuously over no lines: a silent board and a mistyped
            # scope would both read as a pass.
            status, reason = "empty", "no lines were checked in the window"
        elif ((dropped or gaps) and not body.allow_dropped and all(h is None for h in forbid_hits)
              and not (ok and not body.forbid)):
            # The lost rows may have held a forbidden line or the expected one. Decided over
            # a window with holes: a forbid that matched, or no forbids and every expect met.
            status = "incomplete"
            shed = [f"{dropped} lines were dropped unjudged; retry, or set allow_dropped"]
            reason = "; ".join([*gaps, *(shed if dropped else [])])
        elif ok and (old := [pat for pat, row in zip(body.expect, before, strict=True) if row]):
            # The expected line says nothing about what the window did.
            status = "stale"
            reason = (f"already there in the {body.fresh_ms} ms before the window: "
                      + ", ".join(old))
        return {
            "status": status,
            "reason": reason,
            "expect": [
                {"pattern": pat, "matched": hit is not None, "line": hit, "before": row}
                for pat, hit, row in zip(body.expect, expect_hits, before, strict=True)
            ],
            "forbid": [
                {"pattern": pat, "matched": hit is not None, "line": hit}
                for pat, hit in zip(body.forbid, forbid_hits, strict=True)
            ],
            "checked_lines": checked,
            "elapsed_ms": elapsed_ms,
            # Rows the feed shed while a scan ran: a forbid that "did not match" over a
            # window with holes in it has not been judged over that window (class 12).
            "dropped": dropped,
            # Holes in the capture itself, which no retry of a stored window fills.
            "gaps": gaps,
            # When the port was not open; `expected` is what expect_reset accepted.
            "disconnects": disconnects.as_json(down, accepted),
            # Reported and not judged: a reset can be what the window is about.
            "resets": resets,
            "cmd_result": cmd_result,
        }

    async def judge_stored(scope: dict[str, Any]) -> int:
        """Judge the stored rows of `scope` against the patterns still open, and count them.

        One bounded query per pattern rather than pulling the window into memory and
        scanning it here. Each is `raw REGEXP ?` over an id range, offloaded by
        query_lines_safe, and stops at the first hit.
        """
        for patterns, hits in ((body.expect, expect_hits), (body.forbid, forbid_hits)):
            for i, pat in enumerate(patterns):
                if hits[i] is not None:
                    continue
                rows, _ = await store.query_lines_safe(match=pat, limit=1, order="asc", **scope)
                hits[i] = rows[0] if rows else None
        # Off the loop like the match queries above: this is the default invocation of
        # `mcu assert`, and counting how many lines were looked at must not undo the
        # containment that looking at them was given.
        return await store.count_lines_safe(**scope)

    from_board = _judges_board(body.chan)
    if body.timeout_ms == 0:
        if bad := _unknown_port(request, body.port):
            return bad
        # Retrospective. One window for every pattern and the count, up to the newest line
        # now: each is a query of its own, and lines go on being stored between them.
        win = await _resolve_window(
            store, body.session, None, None, None, body.last_ms, freeze=True)
        # In the same step as the window's end: a line is either stored below it or held.
        held = {} if _ended_session(store, body, win) else _held_back(
            store, _ports(request), body.port, body.chan, win.scope["floor_ts"])
        id_from, id_to, floor_ts, ceil_ts = (
            win.scope[k] for k in ("id_from", "id_to", "floor_ts", "ceil_ts")
        )
        if body.since_id is not None:
            id_from = max(id_from or MIN_LINE_ID, body.since_id + 1)
        scope = {
            "port": body.port,
            **_verdict_rows(body.chan),
            "id_from": id_from,
            "id_to": id_to,
            "floor_ts": floor_ts,
            "ceil_ts": ceil_ts,
        }
        started = time.monotonic()
        # As the window's end is fixed: one whose row commits during the search is past it.
        downs = _ports(request).downs(body.port)
        checked = await judge_stored(scope)
        down = await _stored_disconnects(store, body, win, downs) if from_board else []
        # A line the accepted reset cut off is part of it.
        gaps = await _stored_gaps(request, body, win, from_board, skip_cut=accepts(down))
        gaps += _late_texts(store, held)
        resets = await store.tick_resets_safe(
            port=body.port, id_from=id_from, id_to=id_to, floor_ts=floor_ts, ceil_ts=ceil_ts)
        return verdict(checked, (time.monotonic() - started) * 1000.0, gaps=gaps, resets=resets,
                       down=down)

    # Live: same watermark-before-subscribe ordering as /wait (see CaptureWatch.open), so a line
    # committed between the two calls is judged rather than missed.
    ports = _ports(request)
    loop = asyncio.get_running_loop()
    port_obj = None
    port_filter = None
    if body.port is not None or body.send is not None:
        try:
            port_obj = _resolve_port(ports, body.port)
            port_filter = watch.port = port_obj.alias
        except PortError as exc:
            return _bad_request(str(exc))
    # Before the stored search: a loss while it runs is past what it reads, and has no row yet.
    losses = _Losses(ports, watch)
    cuts_before = ports.cuts(port_filter, before=True)
    resets_before = ports.resets_before(port_filter)
    stored_resets = 0
    opened_pc = time.perf_counter()
    watched = [pt for pt in ports.list() if port_filter in (None, pt.alias)]
    started = loop.time()
    checked = 0
    stored_gaps: list[str] = []
    stored_uncut: list[str] = []      # the same without what an accepted reset cut off
    stored_down: list[Disconnect] = []

    since_line = 0

    def down_now() -> list[Disconnect]:
        """The window's disconnects so far."""
        if not from_board:
            return []
        attached = {pt.alias for pt in watched}
        found = disconnects.in_live_window(
            ports.downs(port_filter), opened_pc, attached,
            None if body.since_id is None else (since_line, stored_down))
        away = {d.port for d in found if d.whole_window}
        return disconnects.of_window(found, port_filter, bool(attached - away))

    def reset_count() -> int:
        return stored_resets + ports.resets(port_filter) - resets_before

    try:
        if body.since_id is None:
            watch.open()
        else:
            since_line = _window_start(store, body.since_id)
            # To the newest line now, and not after the search: the counters have the rest.
            stored_resets = await store.tick_resets_safe(
                port=port_filter, id_from=body.since_id + 1, id_to=store.max_id())

            async def search(scope: dict[str, Any]) -> bool:
                nonlocal checked
                checked += await judge_stored(scope)
                return any(h is not None for h in forbid_hits)

            top = await watch.open_after(body.since_id, search)
            # After the search, which a trim can cut.
            win = _Window({"id_from": None, "id_to": top, "floor_ts": None, "ceil_ts": None},
                          None, None, None)
            stored_gaps = await _stored_gaps(request, body, win, from_board)
            if from_board:
                stored_down, _ = await store.disconnects_safe(
                    port=port_filter, id_from=body.since_id, id_to=top, floor_ts=None,
                    ceil_ts=None)
            stored_uncut = stored_gaps if not body.expect_reset else await _stored_gaps(
                request, body, win, from_board, skip_cut=True)
            if any(h is not None for h in forbid_hits):
                return verdict(checked, (loop.time() - started) * 1000.0, gaps=stored_gaps,
                               resets=reset_count(), down=down_now())
    except MatchBudgetExceeded:   # a StoreError too, but the pattern's 400
        raise
    except StoreError as exc:
        return JSONResponse(status_code=503, content={"error": str(exc)})

    def counted() -> tuple[list[Disconnect], dict[str, int], dict[str, int]]:
        """Per now: the window's disconnects, and the lines lost and cut off per port."""
        cuts = cuts_before if watch.start is None else watch.start.cuts
        return down_now(), losses.lost(), {alias: n - cuts.get(alias, 0)
                                  for alias, n in ports.cuts(port_filter).items()}

    def live_gaps(seen: tuple[list[Disconnect], dict[str, int], dict[str, int]]) -> list[str]:
        """The stored part's, then from the counters, not the sys rows: an episode writes no
        row per lost line."""
        down, lost, cut = seen
        gaps = stored_uncut if accepts(down) else stored_gaps
        if from_board:
            lost = {alias: n - (cut.get(alias, 0) if accepts(down) else 0)
                    for alias, n in lost.items()}
            gaps = [*gaps, *(
                f"port {alias} lost {n} received line{'s' if n != 1 else ''} in the window "
                "(mcu lines --chan sys says why)" for alias, n in lost.items() if n > 0)]
        return [*gaps, *_late_texts(store, watch.unsettled)]

    unjudged = 0
    cmd_result = None
    window = [started]   # when the window opens: `started`, or a queued command's turn
    # Stored lines can have met every expectation: what queued behind them is still judged.
    undrained = body.since_id is not None
    try:
        if body.send is not None and port_obj is not None:
            try:
                if body.send_mode == "raw":
                    await watch.until_stopped(
                        _send_raw(store, port_obj, body.send, body.eol, watch.quiet))
                else:
                    # The window counts from the command's turn, not from a wait behind
                    # another client's command.
                    cmd_result = await watch.until_stopped(_send_cmd(
                        store, port_obj, body.send, body.timeout_ms, body.eol, watch.quiet,
                        window, watch))
            except PortDropped as exc:
                if not from_board:    # rows of the host's own say nothing of what came of it
                    return _bad_request(str(exc))
                # Sent, and the link went before the answer, as at a reset: the window says
                # what came of it, and the disconnect is in it.
                cmd_result = {"status": "disconnected"}
            except PortError as exc:
                return _send_refused(exc)
            if cmd_result is not None and cmd_result["status"] not in ("ok", "disconnected"):
                seen = counted()
                return verdict(
                    0, (loop.time() - started) * 1000.0, watch.dropped_total(), cmd_result,
                    live_gaps(seen), reset_count(), seen[0],
                )

        deadline = window[-1] + body.timeout_ms / 1000.0
        min_deadline = window[-1] + body.min_window_ms / 1000.0
        watch.on_end = counted
        held_open = False       # past its last expectation, so its end is the clock's
        while True:
            now = loop.time()
            # Every expectation met: the window has served its purpose, unless a minimum
            # was asked for and has not elapsed - then keep watching, which is the whole
            # point of min_window_ms (the forbids are still being judged).
            expects_met = bool(body.expect) and all(h is not None for h in expect_hits)
            # A planned reset still under way: whether the board comes back decides it.
            away = [d for d in (down_now() if expects_met and body.expect_reset else [])
                    if d.end_ts is None]
            until = min_deadline
            if away and disconnects.planned_reset(away, or_lasting=True):
                until = max(until, min(deadline, now + max(
                    0.0, (away[0].start_ts or 0) + disconnects.RESET_LIMIT_S - time.time())))
            if expects_met and now >= until and not undrained and not held_open:
                break
            # Wake at the minimum's end rather than the timeout's, so a quiet window that
            # has already satisfied its expectations returns then instead of hanging on
            # for the full timeout waiting for a row that may never come.
            end = min(deadline, until) if expects_met else deadline
            remaining = end - now
            # Judge the batch even once the window is spent: `send` gets the same timeout
            # as the whole window, so a command that consumes it leaves a match already
            # queued. One watch for both loops, because only /wait had this.
            if remaining > 0:
                watch.end_at(end)
                candidates = await watch.next_batch(remaining)
            elif expects_met and not held_open:
                candidates = await watch.next_batch(0)
            else:
                candidates = await watch.last_batch()
            held_open, undrained = expects_met, False
            if candidates:
                texts = [r["raw"] for r in candidates]
                if forbid_pats:
                    forbid_scan = await _live_scan(
                        _scan_batch, forbid_pats, texts, deadline=deadline
                    )
                    if forbid_scan is _UNJUDGED:
                        unjudged = len(candidates)
                        break
                    for pi, ti in forbid_scan:
                        if forbid_hits[pi] is None:
                            forbid_hits[pi] = candidates[ti]
                    if any(h is not None for h in forbid_hits):
                        # Decided, before the expect scan: a cut there must not lose it.
                        checked += len(candidates)
                        break
                pending = [i for i, h in enumerate(expect_hits) if h is None]
                if pending:
                    expect_scan = await _live_scan(
                        _scan_batch, [expect_pats[i] for i in pending], texts,
                        deadline=deadline,
                    )
                    if expect_scan is _UNJUDGED:
                        unjudged = len(candidates)
                        break
                    for pi, ti in expect_scan:
                        expect_hits[pending[pi]] = candidates[ti]
                checked += len(candidates)
            # One post-deadline drain has now happened, so stop. Inside the window a None
            # batch is the minimum elapsing rather than the end, so re-evaluate instead.
            if remaining <= 0:
                break
        if watch.end is None:
            seen = counted()
        else:       # as the window ended, and what was lost since of the lines it had
            seen = watch.end.seen
            seen[1].update(losses.at_end(seen[1]))
        elapsed_ms, dropped = (loop.time() - started) * 1000.0, watch.dropped_total() + unjudged
        resets = reset_count()
        # Only for what would be a pass: nothing it finds, or runs into, changes a fail.
        if (body.fresh_ms is not None and all(h is not None for h in expect_hits)
                and all(h is None for h in forbid_hits)):
            for i, hit in enumerate(expect_hits):
                if hit is not None:
                    before[i] = await watch.already_there(body.expect[i], hit, body.fresh_ms)
        return verdict(
            checked, elapsed_ms, dropped,
            cmd_result, live_gaps(seen), resets, seen[0],
        )
    finally:
        watch.close()


def _ended_session(store: Store, body: AssertBody, win: _Window) -> bool:
    """Whether the window ends with a closed session, and not at the newest line."""
    session = store.resolve_session(body.session) if body.session is not None else None
    return session is not None and session["end_id"] is not None \
        and session["end_id"] == win.scope["id_to"]


def _window_start(store: Store, since_id: int) -> int:
    """The line a window after `since_id` begins at. For the whole capture that is its oldest
    line: a purge took what was before it."""
    if since_id > 0:
        return since_id
    oldest = store.min_id()
    return store.max_id() if oldest is None else max(oldest - 1, 0)


async def _stored_disconnects(
    store: Store, body: AssertBody, win: _Window, downs: dict[str, list[LinkDown]]
) -> list[Disconnect]:
    """When a port was not open inside an /assert's stored window."""
    id_from = max(win.scope["id_from"] or 0, body.since_id or 0)
    found, any_up = await store.disconnects_safe(
        port=body.port, id_from=id_from,
        **{k: win.scope[k] for k in ("id_to", "floor_ts", "ceil_ts")})
    lo = id_from if win.scope["floor_ts"] is not None else _window_start(store, id_from)
    found = disconnects.joined(
        found, downs, id_from=lo, floor_ts=win.scope["floor_ts"],
        id_to=win.scope["id_to"] if _ended_session(store, body, win) else None)
    return disconnects.of_window(found, body.port, any_up)


async def _stored_gaps(
    request: Request, body: AssertBody, win: _Window, from_board: bool, skip_cut: bool = False,
) -> list[str]:
    """What the capture lost inside an /assert's stored window, one text per cause.

    `skip_cut`: without the partial lines cut off by a disconnect.
    Without `from_board` (a channel only the host writes) no received line is missing from
    it, though a trim still takes its rows.
    """
    store, ports = _store(request), _ports(request)
    gaps: list[str] = []
    ended = _ended_session(store, body, win)
    if body.session is not None:
        session = store.resolve_session(body.session)
        start = session["start_id"] if session is not None else 0
        if session is not None and (body.since_id is None or body.since_id < start) \
                and store.session_trimmed(session):
            gaps.append(f"session {session['name']} lost its oldest lines to retention or a purge")
    window = {k: win.scope[k] for k in ("id_from", "id_to", "floor_ts", "ceil_ts")}
    if body.since_id is not None and body.since_id >= (window["id_from"] or 0):
        # The cursor itself, not the line after it: a loss straight after line N is placed at N.
        window["id_from"] = body.since_id
        # Only where the line after it is inside the window's other bounds.
        first = body.since_id + 1
        inside = (window["id_to"] is None or first <= window["id_to"]) and (
            window["floor_ts"] is None or first >= store._window_id_floor(window["floor_ts"]))
        if inside and store.trimmed_above(body.since_id):
            gaps.append(f"the lines after line {body.since_id} were lost to retention or a purge")
    if not from_board:
        return gaps
    return gaps + (await _losses_in(store, ports, body.port, window, ended, skip_cut))[0]


async def _losses_in(
    store: Store, ports: PortManager, port: str | None, window: dict[str, Any],
    ended: bool = False, skip_cut: bool = False,
) -> tuple[list[str], int]:
    """The received lines lost inside a stored window (`id_from`, `id_to`, `floor_ts`,
    `ceil_ts`), one text per port and cause, and how many notices that is."""
    # After the window is frozen and before the query: a row committing in between is then
    # seen by at least one of them.
    pending = ports.unrecorded_loss(port)
    floor_ts = window["floor_ts"]
    found, lo, hi = await store.rx_loss_safe(
        port=port, ended=ended, skip_cut=skip_cut, **window)
    texts = [raw + (f" (the first of {n} such notices)" if n > 1 else "")
             for raw, n in found.values()]
    late = list(_loss_without_row(
        {alias: [x for x in losses if not (skip_cut and x.n == x.cut)
                 and (floor_ts is None or x.last_ts >= floor_ts)]
         for alias, losses in pending.items()}, found, lo, hi).values())
    return texts + late, sum(n for _, n in found.values()) + len(late)


def _held_back(
    store: Store, ports: PortManager, port: str | None, chan: str | None,
    floor_ts: float | None,
) -> dict[str, int]:
    """What a stored window up to the newest line lacks because it is not stored yet, as
    CaptureWatch.unsettled. Only what a write lock holds up, or anything else for longer than
    a live window would wait: every busy port holds a line for a commit's length."""
    locked = store.db_locked_since is not None
    out = {}
    if _judges_board(chan):
        old = time.time() - WINDOW_SETTLE_S
        out = {alias: n for alias, (n, first, last) in ports.held_rx(port).items()
               if (locked or first < old) and (floor_ts is None or last >= floor_ts)}
    if locked and chan in _HOST_CHANS and store.max_queued_id() > store.max_id():
        out[""] = 1
    return out


def _late_texts(store: Store, late: dict[str, int]) -> list[str]:
    """The gaps for `late`, as CaptureWatch.unsettled."""
    why = ("another process holds the capture's write lock"
           if store.db_locked_since is not None
           else f"waited {WINDOW_SETTLE_S * 1000:g} ms for them")
    return [(f"port {alias}: {n} line{'s' if n != 1 else ''} received" if alias
             else "rows the host wrote")
            + f" in the window not stored in time to be judged ({why})"
            for alias, n in late.items()]


def _loss_without_row(
    pending: dict[str, list[Any]], found: Container[str], lo: int, hi: float,
) -> dict[str, str]:
    """The ports whose only record of a loss inside `lo`..`hi` (Store.rx_loss's window) is
    not a stored row yet, and the text for each. `found`: the ports with a row."""
    return {alias: f"port {alias} lost received lines not yet in a sys row"
            for alias, losses in pending.items()
            if alias not in found and any(x.first_id <= hi and x.last_id >= lo for x in losses)}


def _send_failure(cmd_result: dict[str, Any], timeout_ms: int) -> str:
    """Why an assert's send did not happen, from its /cmd-shaped result."""
    if cmd_result["status"] == "timeout":
        return f"send got no response in {timeout_ms} ms"
    detail = f" {cmd_result['err_detail']}" if cmd_result.get("err_detail") else ""
    return f"send answered ERR {cmd_result['err_code']} {cmd_result['err_name']}{detail}"


class SessionRange(NamedTuple):
    """Inclusive id bounds for a `session=` reference; (None, None) when none was given."""

    id_from: int | None
    id_to: int | None


_NO_SESSION = SessionRange(None, None)


def _upper_bound(session_end: int | None, id_to: int | None) -> int | None:
    """The effective inclusive upper line id: the tighter of a session's end and id_to.

    `id_to` is what a paused surface sends to fetch or export exactly what it shows.
    It is inclusive, where `since_id` is an exclusive cursor - a freeze is "up to and
    including what I show", a cursor is "after what I have" - and the asymmetry is
    documented in SPEC rather than smoothed away.
    """
    bounds = [b for b in (session_end, id_to) if b is not None]
    return min(bounds) if bounds else None


class _Window(NamedTuple):
    """One request's window: the store scope, and the session name and bounds it names."""

    scope: dict[str, Any]   # id_from, id_to, since_ts, until_ts, floor_ts, ceil_ts
    name: str | None
    lo: float | None
    hi: float | None


async def _resolve_window(
    store: Store, session: str | None, id_to: int | None, since_ts: float | None,
    until_ts: float | None, last_ms: int | None, *, freeze: bool = False,
) -> _Window:
    """Resolve a request's window once, before the first store call (SPEC 3.4).

    - `last_ms` becomes an absolute floor, anchored at the bound the request gave (its
      `id_to`, an ended session) or at now. `freeze` pins `id_to` to the newest line after
      that, so rows arriving mid-export stay out, and it must not become the anchor: a
      board quiet for an hour exported that hour-old tail as "the last minute".
    - `until_ts` becomes an id ceiling folded into `id_to`: the ceiling is an index walk the
      length of the window, and every page of an export re-derived it.
    - `lo`/`hi` name the export file. A session's stamps and a `last_ms` floor are not row
      bounds (rows are scoped by id, and the floor falls back to now over a purged range),
      so they can cross the request's own bound; both sides then take `hi`, so the name
      never reads backwards. Only an inverted `since_ts`/`until_ts` is refused.
    """
    row = None
    if session is not None:
        row = store.resolve_session(session)
        if row is None:
            raise StarletteHTTPException(400, f"no such session: {_excerpt(session)}")
    bound = _upper_bound(row["end_id"] if row else None, id_to)
    anchor = None if last_ms is None else store._window_anchor(bound)
    floor_ts = None if anchor is None else anchor - last_ms / 1000.0
    lows = [since_ts, floor_ts, row["started_ts"] if row else None]
    highs = [until_ts, row["ended_ts"] if row else None]
    lo = max((b for b in lows if b is not None), default=None)
    hi = min((b for b in highs if b is not None), default=None)
    if lo is not None and hi is not None and lo > hi:
        lo = hi
    newest = None if bound is None or until_ts is None else store.newest_ts_at_or_below(bound)
    if until_ts is not None and (bound is None or (newest is not None and newest > until_ts)):
        # Skipped when the newest row at or below the bound is inside `until_ts`: the
        # ceiling is then at or above that row and no row lies between it and the bound,
        # so the fold selects nothing different. A client paging with `id_to` pinned at the
        # ceiling pays one primary-key seek per page instead of the walk.
        ceiling = await store.id_ceiling_safe(until_ts)
        bound = ceiling if bound is None else min(bound, ceiling)
    if freeze and bound is None:
        bound = store.max_id()
    scope = {
        "id_from": row["start_id"] if row else None, "id_to": bound,
        "since_ts": since_ts, "until_ts": until_ts, "floor_ts": floor_ts,
        "ceil_ts": anchor,
    }
    return _Window(scope, row["name"] if row else None, lo, hi)


async def _named_by_ids(store: Store, win: _Window, since_id: int | None) -> _Window:
    """With `since_id`, name the file from the first and last lines in the id range as well.

    A paused panel sends only ids, so a name taken from time bounds alone read `start-end`.
    `from` is the later of the time bound and the first line; `to` is the last line, which
    the frozen `id_to` every export resolves already holds under any time bound. An empty id
    range keeps the time-bound name.
    """
    if since_id is None:
        return win
    scope = win.scope
    first, _ = await store.query_lines_safe(
        since_id=since_id, id_from=scope["id_from"], id_to=scope["id_to"], limit=1, order="asc"
    )
    if not first:
        return win
    hi = store.newest_ts_at_or_below(scope["id_to"])
    assert hi is not None   # the first line is at or below it
    lo = max(b for b in (win.lo, first[0]["ts"]) if b is not None)
    return win._replace(lo=min(lo, hi), hi=hi)


def _session_range(store: Store, ref: str | None) -> SessionRange:
    """Resolve a `session=` value into inclusive id bounds; an unknown one is a 400."""
    if ref is None:
        return _NO_SESSION
    session = store.resolve_session(ref)
    if session is None:
        # A 400, not an empty range: an empty 200 reads the same as a run that captured nothing.
        raise StarletteHTTPException(400, f"no such session: {_excerpt(ref)}")
    return SessionRange(session["start_id"], session["end_id"])


async def _check_match(match: str | None) -> JSONResponse | None:
    """Refuse a match pattern that is too long, too large or will not compile, else None.

    Validated up front, and in one place for every read that takes `match`: compiling
    lazily inside the SQLite REGEXP callback made a bad pattern surface as an opaque 500.
    """
    return None if match is None else (await _compile_match(match))[1]


async def _compile_match(match: str) -> tuple[Any, JSONResponse | None]:
    """(compiled `match`, None), or (None, the 400 refusing it). Compiles off the loop:
    even a pattern inside the expansion bound takes tens of ms (store.compile_user_regex)."""
    if len(match) > MAX_MATCH_LEN:
        return None, _bad_request(f"match regex too long (max {MAX_MATCH_LEN} chars)")
    try:
        return await asyncio.to_thread(compile_user_regex, match), None
    except PatternTooLarge as exc:
        return None, _bad_request(f"match regex too large: {exc}")
    except regex.error as exc:
        return None, _bad_request(f"bad match regex: {exc}")


def _check_window(since_ts: float | None, until_ts: float | None) -> JSONResponse | None:
    """Refuse an inverted time window, else None. Every bound given is applied, so an
    inverted one selects nothing and would otherwise read as "the capture is empty"."""
    # FastAPI parses "inf" and "nan" as floats; neither bounds a window.
    for field, value in (("since_ts", since_ts), ("until_ts", until_ts)):
        if value is not None and not math.isfinite(value):
            return _bad_request(f"{field} must be a finite number")
    if since_ts is not None and until_ts is not None and until_ts < since_ts:
        return _bad_request("until_ts is before since_ts")
    return None


_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def export_filename(
    kind: str, session_name: str | None, since_ts: float | None,
    until_ts: float | None, ext: str,
) -> str:
    """The Content-Disposition filename for a streaming export.

    `<session>_<kind>_<from>-<to>.<ext>`, bounds as local time, `start`/`end` for an
    unbounded side. The caller passes the *effective* bounds (the window it is about to
    stream); this only formats them. Everything outside `[A-Za-z0-9._-]` becomes `_`, so
    a session named `run 1/2` cannot inject a quote or a path separator into the header.
    """
    name = _FILENAME_UNSAFE.sub("_", session_name) if session_name else "capture"

    def stamp(ts: float | None, unbounded: str) -> str:
        if ts is None:
            return unbounded
        try:
            return time.strftime("%Y%m%dT%H%M%S", time.localtime(ts))
        except (OverflowError, OSError, ValueError):   # past the platform's time_t (Windows: < 0)
            return "out-of-range"

    return f"{name}_{kind}_{stamp(since_ts, 'start')}-{stamp(until_ts, 'end')}.{ext}"


def _fmt_num(value: Any) -> str:
    return "" if value is None else str(value)


# Every position a spreadsheet may read as a cell start, followed by a formula character.
_FORMULA_START = re.compile(r"(?:^|(?<=[;\t\r\n]))(?=[=+\-@\t\r])")


def _csv_cell(value: Any, *, formula_guard: bool = True) -> str:
    """One RFC-4180 CSV cell, hardened against spreadsheet formula injection.

    Channel names and sids come from device `!pd`/`!p` lines, so a name like `=cmd(...)` or one
    containing a comma/quote/newline must neither execute on open in a spreadsheet nor break out
    of its cell. A leading formula/control char is prefixed with an apostrophe; the cell is
    quoted when it contains a delimiter. (Numeric fields go through `_fmt_num`, so a legitimate
    negative value is never mistaken for a formula.)

    Captured `raw` is guarded too: it is the largest device-controlled surface, and a
    spreadsheet is what a CSV gets opened in. The faithful rendering is jsonl (SPEC 3.4).
    `formula_guard=False` is for daemon-written vocabularies only (`dir`).

    A reader whose list separator is `;` (Excel in many locales) or TAB splits the cell there
    whatever the quoting, so a formula character after either, or after a line break, is
    guarded as at the start.
    """
    s = "" if value is None else str(value)
    if formula_guard:
        s = _FORMULA_START.sub("'", s)
    if any(c in s for c in (",", '"', "\n", "\r")):
        s = '"' + s.replace('"', '""') + '"'
    return s


def _attachment(filename: str) -> dict[str, str]:
    """The Content-Disposition header. The name is already restricted to `[A-Za-z0-9._-]`
    by export_filename, so plain quoting is safe."""
    return {"Content-Disposition": f'attachment; filename="{filename}"'}


def _text_lines(rows: Iterable[dict[str, Any]], show_port: bool = False, show_date: bool = False):
    """Yield the `mcu log` text rendering, one line per row (fmt_line, shared with the CLI)."""
    for r in rows:
        yield fmt_line(r, show_port, show_date) + "\n"


async def _spans_days(store: Store, **scope: Any) -> bool:
    """Whether a text export needs the date on its lines: the first and last line of its
    window fall on different local dates. Judged on the window and not on what the filters
    leave, which is known only once the whole file has been read. `mcu log export` judges
    the rows it pages itself the same way (cli._spans_days)."""
    ends = [(await store.query_lines_safe(limit=1, order=order, **scope))[0]
            for order in ("asc", "desc")]
    return all(ends) and not same_day(ends[0][0]["ts"], ends[1][0]["ts"])


def _several_ports(request: Request) -> bool:
    """Whether text spanning every port needs a `[port]` column: more than one port among
    those attached and those with stored rows (a detached board's history), counted as one set."""
    names = {p.alias for p in _ports(request).list()} | set(_store(request).stored_ports())
    return len(names) > 1


def _jsonl_lines(rows: Iterable[dict[str, Any]]):
    """Yield one JSON object per line, the same keys a /lines row carries."""
    for r in rows:
        yield json.dumps(r) + "\n"


def _csv_lines(rows: Iterable[dict[str, Any]]):
    yield "time,id,ts,port,dir,chan,seq,raw\n"
    for r in rows:
        yield (
            f"{fmt_local(r['ts'])},{_fmt_num(r['id'])},{_fmt_num(r['ts'])},"
            f"{_csv_cell(r['port'])},"
            # `dir` is a three-value vocabulary the daemon writes, and one of the three is
            # `-`: guarding it turned every sys and marker row into `'-`, which is neither
            # what the JSON row says nor anything a device could inject.
            f"{_csv_cell(r['dir'], formula_guard=False)},{_csv_cell(r['chan'])},"
            f"{_fmt_num(r['seq'])},{_csv_cell(r['raw'])}\n"
        )


# format -> (renderer, media type, filename extension) for /lines/export.
_LINES_EXPORT = {
    "text": (_text_lines, "text/plain", "txt"),
    "jsonl": (_jsonl_lines, "application/x-ndjson", "jsonl"),
    "csv": (_csv_lines, "text/csv", "csv"),
}


def _csv_can(rows: Iterable[dict[str, Any]]):
    """Yield CAN CSV: the fields of a /can/frames row, one frame per line.

    `can_id` is decimal, as in the JSON. `frame` repeats the id and the payload as candump
    writes them (`123#1E05`): a spreadsheet reads the bare hex of `data` as a number, so
    `00112233` loses its zeros and `1E05` becomes 100000, and the `#` keeps it text.
    """
    yield "time,id,ts,tick_ms,bus,can_id,ext,rtr,dlc,data,port,frame\n"
    for r in rows:
        yield (
            f"{fmt_local(r['ts'])},{_fmt_num(r['line_id'])},{_fmt_num(r['ts'])},"
            f"{_fmt_num(r['tick_ms'])},"
            f"{_fmt_num(r['bus'])},{_fmt_num(r['can_id'])},{int(r['ext'])},{int(r['rtr'])},"
            f"{_fmt_num(r['dlc'])},{_csv_cell(r['data_hex'])},{_csv_cell(r['port'])},"
            f"{_candump_frame(r)}\n"
        )


def _candump_frame(r: dict[str, Any]) -> str:
    """One frame as `candump -L` writes it. The digit count of the id is what tells a reader
    standard (3) from extended (8). A remote frame always carries its length, since SavvyCAN
    does not read a bare `R`."""
    can_id = f"{r['can_id']:08X}" if r["ext"] else f"{r['can_id']:03X}"
    return f"{can_id}#R{r['dlc']}" if r["rtr"] else f"{can_id}#{r['data_hex'] or ''}"


def _candump_lines(rows: Iterable[dict[str, Any]]):
    """Yield a `candump -L` log, which can-utils, python-can and SavvyCAN read: the host time
    of each frame, `can<bus>` for the interface, the frame. One port's frames only, since the
    format has nowhere to say which board a frame came from."""
    for r in rows:
        yield f"({r['ts']:.6f}) can{r['bus']} {_candump_frame(r)}\n"


# format -> (renderer, media type, filename extension) for a /can/frames export.
_CAN_EXPORT = {
    "csv": (_csv_can, "text/csv", "csv"),
    "candump": (_candump_lines, "text/plain", "log"),
}


# One TCP write per CSV row is what a million-row export actually spends its time on:
# StreamingResponse turns every yield into its own ASGI message. Coalescing to ~64 kB cut a
# 1.2M-row export from minutes to seconds.
_EXPORT_CHUNK_BYTES = 64 * 1024


def _chunked(lines: Iterable[str], size: int = _EXPORT_CHUNK_BYTES):
    """Coalesce per-row CSV lines into chunks of roughly `size` bytes."""
    buf: list[str] = []
    pending = 0
    for line in lines:
        buf.append(line)
        pending += len(line)
        if pending >= size:
            yield "".join(buf)
            buf, pending = [], 0
    if buf:
        yield "".join(buf)


def _csv_long(rows: Iterable[dict[str, Any]]):
    """Yield long CSV: one point per row (time,ts,tick_ms,sid,name,value,port,unit).

    Rows carry `out_name` and `cell` from `_export_rows`, which are the stored name and
    value unless `decode` renamed a bit lane or turned an enum into its label.
    """
    yield "time,ts,tick_ms,sid,name,value,port,unit\n"
    for r in rows:
        yield (
            f"{fmt_local(r['ts'])},{_fmt_num(r['ts'])},{_fmt_num(r['tick_ms'])},"
            f"{_csv_cell(r['sid'] or '')},"
            f"{_csv_cell(r['out_name'])},{r['cell']},{_csv_cell(r['port'])},"
            f"{_csv_cell(r['unit'])}\n"
        )


def _csv_wide(
    rows: Iterable[dict[str, Any]],
    names: list[str],
    header: list[str] | None = None,
    changes: bool = False,
    bands: dict[str, float] | None = None,
):
    """Yield wide CSV: one sample line per row (time,ts,tick_ms,<name>,...,port).

    Rows arrive ordered by (line_id, name); points sharing a line_id are one sample.
    `header` renames the columns for `decode` without changing what keys them: the header
    line is long gone by the time a mid-window redefinition arrives, so column identity has
    to stay the stored channel name. The `changes` baseline is per (port, name): without
    `port=` two boards share the file, and one board's sample is not the other's previous.
    """
    bands = bands or {}
    yield ",".join(["time", "ts", "tick_ms", *map(_csv_cell, header or names), "port"]) + "\n"
    cur_id: int | None = None
    ts = tick = port = None
    values: dict[str, tuple[str, float | None]] = {}
    last: dict[tuple[Any, str], tuple[str, float | None]] = {}
    emitted = False

    def emit() -> str | None:
        nonlocal emitted
        if changes:
            # Only the columns this sample carried are compared: a sample that omits a
            # channel must not read as "that column changed to empty".
            if emitted and all(
                not _changed(last.get((port, n)), cell, num, bands.get(n))
                for n, (cell, num) in values.items()
            ):
                return None
            last.update(((port, n), v) for n, v in values.items())
            emitted = True
        cols = [values.get(n, ("", None))[0] for n in names]
        return ",".join(
            [fmt_local(ts), _fmt_num(ts), _fmt_num(tick), *cols, _csv_cell(port)]) + "\n"

    for r in rows:
        if r["line_id"] != cur_id:
            if cur_id is not None:
                line = emit()
                if line is not None:
                    yield line
            cur_id = r["line_id"]
            ts, tick, port, values = r["ts"], r["tick_ms"], r["port"], {}
        values[r["name"]] = (r["cell"], r["num"])
    if cur_id is not None:
        line = emit()
        if line is not None:
            yield line


# --- decoded export (SPEC 9.2) -------------------------------------------------------



def _parse_deadband(spec: str | None, names: list[str]) -> dict[str, float]:
    """`name=value,name=value` into a per-channel threshold. Raises ValueError on a refusal.

    Names are checked against the exported selection, not the whole capture: a deadband on
    a channel this request does not export is a mistake, and ignoring it would hide it.
    """
    bands: dict[str, float] = {}
    for item in (spec or "").split(","):
        if not item:
            continue
        name, sep, value = item.partition("=")
        if not sep:
            # Checked before the name, so `deadband=ftest` is refused for its shape, not
            # for naming no exported channel.
            raise ValueError(f"deadband needs name=value: {_excerpt(item)}")
        if name not in names:
            raise ValueError(f"deadband names no exported channel: {_excerpt(item)}")
        if name in bands:
            raise ValueError(f"deadband names {_excerpt(name)} twice")
        # The SPEC 2.5 value grammar, not `float()` (class 22): that takes `inf`, `nan`,
        # other scripts' digits, `1_0` and padding.
        band = p.parse_plot_value(value)
        if band is None:
            raise ValueError(f"deadband value is not a number: {_excerpt(item)}")
        if band < 0:
            raise ValueError(f"deadband for {_excerpt(name)} must be >= 0")
        bands[name] = band
    return bands


def _def_decoders(raws: Iterable[str]) -> list[p.PlotDecoder]:
    """One decoder per distinct `!pd` text: learned into one, a redefinition of a sid would
    replace the declaration before it, and `_renders_as_label` has to see every one."""
    out = []
    for raw in dict.fromkeys(raws):
        dec = p.PlotDecoder()
        if dec.learn(raw):
            out.append(dec)
    return out


def _renders_as_label(decs: Iterable[p.PlotDecoder], name: str) -> bool:
    """Whether this channel's decoded cell is a label rather than a number.

    A bit lane is one as much as an enum is: `_decode_map` gives a lane the labels
    {0: "0", 1: "1"}, so `_render` sets `num=None` for it exactly as it does for an enum
    and `_changed` never consults the band. A deadband on either is silently inert, which
    is why both are refused rather than one.

    Keyed on every declaration of the name: a row is labelled by its own stream (SPEC 9.2),
    so a name one stream declares as a number still has rows the band applies to, and
    refusing it would be a false 400.
    """
    kinds = [k for dec in decs for k in dec.declared_kinds(name)]
    return bool(kinds) and all(k in ("enum", "bit") for k in kinds)


# column name, enum labels
_Decoded = tuple[str, dict[int, str] | None]
# By stream as well as name: a name two streams share keeps each one's own (SPEC 9.2).
_DecodeMap = dict[tuple[str | None, str], _Decoded]


def _decode_map(dec: p.PlotDecoder) -> _DecodeMap:
    """(sid, stored channel name) -> its _Decoded entry, for every declared stream.

    A bits channel is split into one stored point per lane at ingest, so decoding a lane is
    the rename to `<channel>.<lane>`; an enum stores its raw integer and renders as a label;
    an analog value is scaled at ingest and passes through.
    """
    out: _DecodeMap = {}
    for (sid, name), meta in dec.stream_meta().items():
        if meta["kind"] == "bit":
            # Labels, not values: a lane reads 0/1 in the CSV, never 0.0/1.0.
            out[sid, name] = (f"{meta['group']}.{name}", {0: "0", 1: "1"})
        elif meta["kind"] == "enum":
            out[sid, name] = (name, {int(v): lab for v, lab in meta["labels"]})
        else:
            out[sid, name] = (name, None)
    return out


def _render(
    row: dict[str, Any], dmap: _DecodeMap, decode: bool, unit: str | None
) -> dict[str, Any]:
    """`row` plus `out_name`, `cell` (CSV-ready), `num` (None where the cell is a label) and
    `unit`. Without `decode` the name and the value stay as stored."""
    out_name, labels = dmap.get((row["sid"], row["name"]), (row["name"], None))
    if not decode:
        out_name, labels = row["name"], None
    if labels is None:
        return {**row, "out_name": out_name, "cell": _fmt_num(row["value"]),
                "num": row["value"], "unit": unit}
    label = labels.get(int(row["value"]))
    # An enum value the definition does not name stays the raw integer.
    cell = _fmt_num(int(row["value"])) if label is None else _csv_cell(label)
    return {**row, "out_name": out_name, "cell": cell, "num": None, "unit": unit}


def _stream_rows(rows: Iterable[dict[str, Any]], sid: str | None):
    """Export rows belonging to one stream. A function, not an inline generator: the caller
    loops over the streams and the generator is drained long after the loop has moved on,
    so `sid` has to be bound at the call, not looked up when the first row arrives."""
    return (r for r in rows if r["sid"] == sid)


def _export_rows(
    rows: Iterable[dict[str, Any]],
    decs: dict[str, p.PlotDecoder] | None = None,
    defs: Iterable[tuple[int, str, str]] = (),
    decode: bool = True,
    declared: _Declared | None = None,
):
    """Export rows rendered through their own port's `!pd` definition in force at each;
    without `decode` it gives them their unit alone.

    `decs` holds one decoder per port, since a sid is unique only within one (SPEC 2.5).
    `defs` are the `(id, port, raw)` `!pd` rows inside the window, ascending, learned as the
    stream passes their id, so a stream redefined mid-window renders each half with its own
    labels. `declared` collects each channel's type and unit on the way. It is only added
    to, so a channel a redefinition drops keeps what described its samples.
    """
    declared = {} if declared is None else declared

    def note(port: str, dec: p.PlotDecoder) -> None:
        declared.update(
            ((port, sid, name), what) for (sid, name), what in dec.types_and_units().items())

    dmaps = {port: _decode_map(dec) for port, dec in (decs or {}).items()}
    for port, dec in (decs or {}).items():
        note(port, dec)
    pending = list(defs)
    i = 0
    for row in rows:
        while decs is not None and i < len(pending) and pending[i][0] < row["line_id"]:
            _id, port, raw = pending[i]
            dec = decs.setdefault(port, p.PlotDecoder())
            if dec.learn(raw):
                dmaps[port] = _decode_map(dec)
                note(port, dec)
            i += 1
        _type, unit = declared.get((row["port"], row["sid"], row["name"]), (None, None))
        yield _render(row, dmaps.get(row["port"], {}), decode, unit)


def _changed(
    prev: tuple[str, float | None] | None, cell: str, num: float | None, band: float | None
) -> bool:
    """Whether a field's rendered value moved enough to emit. First sight always does."""
    if prev is None:
        return True
    if band is not None and num is not None and prev[1] is not None:
        return abs(num - prev[1]) > band
    return cell != prev[0]


def _changes_long(rows: Iterable[dict[str, Any]], bands: dict[str, float]):
    """Long rows whose field changed since that field last emitted (per port, sid and name)."""
    last: dict[tuple[Any, Any, str], tuple[str, float | None]] = {}
    for row in rows:
        key = (row["port"], row["sid"], row["name"])
        if not _changed(last.get(key), row["cell"], row["num"], bands.get(row["name"])):
            continue
        last[key] = (row["cell"], row["num"])
        yield row


async def _plot_export_defs(
    store: Store, *, port: str | None, names: list[str], first_id: int, id_to: int | None,
    sid: str | None,
) -> tuple[dict[str, p.PlotDecoder], list[tuple[int, str, str]], list[str]]:
    """Decoders per port primed at the window's first row, the window's `!pd` rows, and the
    header of a wide file of stream `sid`.

    The definition describing a window's samples is normally declared before it (firmware
    rebroadcasts every few seconds), so priming reads from `first_id - PLOT_DEF_LOOKBACK`,
    the lookback the daemon uses on attach. It deliberately ignores the session's lower
    bound, which a definition declared just before the session started would otherwise fall
    outside. Every `!pd` in the lookback is read, not a newest-N: one board's rebroadcasts
    must not crowd another board's only definition out. One decoder per port, since a sid is
    unique only within one (SPEC 2.5); `port=` narrows that to a single board.
    """
    primed: list[dict[str, Any]] = []
    defs: list[tuple[int, str, str]] = []
    since = max(0, first_id - PLOT_DEF_LOOKBACK) - 1
    while True:
        page, truncated = await store.plot_defs_safe(port=port, since_id=since, id_to=id_to)
        for r in page:
            if r["id"] < first_id:
                primed.append(r)
            else:
                defs.append((r["id"], r["port"], r["raw"]))
        if not truncated or not page:
            break
        since = page[-1]["id"]
    primed.reverse()   # newest first: the first def seen per (port, sid) is the one in force
    decs: dict[str, p.PlotDecoder] = {}
    for row in primed:
        decs.setdefault(row["port"], p.PlotDecoder()).learn(row["raw"], keep_existing=True)
    return decs, defs, _wide_header(names, sid, primed, defs)


def _wide_header(
    names: list[str], sid: str | None, primed: list[dict[str, Any]],
    defs: list[tuple[int, str, str]],
) -> list[str]:
    """Decoded column labels of stream `sid`, fixed for the file: a CSV header cannot be rewritten.

    Each column takes the stream's first definition that names it, starting from the one in
    force at the window's first row, so a stream first declared *inside* the window still gets its
    lane names while a later redefinition does not rename a column mid-file. Without `port=`
    two boards can name a lane's group differently; the port with the newest definition
    before the window labels the column, and every cell still renders from its own port.
    """
    scans: dict[str, p.PlotDecoder] = {}
    for row in primed:   # newest first
        scans.setdefault(row["port"], p.PlotDecoder()).learn(row["raw"], keep_existing=True)
    labels: dict[str, str] = {}

    def label(scan: p.PlotDecoder) -> None:
        for (stream, name), entry in _decode_map(scan).items():
            if stream == sid:
                labels.setdefault(name, entry[0])

    for scan in scans.values():
        label(scan)
    for _id, port, raw in defs:
        if all(n in labels for n in names):
            break
        scan = scans.setdefault(port, p.PlotDecoder())
        if scan.learn(raw):
            label(scan)
    return [labels.get(n, n) for n in names]


def _enumerate_devices() -> list[dict[str, Any]]:
    """The /devices payload. Blocking: call from a worker thread."""
    by_id = _by_id_map()
    out = []
    for info in cached_comports():
        vid_pid = None
        if info.vid is not None and info.pid is not None:
            vid_pid = f"{info.vid:04X}:{info.pid:04X}"
        out.append(
            {
                "device": info.device,
                # Only resolve when there is a map to look up in. Off Linux there never
                # is, and realpath("COM7") is a pointless filesystem round trip that
                # answers with the port name glued onto the current directory.
                "by_id": by_id.get(os.path.realpath(info.device)) if by_id else None,
                "description": info.description or "",
                "vid_pid": vid_pid,
                "serial_number": info.serial_number,
            }
        )
    return out


def _by_id_map() -> dict[str, str]:
    """Map realpath(device) -> /dev/serial/by-id/... symlink, best effort (Linux)."""
    base = "/dev/serial/by-id"
    result: dict[str, str] = {}
    if os.name != "posix" or not os.path.isdir(base):
        return result
    try:
        for name in os.listdir(base):
            link = os.path.join(base, name)
            result[os.path.realpath(link)] = link
    except OSError:
        pass
    return result
