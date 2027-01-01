"""Serial port ownership: reader thread, line assembly, seq machinery, reconnect.

Built on plain pyserial (NOT pyserial-asyncio, which is unreliable on Windows, per
SPEC 3.1). Each port runs one blocking reader thread that opens the device through
`link.open_link` and hands received bytes to the event loop via
`loop.call_soon_threadsafe`. All parsing, storage, and response matching happen on the
loop. The thread-shared state is `_link`, `_write_health` and the stop event: writes,
the link close and `_write_health` are under `_write_lock`, but the reader publishes
`_link` and `stop()` reads it without the lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

import serial
from serial.tools import list_ports

from . import link as _link
from . import pjstream
from . import protocol as p
from .disconnects import LinkDown, hms
from .link import Link, is_url_device, open_link
from .store import (
    LINK_DETACHED,
    LINK_DOWN,
    LINK_UP,
    RESET_MORE,
    RESET_ROW,
    RX_CUT,
    RX_DROPPED,
    RX_MORE,
    RX_OVERFLOW,
    RX_UNSTORABLE,
    Store,
    StoreError,
    fold_breaks,
    rx_span,
)

# Joining a reader thread must never queue behind unrelated work, because detach and
# shutdown both wait on it. Reserving the *default* executor for that was the previous
# rule, and it is unenforceable: `asyncio.to_thread` is `run_in_executor(None, ...)`, so
# every ordinary use of the obvious stdlib idiom silently shares the pool (nine of them
# had accumulated). A private pool nothing else can reach removes the rule instead of
# restating it. Never shut down explicitly: every task submitted here is a join bounded
# at JOIN_TIMEOUT, so the atexit worker join is bounded too.
_join_pool = ThreadPoolExecutor(thread_name_prefix="mcu-join")

# What a failing break raises: pyserial's tcsendbreak surfaces termios.error, which is
# not an OSError, on POSIX.
try:
    import termios
    _BREAK_ERRORS: tuple[type[BaseException], ...] = (
        serial.SerialException, OSError, termios.error)
except ImportError:       # Windows
    _BREAK_ERRORS = (serial.SerialException, OSError)

JOIN_TIMEOUT = 2.0        # seconds to wait for a reader thread before taking its handle
MAX_PORTS = 32          # cap concurrent attaches so a flood cannot exhaust threads/sockets

# Device writes (send_raw, send_break, send_command) get a private pool for the same
# reason: on the default executor they queued behind session exports for tens of
# seconds. Two workers per port, one per write lock (_raw_lock, _cmd_lock); each task is
# bounded by link.WRITE_TIMEOUT or a break's own length.
_write_pool = ThreadPoolExecutor(max_workers=2 * MAX_PORTS, thread_name_prefix="mcu-write")
BACKOFF_MIN = 0.5
BACKOFF_MAX = 5.0
PRESENCE_POLL_S = 0.25    # how often an absent device is checked for while reconnecting
PRESENCE_SETTLE_S = 0.15  # grace after a device reappears, before the first open attempt
# Must be >= PRESENCE_POLL_S, or a polling reader outlives every entry it writes and the
# cache never hits: at 0.2 s against a 0.25 s poll, eight polls cost eight real scans.
COMPORTS_TTL_S = 0.3      # shared cache window over list_ports.comports()
RX_SAFETY_CAP = 4096    # drop a partial line longer than this (SPEC: 4 KB host cap)
RX_PENDING_S = 1.0      # an unterminated line this long without a byte is not one in flight
RX_PENDING_TEXT = 80    # how much of its end /status shows
_PENDING_CTL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x07\x08]")   # colour, cursor, bell, backspace
LOSS_ROW_EVERY_S = 5.0  # an open episode's further losses get a row this often
CARRIED_MAX = 256       # detached-alias counters kept for a later re-attach (see _carried)
RX_QUEUE_MAX = 10_000   # bound the loop-side line queue; overflow drops oldest, counted
# A commit stuck on a slow disk blocks the loop, not the reader thread, so what arrived
# meanwhile reaches the queue in one go: 2.2 s at 921600 baud and 20-byte lines is
# RX_QUEUE_MAX already. Bytes this late (RX_STALL_LAG_S) show such a stall, and their lines
# raise the queue's bound by their number, up to RX_STALL_MAX (about 30 MB of short ones). The
# bound comes down by a line for every RX_STALL_DECAY stored: slower than the backlog of a port
# whose lines arrive at under 3/4 of the rate they are stored at, so nothing of that is lost,
# and yet to RX_QUEUE_MAX under a flood the writer cannot keep up with. There a longer queue
# loses as much and only makes every line and command answer later. Nor is it raised
# while the queue is over RX_QUEUE_MAX and RX_STALL_BEHIND_S behind: where every commit takes this
# long every line is late, and the queue would climb to RX_STALL_MAX. A few stalls in a row pass.
RX_STALL_LAG_S = 0.25
RX_STALL_BEHIND_S = 10.0
RX_STALL_MAX = 200_000
RX_STALL_DECAY = 4
RX_BATCH_MAX = 1000     # lines handed to the store per consumer pass (one commit each)
RX_BATCH_POINTS = 10_000   # and plot points, as the store's own batch (_MAX_BATCH_POINTS)
STOP_BURST_S = 1.0      # how long stop() waits for the burst the store already has
# How long a command waits for the one in flight on its port before it is refused. Below the
# 5 s a client allows a call over its own timeout_ms (cli.py), so the refusal reaches it.
CMD_LOCK_WAIT_S = 4.0
# Distinct failure notices recorded per disconnected episode. Reconnect retries repeat
# for as long as the device stays away, so a sys row per attempt buries the capture in
# exactly the state where it most needs reading: an unplugged board overnight is
# thousands of identical "open failed" rows around the lines that matter. The reason is
# recorded once and the retries go to the daemon log instead. A few *distinct* reasons
# still get through, because a changed reason (node back, but permission denied) is news.
MAX_ERR_NOTICES = 3
LINK_DOWNS_KEPT = 64    # times down remembered per alias; stored windows read the sys rows
# How long a send with no deadline of its own waits for its row. A commit takes far less, so
# past this the capture is held up, and the caller learns that the line went out.
TX_ROW_WAIT_S = 1.0
IDENTIFY_TIMEOUT_MS = 1000   # the connect-time `ping` that names the board (SPEC 3.2)
# How far below the newest id prime_plot_defs is allowed to search for `!pd` rows. It
# deliberately mirrors PLOT_DEF_LOOKBACK in webui/api.js, which bounds the same scan for
# the same reason: a capture holding few or no `!pd` rows would otherwise be read back to
# its first event on every attach. 20000 ids is about 3 minutes at
# 100 lines/s, and firmware re-broadcasts `!pd` every 5 s, so this is only a bridge over
# the rebroadcast gap, never the source of truth for a definition.
PLOT_DEF_LOOKBACK = 20000

# An undecodable `!p`/`!pd`/`!ps`/`!can`, or a line with a byte above 0x7F, this long after the
# last one of its kind is a new episode (see SerialPort._opens_episode). By time, not ended by
# a line that decodes: firmware printing a good and a bad `!p` side by side, or `25.3°C`
# once a second, would otherwise get a sys row per line.
PLOT_BAD_QUIET_S = 10.0
# How long after connect a `!ps` with no definition is expected: firmware repeats each `!pd`
# about every 5 s (SPEC 2.5), so a late connect sees samples first. Longer than that period,
# or a board whose clock runs slow is announced on some connects.
PLOT_DEF_GRACE_S = 7.0

log = logging.getLogger(__name__)


async def learn_stored_plot_defs(store: Store, alias: str, decoder: p.PlotDecoder) -> None:
    """Teach `decoder` the newest stored `!pd` per sid of port `alias`, within
    PLOT_DEF_LOOKBACK ids of the newest row (see SerialPort.prime_plot_defs)."""
    top = store.max_id()
    raws: list[str] = []
    since, more = max(0, top - PLOT_DEF_LOOKBACK), True
    while more:
        rows, more = await store.plot_defs_safe(port=alias, since_id=since, id_to=top)
        raws += [row["raw"] for row in rows]
        since = rows[-1]["id"] if rows else top
    # Newest first, so the first def seen per sid is the current one. They are then learned
    # oldest first: the decoder's order is what gives a name two streams share to the last
    # one declared (SPEC 2.5), as it would be had the lines arrived live.
    scratch = p.PlotDecoder()
    current = [raw for raw in reversed(raws) if scratch.learn(raw, keep_existing=True)]
    for raw in reversed(current):
        decoder.learn(raw, keep_existing=True)



_comports_lock = threading.Lock()
_comports_cache: tuple[float, list[Any]] = (0.0, [])

# Only a bare device name, so a crafted device string cannot walk out of /sys/class/tty.
_TTY_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _is_absent_uart(device: str) -> bool:
    """True for a kernel serial-core port whose own driver found no hardware behind it.

    The 8250 driver registers a fixed bank of /dev/ttyS* (CONFIG_SERIAL_8250_RUNTIME_UARTS,
    32 on a typical desktop kernel) whether or not anything is wired to them, so `mcu
    devices` on a Linux host listed 32 unopenable ports and buried the one real adapter.
    pyserial intends to hide these - its comports() drops `subsystem == "platform"` for
    exactly this reason - but that check went stale when Linux 6.7 moved these devices onto
    the new `serial-base` bus, so they come through again on a current kernel.

    serial_core publishes port->type in sysfs, where PORT_UNKNOWN (0) is the driver saying
    it probed the slot and found nothing. Only ports carrying that attribute are judged at
    all, which is what makes this safe on embedded hardware: a real on-chip UART (a
    Raspberry Pi's ttyS0 mini-UART, an ARM SoC's ttyS1, a ttyAMA0) reports a nonzero type,
    and USB adapters (ttyUSB, ttyACM) do not use serial_core and have no `type` at all.
    Anything missing or unreadable is kept - never hide a port on a guess.
    """
    if sys.platform != "linux":
        return False
    name = device.rpartition("/")[2]
    if not _TTY_NAME_RE.fullmatch(name):
        return False
    try:
        with open(f"/sys/class/tty/{name}/type", encoding="ascii") as fh:
            return fh.read().strip() == "0"
    except OSError:
        return False   # no such attribute (USB adapters) or unreadable: keep the port


def cached_comports(max_age: float = COMPORTS_TTL_S) -> list[Any]:
    """`list_ports.comports()` behind a short shared TTL.

    Enumerating ports is a sysfs walk on Linux and a setupapi query on Windows (tens of
    milliseconds there). Every reader thread hits it while its device is missing, so one
    scan is shared across all of them for a poll interval instead of each paying its own.
    """
    global _comports_cache
    stamp, ports = _comports_cache
    if stamp and (time.monotonic() - stamp) < max_age:
        return ports
    started = time.monotonic()
    # Slow and blocking (a sysfs walk or a setupapi query): never under the lock.
    scanned = [p for p in list_ports.comports() if not _is_absent_uart(p.device)]
    with _comports_lock:
        # Stamp the scan by when it started, and only install it if it is newer than what
        # is cached. Two threads can scan concurrently; without this the slower one (which
        # saw the older state of the world) overwrites the fresher snapshot under a newer
        # stamp, so a device that just appeared reads as absent for another full TTL.
        if started > _comports_cache[0]:
            _comports_cache = (started, scanned)
    return scanned


def port_identity(dev: str) -> tuple[str, str | None]:
    """(short port name, description) of a device string that just opened.

    A by-id symlink names the port it currently points at (`/dev/ttyACM0`), which is what a
    person reads in dmesg and what fits a status chip; URLs and Windows names are their own
    short name. The description comes from pyserial's enumeration. Blocking: call from the
    reader thread, never the loop.
    """
    short = dev
    if os.name == "posix" and dev.startswith("/"):
        with contextlib.suppress(OSError):
            short = os.path.realpath(dev)
    try:
        for info in cached_comports():
            if info.device == short:
                return short, info.description or None
    except Exception:   # a setupapi hiccup must not cost the connection its status
        pass
    return short, None


def _normalize_com(name: str) -> str:
    r"""Fold a Windows port name so `COM12` and `\\.\COM12` compare equal."""
    return name.upper().removeprefix("\\\\.\\")


_Binding = tuple[str | None, str | None]   # (device, serial_number), as attached


def _port_keys(bindings: dict[str, _Binding]) -> dict[str, str]:
    """The port each alias's (device, serial_number) names right now, comparable between them.

    Links are resolved, so a by-id path matches the /dev/ttyACM* it points at. An alias whose
    port is unknown, or a URL (what two connections to one address mean is up to the far
    end), is left out. Can enumerate the ports: never call it on the loop.
    """
    infos: list[Any] = []
    if any(sn for _dev, sn in bindings.values()):
        try:
            infos = cached_comports()
        except Exception as exc:    # a setupapi hiccup: the open still refuses a second one
            log.debug("cannot resolve serial numbers: %s", exc)
    keys = {}
    for alias, (dev, sn) in bindings.items():
        if sn:
            dev = next((i.device for i in infos if i.serial_number == sn), None)
        if not is_url_device(dev):
            keys[alias] = _normalize_com(dev) if os.name == "nt" else os.path.realpath(dev)
    return keys


class PortError(RuntimeError):
    """Raised when an operation needs a connected port and there is none."""


class CaptureHeld(PortError):
    """The capture is what fails a send, not the port or the request: a 503."""


class PortDropped(PortError):
    """The link went away while a command that had been sent waited for its response."""


def validate_device(device: str | None) -> None:
    """`link.validate_device`, as a PortError so the endpoints answer 400 rather than 500."""
    try:
        _link.validate_device(device)
    except ValueError as exc:
        raise PortError(str(exc)) from None


def _response_seq(line: str) -> int | None:
    """Extract the seq integer from a `<...` response line, without validating the rest.

    Returns None if the line is not a response or carries no integer seq token. Used so a
    malformed response that still names a seq can resolve its pending command promptly.
    """
    norm = p.normalize_line(line)
    if not norm.startswith("<"):
        return None
    parts = p.split_tokens(norm[1:])   # U+0020 only (SPEC 2.1), as parse_response
    if not parts:
        return None
    # Same strictness as protocol.parse_seq_token, minus the lower bound: ASCII decimal
    # digits only and bounded in length, so `<+17 OK` or `<1_7 OK` cannot resolve the
    # pending command for 17, and a 5000-digit token answers None instead of raising the
    # bare ValueError that int() gives past CPython's digit limit.
    tok = parts[0]
    if not p.is_decimal_token(tok):
        return None
    seq = int(tok)
    # Bound it so a hostile token cannot overflow the SQLite INTEGER bind downstream;
    # 0 is kept (stored as-is) even though valid command seqs start at 1.
    return seq if 0 <= seq <= p.SEQ_MAX else None


class _RxPrep:
    """A received line whose write is queued: what `_settle_rx_line` needs to finish it."""

    __slots__ = ("future", "cls", "seq", "resp", "names", "after", "points", "index", "ts")

    def __init__(
        self,
        future: asyncio.Future,
        cls: p.LineClass,
        seq: int | None,
        resp: p.Response | None,
        names: frozenset[str] = frozenset(),
        after: int | None = None,
        points: int = 0,
        ts: float = 0.0,
    ) -> None:
        self.ts = ts
        self.points = points   # plot points it decoded to
        # Which of the port's received lines it is (see `_rx_in`); None when not counted.
        self.index: int | None = None
        self.future = future
        self.cls = cls
        self.seq = seq
        self.resp = resp
        self.names = names   # ad-hoc names this line admitted: given back if it is not stored
        self.after = after   # the newest stored line when this one was queued


class _Pending:
    __slots__ = ("seq", "future", "sent_ts", "behind", "answer")

    def __init__(self, seq: int, future: asyncio.Future, sent_ts: float,
                 behind: int = 0) -> None:
        self.seq = seq
        self.future = future
        self.sent_ts = sent_ts
        self.behind = behind   # lines the port had received when the command was registered
        self.answer: _RxPrep | None = None   # its answer, received and perhaps not stored yet


# A tick this far below the last one of its line type is a reset (as in the web UI, SPEC 9.2);
# less is lines printed out of order.
TICK_BACK_MS = 100
# Unless the counter can have wrapped since: the monitor's is 32 bits, a hand-written one may
# be 16. The slack is for lines the host stamps late.
TICK_WRAPS = (2**16, 2**32)
TICK_WRAP_SLACK_MS = 1000
TICK_DRIFT = 0.01   # of the elapsed time: an MCU on its internal RC oscillator
# Past this share of the counter's range that allowance fits any tick, so it proves no wrap
# (16 bits: a silence of about 26 minutes).
TICK_WRAP_MAX_SHARE = 0.25
RESET_ROW_GAP_S = 1.0   # at most one sys row per port in this time


def tick_went_back(prev: int, tick: int, elapsed_s: float) -> bool:
    """Whether `tick`, `elapsed_s` of host time after `prev`, means the target restarted.

    Not when a wrap explains it: the counter had time to reach its end, and stands about where
    it would after that time. The second half is what tells a board flashed within its first
    minute from a 16-bit counter that wrapped.
    """
    if prev - tick <= TICK_BACK_MS:
        return False
    elapsed = max(0.0, elapsed_s) * 1000
    for wrap in TICK_WRAPS:
        if prev < wrap <= prev + elapsed + TICK_WRAP_SLACK_MS:
            off = (tick - prev - elapsed) % wrap
            allowed = TICK_WRAP_SLACK_MS + elapsed * TICK_DRIFT
            if min(off, wrap - off) <= allowed <= wrap * TICK_WRAP_MAX_SHARE:
                return False
    return True


def _discard_pending_future(fut: asyncio.Future) -> None:
    """Consume a registered response future nobody is going to await.

    _fail_pending can set an exception on it (a disconnect landing while the command's
    write or tx-row insert is failing off-loop) after send_command has left the await
    that would have retrieved it. asyncio then logs "Future exception was never
    retrieved" when it is collected - one warning per disconnect-during-command. Every
    early exit that abandons the future calls this: retrieve the exception if one is
    already set, otherwise cancel so a later _fail_pending cannot set one.
    """
    if fut.done():
        if not fut.cancelled():
            fut.exception()
    else:
        fut.cancel()


class _EpisodeNotice:
    """Report a recurring condition once per episode, not once per occurrence.

    Unterminated garbage, an oversized line and rx queue overflow each want one sys row per
    episode. Only that rule lives here (`SerialPort._lose` accounts for the lost lines); the
    clear conditions genuinely differ (a clean line, a clean burst, a drain below half), so
    `clear()` is still the caller's. Lines that are stored but not decoded have episodes by
    time instead (PLOT_BAD_QUIET_S).
    """

    def __init__(self) -> None:
        self._armed = True

    @property
    def triggered(self) -> bool:
        """True while an episode is open (something was reported and not yet cleared)."""
        return not self._armed

    def report(self, emit: Callable[[], None]) -> None:
        """Emit only if this occurrence opens the episode."""
        if self._armed:
            self._armed = False
            emit()

    def clear(self) -> None:
        """The condition stopped: the next occurrence starts a new episode."""
        self._armed = True


@dataclass(frozen=True)
class _Loss:
    """Lost received lines: how many, when, and where in the capture, as the newest stored
    line id at the first and the last of them."""

    n: int
    first_ts: float
    last_ts: float
    first_id: int
    last_id: int
    cut: int = 0   # how many of `n` are partial lines cut off by a disconnect

    def __add__(self, other: _Loss) -> _Loss:
        return _Loss(self.n + other.n,
                     min(self.first_ts, other.first_ts), max(self.last_ts, other.last_ts),
                     min(self.first_id, other.first_id), max(self.last_id, other.last_id),
                     self.cut + other.cut)

    def times(self) -> str:
        return f"{hms(self.first_ts)} and {hms(self.last_ts)}"

    def where(self) -> str:
        return rx_span(self.first_id, self.last_id)


class _LossLedger:
    """An alias's placed losses that no committed sys row records yet, and when its link was
    down. It belongs to the alias and not to one attachment: a row can still be on its way
    when its port has stopped, and a re-attach is one time down."""

    def __init__(self) -> None:
        self.lost: _Loss | None = None               # no row yet, or it was refused
        self.rows: dict[asyncio.Task, _Loss] = {}    # filed, and not yet committed
        # Newest last. A window that this cut short would still show more than one of them.
        self.downs: deque[LinkDown] = deque(maxlen=LINK_DOWNS_KEPT)
        self.cuts = 0                                # partial lines cut off by a disconnect
        # Lines the store refused once their port had stopped waiting for them (see
        # SerialPort._abandon): part of the alias's rx_dropped, in no port's own counter.
        self.late = 0
        self.owed: set[asyncio.Future] = set()  # those it has not answered for yet

    def add(self, loss: _Loss) -> None:
        self.lost = loss if self.lost is None else self.lost + loss

    def follow(self, task: asyncio.Task, loss: _Loss, text: str) -> None:
        """`task` stores the row of `loss`; if that fails, the loss is back without one."""
        def done(t: asyncio.Task) -> None:
            del self.rows[t]
            if t.cancelled() or t.exception() is not None or not t.result():
                log.warning("row not stored: %s", text)   # the record if no later one lands
                self.add(loss)

        self.rows[task] = loss
        task.add_done_callback(done)

    @property
    def is_down(self) -> bool:
        return bool(self.downs) and self.downs[-1].end is None

    def down(self, after: int, first: bool = False) -> LinkDown:
        """The link is down from now, unless it already was; the record of it. `after` is the
        newest stored line, `first` a port that has yet to open for the first time."""
        if not self.is_down:
            self.downs.append(LinkDown(time.perf_counter(), time.time(), after, first))
        elif first and self.downs[-1].away:
            self.downs[-1].away[-1][1] = (after, time.time())
        return self.downs[-1]

    def up(self, newest: int) -> None:
        if self.is_down:
            down = self.downs[-1]
            down.end, down.end_ts, down.until = time.perf_counter(), time.time(), newest

    def pending(self) -> list[_Loss]:
        return [*([self.lost] if self.lost is not None else []), *self.rows.values()]


class _Hole(NamedTuple):
    """A loss, or a change of the link, with received lines still ahead of it: its row is
    stored after them, and a loss has no known place until then."""

    behind: int           # `_rx_in` then: every line up to there is ahead of it
    loss: _Loss | None    # None: the row of a change of the link that lost nothing
    text: str | None      # its sys row, or None inside an episode already announced
    ts: float
    write: list[asyncio.Future] | None = None   # see LinkDown

    @property
    def is_link(self) -> bool:
        return self.loss is None or bool(self.loss.cut)


@dataclass(eq=False)
class RxMark:
    """A moment in a port's received lines, for a verdict that ends there (SPEC 3.4)."""

    port: SerialPort
    behind: int               # `_rx_in` then: every line up to there was received before it
    dropped: int              # `rx_dropped` then, plus what is lost of those lines since
    cut: int | None = None    # once they are all stored or lost: none of them is past this id
    owed: int = 0             # of them, with the store still when their port stopped

    def owe(self, futs: Collection[asyncio.Future], cut: int) -> None:
        """Settle once the store has answered for `futs`, lines a stopped port left with it."""
        self.owed = len(futs)
        if not futs:
            self.cut = cut
            return

        def done(fut: asyncio.Future) -> None:
            nonlocal cut
            if fut.cancelled() or fut.exception() is not None:
                self.dropped += 1
            else:
                cut = max(cut, fut.result()["id"])
            self.owed -= 1
            if not self.owed:
                self.cut = cut

        for fut in futs:
            fut.add_done_callback(done)

    @property
    def left(self) -> int:
        """How many of those lines are not stored yet."""
        if self.owed:
            return self.owed
        return 0 if self.cut is not None else max(1, self.behind - self.port._rx_out)


@dataclass(frozen=True)
class _WriteHealth:
    """Consecutive failed writes, the last error, and when the streak began (SPEC 3.2)."""

    failures: int = 0
    last_error: str | None = None
    last_ts: float | None = None
    since: float | None = None


class SerialPort:
    def __init__(
        self,
        store: Store,
        loop: asyncio.AbstractEventLoop,
        alias: str,
        device: str | None = None,
        baud: int = 115200,
        serial_number: str | None = None,
        open_link_fn: Callable[[str, int], Link] | None = None,
        pj: pjstream.PlotJugglerStreamer | None = None,
        identify: bool = True,
        eol: str = p.DEFAULT_EOL,
    ) -> None:
        self._store = store
        self._loop = loop
        self._pj = pj
        self.alias = alias
        self.device = device
        self.baud = baud
        # Terminator appended to everything this port sends, unless a request overrides it.
        self.eol = eol if eol in p.EOL_BYTES else p.DEFAULT_EOL
        self.serial_number = serial_number
        # The device a serial_number attach actually opened, for /status. Kept apart from
        # self.device, which must stay None so every reconnect re-resolves the serial number
        # (the same board can come back on a different node).
        self.resolved_device: str | None = None
        # Accepted rather than created, so a test can drive the reader with an in-memory
        # Link instead of the only transport a real device offers (see link.SourceLink).
        self._open_link = open_link_fn or open_link

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._link: Link | None = None
        self._write_lock = threading.Lock()

        self._rx_bytes = bytearray()
        # Set when the cap dropped a line's head: the rest of that line, up to and including
        # its LF, is discarded too rather than stored as a line of its own.
        self._rx_discarding: _Loss | None = None
        self.discarded_at = 0.0           # monotonic, of the last bytes discarded with it
        self._discard_announced = False   # that line has a sys row of its own
        # Producer (_on_bytes, a loop callback) and consumer (_consume, a task) both run
        # on the event-loop thread, so a plain deque plus a wake Event does the job that
        # an asyncio.Queue would - without its per-item getter/waiter bookkeeping, which
        # is pure overhead on the hottest path in the daemon.
        self._rx_lines: deque[tuple[float, str]] = deque()
        self._stall_bound = 0           # lines the queue may hold after a stall (RX_STALL_LAG_S)
        self._keeping_up = True         # not far behind at the last batch (RX_STALL_BEHIND_S)
        self._rx_wake = asyncio.Event()
        self._consumer_task: asyncio.Task | None = None
        self._last_burst = False   # stop(): finish the burst in hand and exit
        # Lines queued so far, and those since stored, refused or shed: a loss is placed once
        # the second count reaches what the first one was at the time (see _Hole).
        self._rx_in = 0
        self._rx_out = 0
        self._batch_first: int | None = None
        self._holes: deque[_Hole] = deque()
        self._loss_row_at = -math.inf   # monotonic time of the last loss row
        self._loss_timer: asyncio.TimerHandle | None = None   # for a count not yet due
        self._link_row_sent = False     # one was, since the consumer last let it queue
        self._marks: list[RxMark] = []                       # not reached yet (see mark_rx)
        self._burst: list[asyncio.Future | None] = []        # the burst in hand's rows
        self._burst_lost = 0                                 # of them, in rx_dropped so far
        self._burst_ts = (0.0, 0.0)                          # when its lines came, first and last
        self._shed_in_pass = False     # the rx queue overflowed since this pass took its batch
        self._queue_overflow = _EpisodeNotice()
        self._bg_tasks: set[asyncio.Task] = set()

        self._seq = 0
        self._cmd_lock = asyncio.Lock()
        self._raw_lock = asyncio.Lock()   # single-flight for send_raw (see send_raw)
        self._pending: dict[int, _Pending] = {}
        # Disconnects whose unanswered commands wait for the lines received before them:
        # (`_rx_in` then, the commands, what to fail them with). See _fail_dropped.
        self._dropped: deque[tuple[int, list[_Pending], Exception]] = deque()
        # Kind (a line type, or "0x7F") -> monotonic time of its last undecodable line.
        self._plot_bad_at: dict[str, float] = {}
        self._connected_at = 0.0                   # monotonic, for PLOT_DEF_GRACE_S
        self.plot_decoder = p.PlotDecoder()   # typed-stream defs for this port (SPEC 2.5)
        # Distinct ad-hoc `!p` names stored so far this run (SPEC 2.5): the store keeps a stats
        # row per name, so a device cannot mint them without bound. Carried across re-attach.
        self.plot_names: set[str] = set()

        self.connected = False
        # Closed on request (POST /ports/{alias}/disconnect) and not retrying; the attachment
        # stays so reconnect resumes it with the same parameters. Memory only: `mcu daemon
        # restart` carries it to the next daemon, a stop and start does not.
        self.held = False
        # Why the port is down (SPEC 3.4), null while connected. Loop-side only: the reader
        # thread passes its reason through _post like every other state change it observes.
        # "connecting" until the first open attempt resolves: null is reserved for a
        # connected port, and the attach response is built before that attempt.
        self.disconnect_reason: str | None = "connecting"
        self.disconnect_detail: str | None = None   # the failure's own text, beside the reason
        self.description: str | None = None   # pyserial's description of the port last landed on
        self.lines_rx = 0
        self.lines_tx = 0
        self.rx_bytes = 0            # every byte read, a line's end or not
        self.last_rx_ts: float | None = None   # when this attachment last read one
        self._last_rx_at = 0.0       # the same, monotonic: its age survives a clock step
        self._rx_open = 0            # bytes read since the last LF, kept or discarded
        self.answered = False        # a well-formed monitor response has arrived this daemon run
        self.rx_dropped = 0
        self.rx_replaced = 0         # received lines with a byte above 0x7F, stored as U+FFFD
        self.plot_undecodable = 0    # `!p`, `!pd`, `!ps` lines that did not decode (still stored)
        self.can_undecodable = 0     # `!can` lines that did not decode (still stored)
        self.plot_name_refused = 0   # `!p` lines refused past the ad-hoc name cap (still stored)
        self.resets = 0              # times a tick went back: the target may have restarted
        # Line type (and `!ps` stream) -> its last (tick, host time). Apart, because `!can`
        # ticks are stamped at reception and printed later, a stream can send buffered
        # samples, and a hand-written `!p` may use another counter.
        self.ticks: dict[str, tuple[int, float]] = {}
        self._reset_row_at = -math.inf   # monotonic
        self._reset_timer: asyncio.TimerHandle | None = None   # writes the row held back
        self._reset_text = ""            # the latest one's "A -> B"
        self._resets_unsaid = 0          # counted, and in no row yet
        # [how many a row on its way stands for, its write once queued] (see resets_pending)
        self._reset_rows: list[tuple[int, list[asyncio.Future]]] = []
        # Write health (SPEC 3.2): a port whose RX still flows while every write times out
        # reads as connected on every other counter. One immutable value, swapped in one
        # store: _write_bytes runs on a worker thread and status() reads on the loop, so
        # separate attributes could be read half-updated (review class 40).
        self._write_health = _WriteHealth()
        self.target: str | None = None   # `<name>` from `OK monitor 1 <name>` after connect
        self.identify = identify         # off for firmware that is not a monitor (SPEC 3.4)
        # Once-per-episode sys rows for the ways a port sheds data (see _EpisodeNotice).
        self._unterminated = _EpisodeNotice()
        self._oversized = _EpisodeNotice()
        self._name_overflow = _EpisodeNotice()
        # The open drop episode (SPEC 2.2): its sys row goes in when a line stores again,
        # since the store that refused the lines would refuse the notice too.
        self._unstorable: _Loss | None = None
        self._unstorable_why = ""
        self.ledger = _LossLedger()   # PortManager passes on the alias's own
        self._newest = 0
        # Per-episode failure bookkeeping, all loop-side (see _on_error): reasons already
        # recorded, notices withheld as repeats, and failed open attempts, which the next
        # successful connect reports as a single count.
        self._err_seen: set[str] = set()
        self._err_suppressed = 0
        self._open_failures = 0

    # -- lifecycle --------------------------------------------------------------------

    def start(self) -> None:
        self.ledger.down(self._newest_line(), first=True)
        self._consumer_task = self._loop.create_task(self._consume())
        self._thread = threading.Thread(
            target=self._reader, name=f"serial-{self.alias}", daemon=True
        )
        self._thread.start()

    @property
    def binding(self) -> _Binding:
        return self.device, self.serial_number

    async def hold(self) -> None:
        self._mark_held()
        self.ledger.down(self._newest_line())
        await self.stop("disconnect")

    def _mark_held(self) -> None:
        self.held = True
        self.disconnect_reason = "manual"
        self.disconnect_detail = None

    def start_held(self) -> None:
        """In place of start(): attached but never opened, as hold() leaves a port."""
        self.ledger.down(self._newest_line(), first=True)
        self._mark_held()
        self._spawn_sys(f"port {self.alias} attached, still disconnected on request; "
                        "reconnect to resume")

    async def stop(self, cause: str = "detach") -> None:
        """Stop the reader and consumer; `cause` names the stop in the dropped-lines row."""
        again = self._stop.is_set()
        self._stop.set()
        behind = False
        was_connected = self.connected
        link = self._link
        if link is not None:
            # Native ports implement this; pyserial's URL handlers (socket://, rfc2217://)
            # do not, and the Link says so with a bool rather than letting a suppressed
            # AttributeError make the call look effective when it never was.
            # Suppressed: a transport that raises from cancel must not cost the join and
            # the handle close below, which are what detach is actually here for.
            with contextlib.suppress(Exception):
                link.cancel_read()
        if self._thread is not None:
            await self._loop.run_in_executor(_join_pool, self._thread.join, JOIN_TIMEOUT)
            if self._thread.is_alive():
                log.warning(
                    "port %s: reader thread did not exit within 2 s; "
                    "closing the device handle from here", self.alias
                )
                # Close it ourselves rather than leaving the handle held by a thread that
                # is not coming back. Windows serial handles are exclusive, so a re-attach
                # of the same COM port would otherwise fail with ERROR_ACCESS_DENIED.
                link = self._link
                if link is not None:
                    # Off the loop: a stalled write holds _write_lock for up to
                    # WRITE_TIMEOUT, so acquiring it here froze the whole daemon for 2 s on
                    # any detach, reconnect or shutdown that landed during one.
                    # On _join_pool, not asyncio.to_thread: this close is what frees an
                    # exclusive handle for the next attach (see _join_pool).
                    await self._loop.run_in_executor(
                        _join_pool, self._close_link_locked, link
                    )
        down = self.ledger.down(self._newest_line())   # a reader that is stuck never says so
        if self._consumer_task is not None:
            # Its burst is already with the store, so give it a moment to land: a refusal is
            # then counted, and the losses below are placed after its lines.
            self._last_burst = True
            self._rx_wake.set()
            with self._store.no_hold():
                await asyncio.wait(
                    {self._consumer_task},
                    timeout=STOP_BURST_S if cause != "shutdown" else STOP_BURST_S / 5)
            behind = not self._consumer_task.done()
            self._consumer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._consumer_task
        # Whatever the consumer never reached is lost here, so count it like every other
        # shedding path: with a store that is behind, a detach or a reconnect threw away
        # up to RX_QUEUE_MAX received lines while /status still reported rx_dropped 0.
        # The partial line too: _on_disconnect leaves it for this row once stopping.
        if self._unstorable is not None:
            self._close_unstorable(stopping=True)   # no later line will end the episode
        stranded = len(self._rx_lines)
        partial = self._take_partial()
        if stranded or partial:
            self._shed(stranded)
            lost = []
            if stranded:
                lost.append(f"{stranded} received line{'s' if stranded != 1 else ''} "
                            "not yet stored")
            if partial:
                lost.append(f"a {partial}-byte partial line")
            text = f"{RX_DROPPED.format(port=self.alias)}{' and '.join(lost)} at {cause}"
            # The row goes through the store that was behind, and the barrier below may
            # cancel it: the log line is the record that cannot be lost.
            log.warning(text)
            self._lose(stranded + (1 if partial else 0), text)
        first = self._rx_out
        self._rx_out = self._rx_in      # nothing more will be taken from the queue
        if not behind:                  # else what became of the last burst is not known
            self._burst, self._burst_lost = [], 0
            self._reach_marks(self._rx_in, self._newest_line())
        else:
            for mark in self._marks:
                ahead = self._burst[:max(0, mark.behind - first)]
                mark.dropped += ahead.count(None)
                mark.owe([f for f in ahead if f is not None], self._newest_line())
            self._marks = []
        self._record_losses(
            stopping=True, newest=self._store.max_queued_id() if behind else None)
        self._say_resets(stopping=True)
        if cause == "detach":
            # Without it the board's lines simply stop, which reads later as a hung board.
            down.away.append([(self._newest_line(), time.time()), None])
            self._spawn_sys(LINK_DETACHED.format(port=self.alias), True, down.write)
        elif cause == "disconnect" and not again:
            # Filed here: the reader's own row is withheld once the stop event is set.
            self._spawn_sys(f"{LINK_DOWN.format(port=self.alias)} on request; reconnect to resume",
                            True, down.write)
        elif cause == "re-attach" and was_connected:
            self._spawn_sys(f"{LINK_DOWN.format(port=self.alias)} to re-attach", True, down.write)
        # A PortError (not cancel()): CancelledError is a BaseException and would blow
        # through send_command's caller instead of resolving as a normal error envelope.
        self._fail_pending(PortError(f"port {self.alias} detached"))
        # Let in-flight sys-row writes land (or cancel them if the store is wedged),
        # so no task dies pending at loop close.
        if self._bg_tasks:
            # Ports stop one after another, and no row lands under another process's write
            # lock: the full wait for each would add up past what a stop is given.
            locked = cause == "shutdown" and self._store.db_locked_since is not None
            _done, still_pending = await asyncio.wait(
                set(self._bg_tasks), timeout=STOP_BURST_S / 5 if locked else 2.0)
            # A loss row is left to finish, since its ledger must learn whether it was stored.
            # A stopping store resolves it, unless it still waits for room in a full queue.
            for task in still_pending - self.ledger.rows.keys():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    # -- reader thread ----------------------------------------------------------------

    def _resolve_device(self) -> str | None:
        """Resolve the device string, mapping serial_number -> device if requested."""
        if self.serial_number:
            for info in cached_comports():
                if info.serial_number == self.serial_number:
                    return info.device
            return None
        return self.device

    def _device_present(self) -> bool:
        """Cheap test for "is the device node there at all", used to gate reconnect polling.

        Deliberately conservative: anything that cannot be tested without actually opening
        something (socket://, rfc2217://, an unset device) answers True, which leaves the
        plain exponential backoff in charge. A failed test answers True for the same
        reason, and because this runs inside the reader's retry wait: an escaping exception
        would kill the thread and end the reconnect attempts for good.
        """
        try:
            if self.serial_number:
                return self._resolve_device() is not None
            dev = self.device
            if is_url_device(dev):
                return True   # nothing to stat; connecting is the only test
            if os.name == "nt":
                # os.path.exists is useless for COM names; match the enumeration instead.
                want = _normalize_com(dev)
                return any(_normalize_com(info.device) == want for info in cached_comports())
            return os.path.exists(dev)
        except Exception as exc:
            log.debug("port %s: presence test failed: %s", self.alias, exc)
            return True

    def _retry_wait(
        self, backoff: float, wait: Callable[[float], bool] | None = None
    ) -> float | None:
        """Wait out one retry interval; return the next backoff, or None if stopping.

        A device that is merely absent (unplugged, or still enumerating after a replug) is
        cheap to test for, so poll for it every PRESENCE_POLL_S and attempt the open the
        moment it is back. Reconnect latency is then a fraction of a second rather than
        however far the backoff had doubled while the device was out - by the time a human
        finished replugging, that was typically the whole BACKOFF_MAX.

        A device that *is* present but will not open (busy, permissions, udev rules still
        landing) gets the full interval instead, since retrying that at 4 Hz only spins.

        `wait` is the sleep, defaulting to the stop event's. Passing one lets the policy
        (which interval, when the backoff restarts) be asserted exactly, instead of
        inferred from elapsed wall clock against a slop that Windows CI has already grazed
        (0.391 s measured against a 0.4 s wait). Not a Clock: one real implementation plus
        a test double is a hypothetical seam, and nothing else here needs the time.
        """
        sleep = wait if wait is not None else self._stop.wait
        if self._device_present():
            if sleep(backoff):
                return None
            return min(backoff * 2, BACKOFF_MAX)
        deadline = time.monotonic() + backoff
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return min(backoff * 2, BACKOFF_MAX)
            if sleep(min(PRESENCE_POLL_S, remaining)):
                return None
            if self._device_present():
                # The node can appear a moment before it is openable, so settle briefly;
                # a reappearance is a fresh situation, so the backoff starts over.
                if sleep(PRESENCE_SETTLE_S):
                    return None
                return BACKOFF_MIN

    def _reader(self) -> None:
        backoff = BACKOFF_MIN
        while not self._stop.is_set():
            dev = None
            try:
                dev = self._resolve_device()
                msg = (
                    f"no device for serial_number {self.serial_number}"
                    if self.serial_number else "no device configured"
                )
            except Exception as exc:
                # Enumerating ports can fail (a setupapi hiccup on Windows, an unreadable
                # sysfs attribute). This call sat outside the retry path, so such a failure
                # killed the reader thread outright: `connected` was already false, so the
                # port read exactly like one still retrying, and it never retried again.
                msg = f"device lookup failed: {exc}"
            if dev is None:
                self._post(self._on_error, msg, True, "no_device", msg)
                backoff = self._retry_wait(backoff)
                if backoff is None:
                    break
                continue
            try:
                link = self._open_link(dev, self.baud)
            except Exception as exc:
                # Present but unopenable (busy, permissions) is a different problem from a
                # board that went away between the resolve and the open, and only this
                # moment can tell them apart.
                reason = "open_failed" if self._device_present() else "no_device"
                self._post(self._on_error, f"open {dev} failed: {exc}", True, reason,
                           str(exc))
                backoff = self._retry_wait(backoff)
                if backoff is None:
                    break
                continue
            # stop() may have given up waiting for this thread while the open was still
            # blocking (a socket:// connect runs to pyserial's 5 s POLL_TIMEOUT, past the
            # 2 s join deadline), in which case it read self._link while it was still
            # None and closed nothing. Nobody else will close this handle, so do it here.
            if self._stop.is_set():
                with contextlib.suppress(Exception):
                    link.close()
                break
            self._link = link
            self._post(self._on_connect, dev, *port_identity(dev))
            # The backoff starts over only after a connection that proved itself: one that
            # opens and drops at once (a TCP bridge whose serial side is down) would
            # otherwise be retried, and written up in three rows, every BACKOFF_MIN for good.
            opened, carried = time.monotonic(), False
            try:
                while not self._stop.is_set():
                    # Block for the first byte of a burst, timestamp it, then drain whatever
                    # else has already arrived. This stamps each burst at its arrival instead
                    # of lumping up to READ_TIMEOUT of lines under one coarse time, which
                    # matters for host-time plotting of fast streams (SPEC 9.2).
                    data = link.read(1)
                    if not data:
                        continue                    # read timeout: loop to recheck the stop event
                    carried = True
                    ts = time.time()
                    buf = bytearray(data)
                    try:
                        link.drain(buf)
                    finally:
                        # Post whatever arrived even when drain raises. At EOF a socket://
                        # port reports readable and pyserial raises from inside drain, with
                        # complete lines already sitting in buf; posting only on success
                        # threw that burst away, so a response received just before the link
                        # dropped was neither delivered nor logged (SPEC 3.2 requires the
                        # logging half). Native ports fail the same way via in_waiting.
                        if buf:
                            self._post(self._on_bytes, ts, bytes(buf))
            except Exception as exc:
                self._post(self._on_error, f"read error: {exc}", False, "read_error",
                           str(exc))
            finally:
                # Under the write lock, so a write blocked inside the driver finishes before
                # the handle goes away (see _write_bytes). cancel_write first, where the
                # transport has it, so a stalled write cannot hold the lock for the full
                # WRITE_TIMEOUT while a disconnect is being processed. Suppressed because
                # this sits outside the reader's own guard: a Link raising here would kill
                # the thread and leak the handle the close below is about to take.
                with contextlib.suppress(Exception):
                    link.cancel_write()
                self._close_link_locked(link)
                self._post(self._on_disconnect)
            if self._stop.is_set():
                break
            if carried or time.monotonic() - opened >= BACKOFF_MAX:
                backoff = BACKOFF_MIN
            backoff = self._retry_wait(backoff)
            if backoff is None:
                break

    def _post(self, fn, *args) -> None:
        """Schedule a loop-side callback from the reader thread.

        A reader that outlived stop()'s join deadline can still be running after the loop
        has closed (a socket:// open blocks for pyserial's 5 s POLL_TIMEOUT, longer than
        the 2 s join). call_soon_threadsafe then raises RuntimeError, which would escape
        _reader and kill the thread through the excepthook, leaving its device handle open.
        There is nothing left to deliver to at that point, so drop the callback instead.
        """
        try:
            self._loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            if not self._loop.is_closed():
                raise
            log.debug("port %s: loop closed, dropping late callback %s", self.alias, fn)

    # -- loop-side callbacks ----------------------------------------------------------

    def _spawn_sys(
        self, text: str, stopping: bool = False, write: list[asyncio.Future] | None = None,
        ts: float | None = None,
    ) -> asyncio.Task | None:
        """Fire-and-forget a sys-row write, keeping a strong task reference.

        The event loop holds only weak references to tasks, so an unreferenced
        create_task can be garbage-collected mid-flight and the row silently lost.

        `stopping` is for the rows stop() itself files: it has already set the stop event,
        and its _bg_tasks barrier below still bounds and cancels them. `write` is given the
        store's future for the row once it is queued. `ts` is for a row that waited.
        """
        if self._stop.is_set() and not stopping:
            # Stopping: stop() has (or is about to have) awaited the _bg_tasks barrier;
            # a task spawned after it would die pending at loop close. The reader thread
            # can still post callbacks that land here after the join timeout.
            return None
        task = self._loop.create_task(self._store_sys(text, write, ts))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _spawn_link_row(self, text: str, write: list[asyncio.Future] | None = None) -> None:
        """_spawn_sys for a change of the link, stored after the lines received before it:
        they can wait behind a held commit, and a crash message belongs ahead of the
        disconnect that followed it."""
        if self._stop.is_set():
            return
        self._holes.append(_Hole(self._rx_in, None, text, time.time(), write))
        if self._rx_out < self._rx_in:
            self._store.hurry()     # nothing follows those lines: no more are worth a hold
        self._record_losses()

    def _spawn_loss(self, text: str, loss: _Loss, stopping: bool = False,
                    write: list[asyncio.Future] | None = None, ts: float | None = None) -> None:
        """_spawn_sys for a row recording `loss`, which is kept if the row is not stored."""
        self._loss_row_at = time.monotonic()
        task = self._spawn_sys(text, stopping, write, ts)
        if task is None:
            self.ledger.add(loss)
        else:
            self.ledger.follow(task, loss, text)

    def _newest_line(self) -> int:
        if self._store.writer_alive:
            self._newest = self._store.max_id()
        return self._newest

    def _lose(self, n: int, text: str, notice: _EpisodeNotice | None = None,
              cut: int = 0, write: list[asyncio.Future] | None = None) -> None:
        """Account for `n` received lines that will not be stored.

        `text` is their sys row; inside an episode `notice` has already announced they are
        only counted, and later rows give the count (see _record_losses).
        """
        self.rx_dropped += n
        self.ledger.cuts += cut
        announce = notice is None or not notice.triggered
        if notice is not None:
            notice.report(lambda: None)
        now, at = time.time(), self._newest_line()
        self._holes.append(_Hole(
            self._rx_in, _Loss(n, now, now, at, at, cut), text if announce else None, now, write))
        self._record_losses()

    def _record_losses(self, stopping: bool = False, newest: int | None = None,
                       draining: bool = False) -> None:
        """Write the row of each loss and change of the link whose place is now known, in the
        order they happened, and the count of an episode's further losses: when it is over, and
        every LOSS_ROW_EVERY_S while it goes on, since a killed daemon takes a count held in
        memory with it and the capture would then read as whole. A stopping port keeps them for
        stop(), whose rows still land, but for the consumer (`draining`): stop() waits for it,
        and it stores later lines.

        `newest`: what to place them by when lines ahead of them are still being stored."""
        if self._stop.is_set() and not (stopping or draining):
            return
        late = stopping or draining
        while self._holes and self._holes[0].behind <= self._rx_out:
            hole = self._holes.popleft()
            self._link_row_sent |= hole.is_link
            loss, text = hole.loss, hole.text
            if loss is None:
                self._spawn_sys(text, late, hole.write, hole.ts)
                continue
            loss = replace(loss, last_id=max(
                loss.last_id, self._newest_line() if newest is None else newest))
            if text is not None:
                self._spawn_loss(text + loss.where(), loss, late, hole.write, hole.ts)
            else:
                self.ledger.add(loss)
        over = self._unstorable is None and not self._lost_ahead() and not any(
            n.triggered for n in (self._unterminated, self._oversized, self._queue_overflow))
        # Not with a row still waiting for the store: under a foreign lock they would pile up.
        due = not self.ledger.rows and \
            time.monotonic() - self._loss_row_at >= LOSS_ROW_EVERY_S
        if self.ledger.lost is not None and (
                stopping or (over or due) and not self._stop.is_set()):
            loss, self.ledger.lost = self.ledger.lost, None
            self._spawn_loss(
                f"{RX_DROPPED.format(port=self.alias)}{loss.n}{RX_MORE}"
                f"{'s' if loss.n != 1 else ''} between {loss.times()}{loss.where()}",
                loss, stopping)
        if (self.ledger.lost is not None or self.ledger.rows) and self._loss_timer is None \
                and not self._stop.is_set():
            # A board that goes silent mid-episode sends nothing more to come here by, for the
            # count or for a row the store refuses.
            wait = self._loss_row_at + LOSS_ROW_EVERY_S - time.monotonic()
            self._loss_timer = self._loop.call_later(
                wait if wait > 0 else LOSS_ROW_EVERY_S, self._loss_row_due)

    def _loss_row_due(self) -> None:
        self._loss_timer = None
        self._record_losses()

    def _lost_ahead(self) -> list[_Loss]:
        """The losses that still wait for their place."""
        return [h.loss for h in self._holes if h.loss is not None]

    def unrecorded_loss(self) -> list[_Loss]:
        """Lost lines in no committed sys row yet."""
        now, newest = time.time(), self._newest_line()
        open_ = [x for x in (self._unstorable, self._rx_discarding) if x is not None]
        return [*open_, *self.ledger.pending(),
                *(replace(x, last_ts=now, last_id=newest) for x in self._lost_ahead())]

    @property
    def rx_loss_ahead(self) -> int:
        """Lines in `rx_dropped` that were received behind lines not yet stored."""
        return sum(x.n for x in self._lost_ahead())

    @property
    def cuts_ahead(self) -> int:
        """Those of them that are partial lines cut off by a disconnect."""
        return sum(x.cut for x in self._lost_ahead())

    def _on_connect(self, dev: str, short: str | None = None,
                    description: str | None = None) -> None:
        if self.ledger.is_down and not self._stop.is_set():
            self.ledger.up(self._newest_line())
        self.connected = True
        self._connected_at = time.monotonic()
        self._plot_bad_at.clear()
        self.disconnect_reason = None
        self.disconnect_detail = None
        self.resolved_device = short or dev
        self.description = description
        # Report the retries as one number on the way back up. The individual attempts were
        # withheld (see _on_error), so without this a link that took ten minutes and 300
        # attempts to come back looks exactly like one that reconnected immediately.
        failed = self._open_failures
        self._err_seen.clear()
        self._err_suppressed = 0
        self._open_failures = 0
        note = ""
        if failed:
            note = f" (after {failed} failed attempt{'s' if failed != 1 else ''})"
        self._spawn_link_row(f"{LINK_UP.format(port=self.alias)}{dev}{note}")
        self.target = None
        if self.identify and not self._stop.is_set():
            task = self._loop.create_task(self._identify())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def _identify(self) -> None:
        """Ping once after connect; a monitor answers `monitor 1 <name>` (SPEC 2.4).

        An ST-LINK moved between two boards keeps its alias and device while the board
        behind it changes, so the name is asked for on every connect. Anything but a
        monitor answer leaves `target` None; the exchange is captured as ordinary
        cmd/resp rows either way.
        """
        try:
            res = await self.send_command("ping", IDENTIFY_TIMEOUT_MS)
        except (PortError, StoreError):
            return
        parts = p.split_tokens(str(res.get("data") or ""))
        if res.get("status") == "ok" and len(parts) >= 3 and parts[0] == "monitor":
            self.target = parts[2]
            self._spawn_sys(f"port {self.alias} target: {' '.join(parts)}")
            if p.is_decimal_token(parts[1]) and int(parts[1]) > p.PROTO_VERSION:
                self._spawn_sys(
                    f"port {self.alias}: the monitor speaks protocol {parts[1]}, newer than "
                    f"this MCUscope knows ({p.PROTO_VERSION}); some of its lines may not "
                    f"decode, so upgrade MCUscope")

    def _take_partial(self) -> int:
        """Drop the unterminated line in progress and return its length; the caller counts it."""
        partial = len(self._rx_bytes)
        self._rx_bytes.clear()
        self._rx_open = 0
        self._end_discard()   # the line being discarded ended with the link
        return partial

    def _end_discard(self) -> None:
        """The line whose head the cap dropped has ended. It was counted and placed there; if
        anything else was stored since, its end is lost from a later place too."""
        head, self._rx_discarding = self._rx_discarding, None
        if head is None:
            return
        own_row = self._discard_announced and not self.ledger.rows and not self._lost_ahead()
        if head.last_id > head.first_id + own_row:
            text = f"{RX_DROPPED.format(port=self.alias)}the rest of an unterminated line"
            if self._discard_announced and self._rx_out == self._rx_in:
                # Nothing is ahead of it, so its place is where its last bytes came: a
                # disconnect can end it much later.
                self._spawn_loss(text + head.where(), head, self._stop.is_set())
                return
            self._holes.append(_Hole(
                self._rx_in, head, text if self._discard_announced else None, time.time()))
            self._record_losses()

    def _on_disconnect(self) -> None:
        # Drop any partial line from the old connection. Keeping it glued the trailing
        # fragment onto the first line received after reconnect ("PARTIAL-" + "NEW LINE"),
        # corrupting exactly one line per replug - and if that line was a `<seq` response
        # or a `!can` frame, it was misclassified rather than merely ugly. Once stopping,
        # this row is withheld, so stop() takes the partial for its own row instead.
        partial = 0 if self._stop.is_set() else self._take_partial()
        # Down already unless it was connected: since start(), hold() or the last time. Once
        # stopping it is stop() that says so: the alias can have another port by now.
        write = self.ledger.down(self._newest_line()).write \
            if self.connected and not self._stop.is_set() else None
        if partial:
            self._lose(1, f"{RX_CUT.format(port=self.alias)}a {partial}-byte partial line)",
                       cut=1, write=write)
        elif self.connected:
            self._spawn_link_row(LINK_DOWN.format(port=self.alias), write)
        self.connected = False
        self.target = None
        # Fail in-flight commands promptly: no response can arrive on a dead link,
        # so callers should not wait out their full timeout. But not before the lines
        # received ahead of the drop are settled: an answer can be among them.
        exc = PortDropped(f"port {self.alias} disconnected")
        if self._pending and self._rx_out < self._rx_in:
            self._dropped.append((self._rx_in, list(self._pending.values()), exc))
        else:
            self._fail_pending(exc)

    def _fail_dropped(self) -> None:
        """Fail the commands a disconnect left unanswered, once every line received before
        it is settled. Only those: the port can be connected again, with new ones."""
        while self._dropped and self._dropped[0][0] <= self._rx_out:
            _, pends, exc = self._dropped.popleft()
            for pend in pends:
                if not pend.future.done():
                    pend.future.set_exception(exc)
                if self._pending.get(pend.seq) is pend:
                    del self._pending[pend.seq]

    def _fail_pending(self, exc: Exception) -> None:
        for pend in list(self._pending.values()):
            if not pend.future.done():
                pend.future.set_exception(exc)
        self._pending.clear()
        self._dropped.clear()

    def _on_error(self, msg: str, attempt: bool = False, reason: str | None = None,
                  detail: str | None = None) -> None:
        """Record a port failure once per distinct reason per disconnected episode.

        `attempt` marks a failed (re)connect attempt, which is what repeats: those are
        counted so the eventual connect row can say how many there were. The latch clears
        in _on_connect, so every episode reports its reason again.

        `reason` is the machine-readable form for status(). Unlike the sys row it is not
        latched: the next attempt's reason replaces it, so a link that dropped and is now
        unplugged reads `no_device` within one retry interval. A held port keeps `manual`,
        which a callback still in flight when hold() ran would otherwise overwrite.
        `detail` is the failure's own text and is replaced with it.
        """
        if reason is not None and not self.held:
            self.disconnect_reason = reason
            self.disconnect_detail = detail
        if attempt:
            self._open_failures += 1
        if msg in self._err_seen or len(self._err_seen) >= MAX_ERR_NOTICES:
            self._err_suppressed += 1
            log.debug(
                "port %s: %s (repeat %d, not recorded)", self.alias, msg, self._err_suppressed
            )
            return
        self._err_seen.add(msg)
        self._spawn_link_row(f"port {self.alias}: {msg}")

    def _on_bytes(self, ts: float, data: bytes) -> None:
        self.rx_bytes += len(data)
        self.last_rx_ts, self._last_rx_at = ts, time.monotonic()
        late = time.time() - ts > RX_STALL_LAG_S
        end = data.rfind(b"\n")
        self._rx_open = self._rx_open + len(data) if end < 0 else len(data) - end - 1
        if self._rx_discarding is not None:
            # The rest of a line whose head the cap dropped: counted then, never stored.
            self.discarded_at = time.monotonic()
            self._rx_discarding = replace(
                self._rx_discarding, last_ts=time.time(), last_id=self._newest_line())
            end = data.find(b"\n")
            if end < 0:
                return
            self._end_discard()
            data = data[end + 1:]
        buf = self._rx_bytes
        buf.extend(data)
        if b"\n" not in buf:
            if len(buf) > RX_SAFETY_CAP:
                # Oversized partial line with no terminator: drop it, but record the loss.
                dropped = len(buf)
                buf.clear()
                self._discard_announced = not self._unterminated.triggered
                # Latched like the !can decode notice: a target emitting continuous
                # unterminated garbage would otherwise write a sys row per line. The latch
                # clears as soon as a complete line arrives, so each episode reports once.
                self._lose(1, (
                    f"{RX_DROPPED.format(port=self.alias)}an unterminated line after {dropped} "
                    f"bytes, over the {RX_SAFETY_CAP} byte cap; discarding to its end"
                ), self._unterminated)
                now, at = time.time(), self._newest_line()
                self._rx_discarding = _Loss(0, now, now, at, at)
            return
        self._unterminated.clear()
        # Split the whole burst in one pass and keep only the trailing partial line.
        # Cutting one line off the front at a time is quadratic in the burst size (every
        # cut memmoves the rest of the buffer), which became the largest per-line cost
        # once the reader started delivering multi-kilobyte bursts.
        parts = buf.split(b"\n")
        buf[:] = parts.pop()   # whatever follows the last LF is the next line's prefix
        queue = self._rx_lines
        oversized = 0
        replaced = 0
        for raw in parts:
            # The cap applies to a terminated line too. It used to bound only the partial
            # buffer, so a line that did arrive with its LF was stored whole however long
            # it was (up to a drain's worth past the cap), while the unterminated form of
            # the same garbage was dropped and counted. SPEC 2.1 caps a line at 255 bytes;
            # RX_SAFETY_CAP is the generous host-side bound on top of that.
            if len(raw) > RX_SAFETY_CAP:
                oversized += 1
                continue
            if not raw.isascii():
                replaced += 1
            # One CR only (SPEC 2.1); any other is content, which the store folds.
            queue.append((ts, raw.decode("ascii", "replace").removesuffix("\r")))
            self._rx_in += 1
        if replaced:
            self.rx_replaced += replaced
            if self._opens_episode("0x7F"):
                self._spawn_sys(
                    f"port {self.alias}: received bytes above 0x7F, stored as U+FFFD and "
                    f"counted in rx_replaced; a baud mismatch looks like this")
        if oversized:
            # Latched per episode like the unterminated case beside it; the latch clears
            # on the first burst that carries no oversized line.
            self._lose(oversized, (
                f"{RX_DROPPED.format(port=self.alias)}{oversized} received "
                f"line{'s' if oversized != 1 else ''} longer than the "
                f"{RX_SAFETY_CAP} byte cap"
            ), self._oversized)
        else:
            self._oversized.clear()
        if late and self._keeping_up:
            self._stall_bound = min(
                max(self._stall_bound, RX_QUEUE_MAX) + len(parts) - oversized, RX_STALL_MAX)
        excess = len(queue) - max(self._stall_bound, RX_QUEUE_MAX)
        if excess > 0:
            # Storage cannot keep up: shed the oldest lines, keep the newest, and record
            # the loss once per overflow episode (plus a running counter).
            self._shed(excess)
            self._rx_out += excess
            self._shed_in_pass = True
            # With its count, like every loss row: the later rows have only what came after.
            self._lose(excess, f"{RX_OVERFLOW.format(port=self.alias)}, dropping the oldest "
                               f"{excess} line{'s' if excess != 1 else ''}",
                       self._queue_overflow)
        if not self._rx_wake.is_set():
            self._rx_wake.set()
        self._store.rx_waiting = True   # a commit hold running now is collecting these

    def _shed(self, n: int) -> None:
        """Drop the `n` oldest queued lines; the caller counts them."""
        gone = self._rx_in - len(self._rx_lines)
        for mark in self._marks:
            mark.dropped += min(n, max(0, mark.behind - gone))
        for _ in range(n):
            self._rx_lines.popleft()

    def mark_rx(self) -> RxMark:
        """Mark this moment: lines received later get an id above the mark's `cut`."""
        mark = RxMark(self, self._rx_in, self.rx_dropped + self.ledger.late - self._burst_lost)
        if self._rx_out == self._rx_in:
            if self.ledger.owed:
                mark.owe(self.ledger.owed, self._newest_line())
            else:
                mark.cut = self._newest_line()
        else:
            self._marks.append(mark)
        return mark

    def held_rx(self) -> tuple[int, float, float] | None:
        """How many lines received are not stored yet, and when the first and last came."""
        queued = self._rx_lines
        burst = self._rx_in - self._rx_out - len(queued) \
            - sum(f is None or f.done() for f in self._burst)
        if burst <= 0 and not queued:
            return None
        return (max(burst, 0) + len(queued),
                self._burst_ts[0] if burst > 0 else queued[0][0],
                queued[-1][0] if queued else self._burst_ts[1])

    def _reach_marks(self, first: int, before: int) -> None:
        """Settle the marks inside the burst just finished. `first` lines had left the queue
        ahead of it, and `before` was the newest stored line then.

        No line behind the burst is with the store yet, so a mark at its end or past it can
        take the newest line; one inside it takes the last row ahead of it."""
        if not self._marks:
            return
        ids = [f.result()["id"] if f is not None and f.done() and not f.cancelled()
               and f.exception() is None else None for f in self._burst]
        for mark in self._marks:
            ahead = ids[:max(0, mark.behind - first)]
            mark.dropped += ahead.count(None)
            if mark.behind <= self._rx_out:
                mark.cut = max([before, *(i for i in ahead if i is not None)]) \
                    if mark.behind < first + len(ids) else self._newest_line()
        self._marks = [mark for mark in self._marks if mark.cut is None]

    async def _consume(self) -> None:
        while self._rx_lines or not self._last_burst:
            if self._rx_lines:
                await self._consume_burst()
            else:
                self._rx_wake.clear()
                await self._rx_wake.wait()

    async def _consume_burst(self) -> None:
        """Take the whole burst that is already queued, not one line at a time: the store can
        then commit it as a single batch (see _store_rx_batch)."""
        while self._link_row_sent:      # its task queues it ahead of the lines that follow
            self._link_row_sent = False
            await asyncio.sleep(0)
        queue = self._rx_lines
        # Which received line the batch starts at, counted as `_rx_in` is.
        self._batch_first = self._rx_in - len(queue) + 1
        first, before = self._rx_in - len(queue), self._newest_line()
        self._burst, self._burst_lost = [], 0
        self._shed_in_pass = False
        self._keeping_up = (len(queue) <= RX_QUEUE_MAX
                            or time.time() - queue[0][0] < RX_STALL_BEHIND_S)
        take = min(len(queue), RX_BATCH_MAX)
        ends = next((h.behind for h in self._holes if h.is_link), None)
        if ends is not None:        # not past the lines a link row waits for
            take = min(take, max(1, ends - first))
        batch = [queue.popleft() for _ in range(take)]
        self._burst_ts = (batch[0][0], batch[-1][0])
        if self._queue_overflow.triggered and len(queue) < RX_QUEUE_MAX // 2:
            self._queue_overflow.clear()   # drained: re-arm the overflow sys row
        try:
            await self._store_rx_batch(batch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The lines are lost to storage; say so instead of dropping them silently.
            log.warning("port %s: failed to store rx lines: %s", self.alias, exc)
        self._rx_out += len(batch)
        self._stall_bound = min(self._stall_bound - len(batch) // RX_STALL_DECAY,
                                len(queue) + RX_QUEUE_MAX)
        self._reach_marks(first, before)
        self._burst, self._burst_lost = [], 0
        self._record_losses(draining=True)
        self._fail_dropped()

    # -- line storage + response matching ---------------------------------------------

    async def _store_rx_batch(self, batch: list[tuple[float, str]]) -> None:
        """Classify, decode and store one burst of received lines. Lines past RX_BATCH_POINTS
        plot points are put back on the queue and removed from `batch`.

        Every line is queued with the store before the first await, so the writer drains
        the burst as one batch and spends a single commit on it. Awaiting each line's row
        before queueing the next (the obvious shape) defeats that: it costs one commit and
        one event-loop wakeup per line.

        One bad line costs that line and nothing else. The submit half used to be a list
        comprehension, so a single line that raised abandoned the rest of the burst - up to
        RX_BATCH_MAX lines discarded with no drop counted, only a log warning. A malformed
        line is exactly what a misbehaving target emits, so the resilience belongs here and
        not only in the parsers.
        """
        prepared: list[_RxPrep] = []
        points = 0
        first, self._batch_first = self._batch_first, None   # set by _consume_burst only
        for i, (ts, line) in enumerate(batch):
            try:
                prepared.append(await self._submit_rx_line(ts, line))
                self._burst.append(prepared[-1].future)
            except asyncio.CancelledError:
                # stop() cancels on store backpressure: what the store never took goes
                # back to the queue, where stop() counts the lines it strands.
                self._rx_lines.extendleft(reversed(batch[i:]))
                self._abandon(prepared)
                raise
            except Exception as exc:
                self._burst.append(None)
                self._drop_rx_line(exc)
                continue
            points += prepared[-1].points
            if first is not None:
                prepared[-1].index = first + i
            self._note_answer(prepared[-1])
            if points >= RX_BATCH_POINTS and i + 1 < len(batch) and not self._shed_in_pass:
                # Wide samples: the rest waits for the next pass, so one commit's stall on
                # the loop is bounded by points as well as lines. `batch` is the caller's
                # count of what this pass took. Not once the queue shed behind this pass:
                # lines put back would be older than ones `_rx_out` already counts, and
                # everything placed by it (a mark, a loss row) would come too early.
                self._rx_lines.extendleft(reversed(batch[i + 1:]))
                del batch[i + 1:]
                break
        # Lines still queued behind this batch are a backlog the store cannot see: a commit
        # held for more rows while they wait capped each port at one batch per hold.
        # Nor is a commit worth holding for a link that went down.
        with (self._store.no_hold() if self._rx_lines or any(h.is_link for h in self._holes)
              else contextlib.nullcontext()):
            for i, prep in enumerate(prepared):
                try:
                    await self._settle_rx_line(prep)
                except asyncio.CancelledError:
                    self._abandon(prepared[i:])
                    raise
                except Exception as exc:
                    self._drop_rx_line(exc, prep.after)

    def _abandon(self, preps: list[_RxPrep]) -> None:
        """stop() gave up waiting for lines the store still has. One it refuses from here on
        is counted on the alias, whose next attachment writes the row."""
        ledger = self.ledger

        def refused(fut: asyncio.Future) -> None:
            ledger.owed.discard(fut)
            if fut.cancelled() or fut.exception() is None:
                return
            now, at = time.time(), self._newest_line()
            ledger.late += 1
            ledger.add(_Loss(1, now, now, at, at))

        for prep in preps:
            ledger.owed.add(prep.future)
            prep.future.add_done_callback(refused)

    def _drop_rx_line(self, exc: Exception, after: int | None = None) -> None:
        """Account for one received line that could not be classified or stored.

        Counted with the other rx drops (so `/status` and `mcu ports` show it). No sys row
        now: the store that refused the line would refuse the row, so the episode is
        recorded when a line stores again (`_close_unstorable`) or at stop. Logged once,
        then at close. `after`: the newest stored line when it was queued, which a refused
        commit can be well past.
        """
        self.rx_dropped += 1
        self._burst_lost += 1
        if self._unstorable is None:
            log.warning("port %s: dropping unstorable rx line: %s", self.alias, exc)
        now, at = time.time(), self._newest_line()
        loss = _Loss(1, now, now, at if after is None else after, at)
        self._unstorable = loss if self._unstorable is None else self._unstorable + loss
        self._unstorable_why = str(exc) or type(exc).__name__

    def _close_unstorable(self, stopping: bool = False) -> None:
        """Write the one row for the drop episode that just ended (a line stored, or stop)."""
        loss, self._unstorable = self._unstorable, None
        assert loss is not None
        text = (f"port {self.alias}: {loss.n} rx line{'s' if loss.n != 1 else ''}"
                f"{RX_UNSTORABLE}{loss.times()}{loss.where()}: {self._unstorable_why}")
        # At stop the row goes through a store that may still be refusing: the log line is
        # the record that cannot be lost, so it carries the whole text.
        log.warning(text)
        self._spawn_loss(text, loss, stopping)

    async def _submit_rx_line(self, ts: float, line: str) -> _RxPrep:
        """Classify and decode one received line, and queue its write (no await of the row)."""
        # Decode the text that is stored: the store folds CR and LF to a space, and a decoder
        # that saw the unfolded line read a different token stream than a replay does.
        line = fold_breaks(line)
        cls = p.classify(line)
        seq: int | None = None
        can: dict[str, Any] | None = None
        plot: list[p.PlotPoint] | None = None
        fresh: frozenset[str] = frozenset()
        resp: p.Response | None = None
        if cls is p.LineClass.RESPONSE:
            chan = "resp"
            # Pull the seq token out first, independent of full response validation: a
            # malformed-but-seq-bearing response (e.g. "<12 GARBAGE") must still pop its
            # pending entry so the caller resolves immediately (as an err) instead of
            # waiting out the whole timeout while holding the cmd lock.
            seq = _response_seq(line)
            with contextlib.suppress(p.ProtocolError):
                resp = p.parse_response(line)
                self.answered = True
        elif cls is p.LineClass.EVENT:
            chan = "event"
            # Dispatch on the whole first token, not a prefix: `startswith("!can")` also
            # matched a future `!candy on` and pushed it into the CAN decoder, which then
            # logged a spurious "!can decode failure" sys row for a line that was simply
            # not a CAN event. Same for `!p` against `!power`.
            # Split once here (the reader already stripped the terminator); every decoder
            # below takes the tokens rather than re-splitting the line. U+0020 only
            # (SPEC 2.1): a tab or 0x1F is part of its token, as the firmware reads it.
            parts = p.split_tokens(line)
            tag = parts[0]
            if p.parse_can_family(tag, "!can") is not None:   # `!can`, `!can1`..`!can9`
                can = self._decode_can(parts)
                if can is not None:
                    self._note_tick(tag, can["tick_ms"], ts)
            elif tag in ("!p", "!pd", "!ps"):
                # A sample with no known def, or a width mismatch, yields None and is
                # stored as a plain event (SPEC 2.5).
                try:
                    plot = self.plot_decoder.decode_points(parts)
                except p.ProtocolError as exc:
                    self._plot_undecodable(tag, exc)
                if plot:
                    sid = plot[0][1]
                    self._note_tick(tag if sid is None else f"{tag} {sid}", plot[0][0], ts)
                    fresh = frozenset(pt[2] for pt in plot) - self.plot_names
                    if len(self.plot_names) + len(fresh) > p.ADHOC_NAMES_MAX:
                        # The whole line: a part-plotted sample would misalign its channels.
                        # Chan debug, so a client re-decoding stored rows (the web UI, which
                        # plots only chan event) does not chart a line the daemon refused.
                        plot, fresh, chan = None, frozenset(), "debug"
                        self.plot_name_refused += 1
                        # Never cleared: no slot frees within the run, so once per attachment.
                        self._name_overflow.report(lambda: self._spawn_sys(
                            f"port {self.alias}: more than {p.ADHOC_NAMES_MAX} distinct plot "
                            f"names (!p, !pd, !ps); lines with a new name are stored on chan "
                            f"debug, not plotted (counted in plot_name_refused)"
                        ))
                if plot and self._pj is not None:
                    self._pj.send(self.alias, ts, plot)   # fire-and-forget (SPEC 3.7)
            elif tag == "!m" and (marker := p.parse_marker(line)) is not None:
                if marker.tick_ms is not None:
                    self._note_tick(tag, marker.tick_ms, ts)
                # A firmware marker files under chan "marker", so it lands in the same
                # filter and the same full-width divider as `mcu mark` and the session
                # boundaries. An unparseable one stays a generic event, as with !can.
                chan = "marker"
        else:
            chan = "debug"
        self.lines_rx += 1
        kw = dict(ts=ts, port=self.alias, dir="rx", chan=chan, seq=seq, raw=line, can=can,
                  plot=plot)
        after = self._newest_line()
        try:
            fut = self._store.submit_line_nowait(**kw)   # no await on the common path
        except asyncio.QueueFull:
            fut = await self._store.submit_line(**kw)    # backpressure: wait for room
        except StoreError as exc:
            if cls is not p.LineClass.RESPONSE:
                raise
            # A stopped capture: settled as any refused line is, after it has answered.
            fut = self._refused(exc)
        self.plot_names |= fresh   # only once queued, so a refused submit spends no slot
        return _RxPrep(fut, cls, seq, resp, fresh, after, len(plot or ()), ts)

    async def _settle_rx_line(self, prep: _RxPrep) -> dict[str, Any]:
        """Await a submitted line's stored row and hand it to any command waiting on it."""
        try:
            # Shielded where it suspends: a cancelled wait must leave the store's future to
            # say what became of the line (see _abandon).
            fut = prep.future
            row = await (fut if fut.done() else asyncio.shield(fut))
        except Exception as exc:
            self.plot_names -= prep.names   # no row behind them
            pend = self._answered(prep)
            if pend is not None:    # the board did answer, though no row says so
                pend.future.set_result((prep.resp, self._unstored(prep, exc)))
            raise
        if self._unstorable is not None and not self._stop.is_set():
            self._close_unstorable()   # a line stored cleanly: the drop episode is over
        pend = self._answered(prep)
        if pend is not None:
            pend.future.set_result((prep.resp, row))
        return row

    def _answered(self, prep: _RxPrep) -> _Pending | None:
        """The waiting command a response line answers, taken off the pending table.

        Not one written after the line arrived: seqs repeat, and firmware that numbers its
        answers wrongly would otherwise answer the next command with the last one's data.
        """
        if prep.cls is not p.LineClass.RESPONSE or prep.seq is None:
            return None
        pend = self._pending.get(prep.seq)
        if pend is None:
            return None
        if prep.index is not None and prep.index <= pend.behind:
            # By count, not by time: a line's stamp is its burst's first byte, which can
            # precede a command the same burst answers.
            log.warning("port %s: a <%d response was received before >%d was sent; not taken "
                        "as its answer", self.alias, prep.seq, prep.seq)
            return None
        del self._pending[prep.seq]
        return None if pend.future.done() else pend

    def _note_answer(self, prep: _RxPrep) -> None:
        """Remember a response with the command it answers until its row is stored, which a
        write lock can keep past the command's deadline."""
        pend = self._pending.get(prep.seq) if prep.cls is p.LineClass.RESPONSE \
            and prep.seq is not None else None
        if pend is not None and (prep.index is None or prep.index > pend.behind):
            pend.answer = prep

    def _unstored(self, prep: _RxPrep, exc: BaseException | None = None) -> dict[str, Any]:
        """In place of the row of a response that has none (yet)."""
        return {"id": None, "ts": prep.ts, "not_recorded": self._not_recorded(exc)}

    async def _store_rx_line(self, ts: float, line: str) -> dict[str, Any]:
        """Store one received line: the single-line form of the batch path above."""
        return await self._settle_rx_line(await self._submit_rx_line(ts, line))

    def _note_tick(self, kind: str, tick: int, ts: float) -> None:
        """Count a restart of the target seen in its own clock, and say so in a sys row."""
        prev = self.ticks.get(kind)
        self.ticks[kind] = (tick, ts)
        if prev is None or not tick_went_back(prev[0], tick, ts - prev[1]):
            return
        # One restart, one count: every other line type starts again from its next line.
        self.ticks = {kind: (tick, ts)}
        self.resets += 1
        self._resets_unsaid += 1
        self._reset_text = f"{prev[0]} -> {tick}"
        wait = self._reset_row_at + RESET_ROW_GAP_S - time.monotonic()
        if wait <= 0:
            self._say_resets()
        elif self._reset_timer is None:
            self._reset_timer = self._loop.call_later(wait, self._say_resets)

    def _say_resets(self, stopping: bool = False) -> None:
        """One sys row for the resets counted since the last one, so the rows add up."""
        if self._stop.is_set() and not stopping:
            return      # _spawn_sys would refuse the row: stop() writes it
        if self._reset_timer is not None:
            self._reset_timer.cancel()
            self._reset_timer = None
        n, self._resets_unsaid = self._resets_unsaid, 0
        if not n:
            return
        self._reset_row_at = time.monotonic()
        more = RESET_MORE.format(n=n - 1) if n > 1 else ""
        entry: tuple[int, list[asyncio.Future]] = (n, [])
        task = self._spawn_sys(f"{RESET_ROW.format(port=self.alias)}{self._reset_text} "
                               f"(target reset?){more}", stopping, entry[1])
        if task is not None:
            self._reset_rows.append(entry)
            task.add_done_callback(lambda _task: self._reset_rows.remove(entry))

    @property
    def resets_pending(self) -> int:
        """Resets counted and in no stored row yet.

        Read off the write itself, which the commit resolves, and not off the task awaiting
        it, which runs later: in between, a window opening would have the row in what it reads
        and the same reset in what it still counts.
        """
        return self._resets_unsaid + sum(
            n for n, write in self._reset_rows if not (write and write[0].done()))

    def _decode_can(self, parts: list[str]) -> dict[str, Any] | None:
        try:
            frame = p.decode_can_event_tokens(parts)
        except p.ProtocolError as exc:
            self.can_undecodable += 1
            if self._opens_episode("!can"):
                self._spawn_sys(f"port {self.alias}: !can decode failure: {exc}")
            return None
        return {
            "tick_ms": frame.tick_ms,
            "bus": frame.bus,
            "can_id": frame.can_id,
            "ext": frame.ext,
            "rtr": frame.rtr,
            "dlc": frame.dlc,
            "data": bytes(frame.data),
        }

    def _plot_undecodable(self, tag: str, exc: p.ProtocolError) -> None:
        """Count a plot line that is not plotted; one sys row per episode and line type."""
        now = time.monotonic()
        if isinstance(exc, p.PlotUndefined) and now - self._connected_at < PLOT_DEF_GRACE_S:
            return
        self.plot_undecodable += 1
        if self._opens_episode(tag):
            self._spawn_sys(f"port {self.alias}: {tag} not plotted: {exc}")

    def _opens_episode(self, kind: str) -> bool:
        """Note an undecodable line of `kind`; whether it gets the sys row of a new episode.
        Every one is counted by its caller, so the rows need not add up."""
        now = time.monotonic()
        last = self._plot_bad_at.get(kind)
        self._plot_bad_at[kind] = now
        return last is None or now - last >= PLOT_BAD_QUIET_S

    async def prime_plot_defs(self) -> None:
        """Rebuild the typed-stream def cache from this port's recently stored `!pd` lines.

        Lets a restarted daemon decode `!ps` samples immediately instead of waiting up to
        5 s for the firmware's next `!pd` rebroadcast (SPEC 9.2). Not a `match` query: those
        share a few workers with the users' searches, and an attach would wait behind them.

        A capture can hold few or no `!pd` rows, so the id floor is what makes the scan
        O(lookback) instead of O(history).
        """
        await learn_stored_plot_defs(self._store, self.alias, self.plot_decoder)

    async def _store_sys(self, text: str, write: list[asyncio.Future] | None = None,
                         ts: float | None = None) -> bool:
        """Store one sys row; False when the store refused it."""
        line = {"ts": time.time() if ts is None else ts, "port": self.alias, "dir": "-",
                "chan": "sys", "seq": None, "raw": text}
        try:
            if write is None:
                await self._store.add_line(**line)
            else:
                # Its own future, not write[0]: stop() can cancel this wait, and that would
                # cancel the wait of an earlier row of the same disconnect with it.
                fut = await self._store.submit_line(**line)
                write.append(fut)
                self._store.hurry()
                await fut
        except StoreError as exc:
            # Nothing retrieves this task (see _spawn_sys), so a raise here reaches the user
            # only as asyncio's "Task exception was never retrieved" traceback. A store that
            # has stopped refusing a sys row is expected shutdown noise, not a fault.
            log.debug("port %s: sys row dropped: %s", self.alias, exc)
            return False
        return True

    # -- transmit ---------------------------------------------------------------------

    def _close_link_locked(self, link: Link) -> None:
        """Close a handle under the write lock. Runs on a worker thread, never the loop.

        Clears self._link under the same lock: leaving it set after the handle is gone
        made _write_bytes report "write failed: ..." for a port that is simply not
        connected, until the outlived reader's own finally got round to nulling it. That
        finally sets it to None again, which is what it does on every normal exit too.

        A closed link also ends the write streak (SPEC 3.4), here under the lock rather than
        in _on_disconnect, so a write that failed before the close cannot store its streak
        after the reset.
        """
        with self._write_lock:
            self._link = None
            prev = self._write_health
            self._write_health = _WriteHealth(0, prev.last_error, prev.last_ts, None)
            with contextlib.suppress(Exception):
                link.close()

    def _write_bytes(self, data: bytes) -> float:
        # Returns the wall-clock time the write began, taken under the lock, so a write
        # that queued (for the pool or behind another write) is stamped when it went out.
        #
        # Blocking: pyserial's write waits out flow control up to WRITE_TIMEOUT, so both
        # callers reach it through _write_pool rather than freezing the loop for 2 s
        # when the target deasserts. Ordering is unaffected: one whole line is written
        # under _write_lock, and send_command's own _cmd_lock still serializes commands.
        #
        # The reader thread can close and null out the serial object concurrently, so the
        # write may hit a closed/broken handle. Translate that into PortError so send_command's
        # cleanup runs (pops the pending seq) and the endpoint returns an envelope, not a 500.
        #
        # Re-read _link *inside* the lock: the reader's close takes the same lock, so
        # holding it is what guarantees the handle cannot be closed underneath a write
        # already in flight. On Windows the port is opened FILE_FLAG_OVERLAPPED and
        # write() blocks in GetOverlappedResult for up to WRITE_TIMEOUT, while close()
        # frees the OVERLAPPED buffer before clearing is_open - so a lock-free close
        # let the kernel complete into freed memory.
        #
        # Known residual, deliberately not fixed: the *read* side has the same hazard.
        # stop() can close the handle from a _join_pool thread (when the reader outlives
        # its join deadline) while the reader is blocked in ser.read(), which does not hold
        # this lock. Holding it across a read is not an option - it would block every
        # write for a whole READ_TIMEOUT - and the alternative to closing is leaking an
        # exclusive COM handle, which breaks the next attach for good. Reviewed and
        # accepted as the lesser evil; do not re-litigate without a third option.
        #
        # The health read-modify-write is under the lock too: /cmd and /send hold different
        # asyncio locks, so two failing writes can run in two worker threads, and the
        # locked close (_close_link_locked) ends the streak between two writes, never
        # inside one.
        with self._write_lock:
            try:
                link = self._link
                if link is None:
                    raise PortError(f"port {self.alias} is not connected")
                sent = time.time()
                link.write(data)
            except (serial.SerialException, OSError) as exc:
                prev = self._write_health
                now = time.time()
                health = _WriteHealth(
                    failures=prev.failures + 1, last_error=str(exc), last_ts=now,
                    since=prev.since if prev.failures else now,
                )
                self._write_health = health
                streak = ""
                if health.failures > 1:
                    streak = (f" ({health.failures} consecutive write failures since "
                              f"{hms(health.since)})")
                raise PortError(f"port {self.alias} write failed: {exc}{streak}") from exc
            else:
                prev = self._write_health
                if prev.failures:
                    # Keep the last error on record; only the streak ends.
                    self._write_health = _WriteHealth(0, prev.last_error, prev.last_ts, None)
                return sent

    @staticmethod
    def _encode_wire(body: str, eol: str = p.DEFAULT_EOL) -> bytes:
        """Validate and encode one outgoing line body, appending the `eol` terminator.

        Rejects embedded newlines (which would silently become multiple wire lines
        logged as one row) and non-ASCII text (SPEC 2.1: 7-bit ASCII), instead of
        mangling either silently. Every other control character passes, since it is
        7-bit ASCII: with eol "none" that is the point, and how a bare Ctrl-C is sent.
        """
        if "\n" in body or "\r" in body:
            raise PortError("line must not contain embedded newlines")
        if p.is_oversized(body):
            raise PortError(f"line exceeds {p.MAX_LINE_BYTES}-byte limit")
        end = p.EOL_BYTES.get(eol)
        if end is None:
            # Every caller validates first (Literal on the API, a Click choice on the CLI),
            # so reaching this is a bug rather than user input; refuse rather than default.
            raise PortError(f"unknown line ending: {eol!r}")
        # Deliberately NO token cap here: SPEC 2.3's 12-token rule is a command-line rule,
        # enforced by format_command on the /cmd path. /send is the escape hatch for
        # non-monitor firmware (SPEC 3.4) and must pass any line the wire itself allows.
        try:
            return body.encode("ascii") + end
        except UnicodeEncodeError as exc:
            raise PortError("line must be 7-bit ASCII") from exc

    async def send_raw(
        self, line: str, eol: str | None = None, *, log: bool = True
    ) -> dict[str, Any] | None:
        """Write one raw line, logged as chan cmd, seq null (SPEC /send).

        `eol` overrides the port's configured line ending for this write only; None takes
        the port default. The stored row keeps the body without the terminator either way.
        Where the capture cannot take the row, the one returned has `id` None and
        `not_recorded`, the reason: the line did go out, and an error would have it sent again.
        `log=False` writes without storing a row, and returns None.
        """
        # No stripping, unlike /cmd (format_command strips a command's surrounding
        # whitespace, CR and LF included, since its tokens carry none): /send is verbatim,
        # so a trailing CR or LF is refused rather than becoming a different write.
        body = line
        payload = self._encode_wire(body, eol or self.eol)
        # One raw write at a time per port. Without it, N concurrent POST /send against a
        # target that has deasserted flow control park N pool workers inside
        # _write_bytes for WRITE_TIMEOUT each. Not _cmd_lock: that one is held across a
        # command's whole round trip, so sharing it would make a raw send wait out an
        # unrelated command's response timeout.
        async with self._raw_lock:
            sent = await self._loop.run_in_executor(_write_pool, self._write_bytes, payload)
        self.lines_tx += 1
        if not log:
            return None
        row = self._record_tx(sent, None, body)
        await asyncio.wait({row}, timeout=TX_ROW_WAIT_S)
        if why := self._tx_unrecorded(row):
            return {"id": None, "not_recorded": why}
        return row.result()

    async def send_repeat(
        self, line: str, eol: str | None, row: asyncio.Future | None
    ) -> asyncio.Future | None:
        """One write of /wait's `repeat_ms`, and the future of the row that records them.

        Only one write is stored, the first or, where the capture refused that row, the next:
        20 writes a second for 30 s would bury the capture. It is never waited for, or a
        locked capture would end the repeats a bootloader's window needs.
        """
        payload = self._encode_wire(line, eol or self.eol)
        async with self._raw_lock:
            sent = await self._loop.run_in_executor(_write_pool, self._write_bytes, payload)
        self.lines_tx += 1
        if row is None or (row.done() and self._tx_unrecorded(row)):
            row = self._record_tx(sent, None, line)
        return row

    def _record_tx(self, ts: float, seq: int | None, raw: str) -> asyncio.Future:
        """Queue the row of a line just written, ahead of any answer's; its future."""
        kw = dict(ts=ts, port=self.alias, dir="tx", chan="cmd", seq=seq, raw=raw)
        fut: asyncio.Future
        try:
            fut = self._store.submit_line_nowait(**kw)
            self._store.hurry()
        except asyncio.QueueFull:
            fut = asyncio.ensure_future(self._store.add_line(**kw))
        except StoreError as exc:
            fut = self._refused(exc)
        # Read by nobody when the send was cancelled meanwhile.
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        return fut

    def _refused(self, exc: StoreError) -> asyncio.Future:
        fut = self._loop.create_future()
        fut.set_exception(exc)
        fut.exception()
        return fut

    def _not_recorded(self, exc: BaseException | None) -> str:
        """Why a row is missing: `exc` that refused it, or what holds it up."""
        if exc is not None:
            return self._store.capture_error or str(exc) or type(exc).__name__
        return self._store.lock_text() or "the capture is not storing lines at the moment"

    def _tx_unrecorded(self, row: asyncio.Future) -> str | None:
        """Why the line sent is not in the capture; None when it is."""
        if not row.done():
            return self._not_recorded(None)
        exc = asyncio.CancelledError() if row.cancelled() else row.exception()
        return None if exc is None else self._not_recorded(exc)

    def _break_locked(self, seconds: float) -> None:
        # The same discipline as _write_bytes, and for the same reason: send_break holds the
        # line low for `seconds` inside the driver, so a close racing it would free the
        # handle underneath a call already in flight. Re-read _link inside the lock.
        try:
            with self._write_lock:
                link = self._link
                if link is None:
                    raise PortError(f"port {self.alias} is not connected")
                if not link.send_break(seconds):
                    raise PortError(f"port {self.alias} transport cannot send a break")
        except _BREAK_ERRORS as exc:
            raise PortError(f"port {self.alias} break failed: {exc}") from exc

    async def send_break(self, ms: int) -> None:
        """Hold the TX line in break for `ms` milliseconds (SPEC /break).

        Off the loop and under _raw_lock, so a break neither freezes the daemon for its
        whole duration nor interleaves with a raw send on the same port.
        """
        async with self._raw_lock:
            await self._loop.run_in_executor(_write_pool, self._break_locked, ms / 1000)
        row = self._spawn_sys(f"port {self.alias}: break {ms} ms")
        if row is not None:
            await asyncio.wait({row}, timeout=TX_ROW_WAIT_S)

    async def send_command(
        self, cmd_text: str, timeout_ms: int, eol: str | None = None,
        locked: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Assign a seq, send, and await the matching response or timeout (SPEC /cmd).

        `eol` overrides the port's line ending for this command only; None is the default.
        One command is in flight per port. This one waits its turn for CMD_LOCK_WAIT_S at
        most and is then refused unsent; `locked` is called once it has the turn, which is
        when a caller's own window should start.
        """
        try:
            await asyncio.wait_for(self._cmd_lock.acquire(), CMD_LOCK_WAIT_S)
        except asyncio.TimeoutError:  # not builtin TimeoutError on 3.10
            raise PortError(
                f"port {self.alias} is busy with another command; nothing was sent") from None
        try:
            if locked is not None:
                locked()
            # The response is one of the port's own lines, and the writer cannot tell: no
            # commit is held for more rows while a command waits for it.
            with self._store.no_hold():
                return await self._round_trip(cmd_text, timeout_ms, eol)
        finally:
            self._cmd_lock.release()

    async def _round_trip(self, cmd_text: str, timeout_ms: int, eol: str | None) -> dict[str, Any]:
        """send_command, with the command lock held."""
        self._seq = p.next_seq(self._seq)
        seq = self._seq
        try:
            line = p.format_command(seq, cmd_text)
        except p.ProtocolError as exc:
            # Everything else that rejects an outgoing line raises PortError, which the
            # handlers map to 400 (see _encode_wire on the next line, and _write_bytes).
            # format_command was the one validation on this path still raising
            # ProtocolError, so an empty `cmd` reached FastAPI unmapped: the caller got a
            # 500 for its own bad input, and the daemon log got a traceback for a routine
            # typo - the log a real bug needs, spent on a rejected empty string.
            raise PortError(str(exc)) from exc
        # validates length, newlines, ASCII
        payload = self._encode_wire(line, eol or self.eol)
        fut: asyncio.Future = self._loop.create_future()
        # Registered before the write, since the response can land before the write
        # returns; sent_ts is replaced by when the write actually began.
        lines_before, bytes_before = self._rx_in, self.rx_bytes
        pend = _Pending(seq, fut, time.time(), lines_before)
        self._pending[seq] = pend
        try:
            pend.sent_ts = await self._loop.run_in_executor(
                _write_pool, self._write_bytes, payload
            )
        except BaseException:
            # BaseException, not PortError: the pool made this a cancellation point,
            # and a CancelledError here (client disconnect mid-write) must not leak
            # the entry it registered above.
            self._pending.pop(seq, None)
            _discard_pending_future(fut)
            raise
        self.lines_tx += 1
        tx_row = self._record_tx(pend.sent_ts, seq, line)
        try:
            resp, row = await asyncio.wait_for(fut, timeout=timeout_ms / 1000.0)
        except asyncio.TimeoutError:  # not builtin TimeoutError on 3.10
            # Mark the seq dead: a late response will be logged but not delivered.
            self._pending.pop(seq, None)
            _discard_pending_future(fut)
            if pend.answer is None:
                return await self._no_answer(pend, tx_row, lines_before, bytes_before)
            resp, row = pend.answer.resp, await self._late_row(pend.answer)
        except BaseException:
            # Same cleanup for the non-timeout exits. CancelledError (client
            # disconnect, uvicorn cancelling the handler, Ctrl-C) is a BaseException
            # and used to escape without popping, leaking one pending entry per
            # cancelled command until the next disconnect cleared them.
            self._pending.pop(seq, None)
            _discard_pending_future(fut)
            raise
        # To the response line's arrival, not to its commit: the figure is the board's.
        latency = max(0.0, row["ts"] - pend.sent_ts) * 1000.0
        result = {"seq": seq, "latency_ms": latency, "line_id": row["id"]}
        if "not_recorded" not in row:   # a loaded writer can commit it just after the answer's
            await self._row_landed(tx_row)
        if why := row.get("not_recorded") or self._tx_unrecorded(tx_row):
            result["not_recorded"] = why
        if resp is None:
            return {
                "status": "err",
                "err_code": p.ERROR_CODES["internal"],
                "err_name": "internal",
                "err_detail": "unparseable response",
                **result,
            }
        if resp.ok:
            return {"status": "ok", "data": resp.data, **result}
        return {
            "status": "err",
            "err_code": resp.err_code,
            "err_name": resp.err_name,
            "err_detail": resp.err_detail,
            **result,
        }

    async def _row_landed(self, row: asyncio.Future) -> None:
        """Give a row in the write queue the time of a commit, unless a lock holds it up."""
        if not row.done() and self._store.lock_text() is None:
            await asyncio.wait({row}, timeout=TX_ROW_WAIT_S)

    async def _late_row(self, answer: _RxPrep) -> dict[str, Any]:
        """The row of an answer received by the deadline and not stored by then."""
        await self._row_landed(answer.future)
        if not answer.future.done():
            return self._unstored(answer)
        exc = asyncio.CancelledError() if answer.future.cancelled() else answer.future.exception()
        return answer.future.result() if exc is None else self._unstored(answer, exc)

    async def _no_answer(
        self, pend: _Pending, tx_row: asyncio.Future, lines_before: int, bytes_before: int
    ) -> dict[str, Any]:
        """_round_trip's answer at the deadline."""
        result = {
            "status": "timeout",
            "seq": pend.seq,
            "latency_ms": (time.time() - pend.sent_ts) * 1000.0,
            "line_id": None,
            # What the port did instead, which tells dead wiring from a wrong baud
            # rate from firmware with no monitor in it.
            "rx_lines": self._rx_in - lines_before,
            "rx_bytes": self.rx_bytes - bytes_before,
            "ever_answered": self.answered,
        }
        await self._row_landed(tx_row)
        held = self._store.lock_text()
        if held and result["rx_lines"] and self._rx_out < self._rx_in:
            # They wait unread behind the ones the capture holds up: one can be the answer.
            raise CaptureHeld(f"the command was sent to the board, but {held}, so its answer "
                              "cannot be read; both are recorded once the lock is released")
        if why := self._tx_unrecorded(tx_row):
            result["not_recorded"] = why
        return result

    def _rx_pending(self, idle: float) -> dict[str, Any] | None:
        """What arrived since the last line ending, once it is more than a line in flight: no
        row holds it, so a prompt or a wrong baud rate would look like silence (SPEC 3.4)."""
        if not self._rx_open or (idle < RX_PENDING_S and self._rx_open <= p.MAX_LINE_BYTES):
            return None
        # Its end, where a prompt is, as a terminal would show it. None when it is not text,
        # which is what a wrong baud rate reads as, and when the cap has dropped it.
        tail = bytes(self._rx_bytes[-RX_PENDING_TEXT:]).decode("ascii", "replace")
        text = _PENDING_CTL.sub("", tail).replace("\t", " ").rstrip("\r ").split("\r")[-1].strip()
        return {"bytes": self._rx_open, "text": text if text and text.isprintable()
                and "\ufffd" not in text else None}

    def status(self) -> dict[str, Any]:
        health = self._write_health   # one load; see __init__
        idle = time.monotonic() - self._last_rx_at
        return {
            "alias": self.alias,
            # A serial_number attach reports the device it landed on once connected, which
            # is the whole question when two similar serials are on the bench; until then
            # there is nothing to report but what was asked for.
            "device": self.device or self.resolved_device or self.serial_number,
            # The binding itself, null for a device attach: `device` alone cannot tell a
            # serial binding from a device that happens to match.
            "serial_number": self.serial_number,
            "baud": self.baud,
            # Line ending this port appends when a request does not name one.
            "eol": self.eol,
            "identify": self.identify,
            "connected": self.connected,
            "held": self.held,
            # Why it is down, null while connected: connecting (no open attempt has
            # resolved yet), manual (held), no_device (the device node or serial number is
            # not on the host), open_failed (present but the open raised), read_error (the
            # link dropped mid-session).
            "disconnect_reason": None if self.connected else self.disconnect_reason,
            # The OS's or pyserial's own words for it, null when there are none.
            "disconnect_detail": None if self.connected else self.disconnect_detail,
            # The port it landed on (a by-id path resolved to its /dev/ttyACM*), and pyserial's
            # description of it; both None until the first connect, kept across a disconnect.
            "resolved_device": self.resolved_device,
            "description": self.description,
            "lines_rx": self.lines_rx,
            "lines_tx": self.lines_tx,
            # Whether a port with no new lines is quiet: bytes read, when the last one came and
            # how long ago (null until this attachment reads one), and text with no line ending.
            "rx_bytes": self.rx_bytes,
            "last_rx_ts": self.last_rx_ts,
            "rx_idle_s": None if self.last_rx_ts is None else round(idle, 1),
            "rx_pending": self._rx_pending(idle),
            # Consecutive failed writes, with the last error and when it happened; a port
            # that receives but cannot send shows here and nowhere else.
            "write_failures": health.failures,
            "last_write_error": health.last_error,
            "last_write_error_ts": health.last_ts,
            "write_failing_since": health.since,
            "target": self.target,
            # Non-zero means capture could not keep up and lines were shed (SPEC 3.2).
            # It is counted either way; surfacing it is what makes the loss visible
            # instead of only landing in a sys row nobody reads.
            "rx_dropped": self.rx_dropped + self.ledger.late,
            "rx_replaced": self.rx_replaced,
            "plot_name_refused": self.plot_name_refused,
            "plot_undecodable": self.plot_undecodable,
            "can_undecodable": self.can_undecodable,
            "resets": self.resets,
        }


class PortManager:
    def __init__(
        self,
        store: Store,
        loop: asyncio.AbstractEventLoop,
        open_link_fn: Callable[[str, int], Link] | None = None,
        pj: pjstream.PlotJugglerStreamer | None = None,
    ) -> None:
        self._store = store
        self._loop = loop
        self._pj = pj
        # How every port this manager builds obtains its transport. `SerialPort` has taken
        # this since the link seam landed, but it stopped here, so nothing above could reach
        # it. `mcuscoped --sim` passes the simulator's; a test passes its own.
        self._open_link_fn = open_link_fn
        self._ports: dict[str, SerialPort] = {}
        # Serialize attach/detach so two concurrent attaches of the same alias cannot both
        # pass the existence check and orphan a reader thread.
        self._lock = asyncio.Lock()
        # Line/drop totals and the command seq survive a detach + reattach of the same
        # alias. Re-attaching builds a fresh SerialPort, so without this a reconnect
        # silently reset the counters to zero - erasing the very record of dropped lines
        # that a flaky link is being reconnected because of. The seq rides along for a
        # different reason: an automatic reconnect keeps counting, so restarting an explicit
        # re-attach at 1 was the one path where a late response to a pre-detach command
        # could resolve a *new* command carrying the same seq (SPEC 3.2 wants that response
        # logged, not delivered). The last write error rides along too (SPEC 3.4 keeps it on
        # record after the streak). The ad-hoc name set rides along: its cap is per port for
        # the daemon run (SPEC 2.5). Carried as (lines_rx, lines_tx, rx_dropped, seq, health,
        # rx_replaced, plot_name_refused, plot_names, plot_undecodable, rx_bytes, what
        # answered as a monitor, resets, the last ticks, the board they came from, and
        # can_undecodable).
        self._carried: dict[
            str, tuple[int, int, int, int, _WriteHealth, int, int, set[str], int, int,
                       _Binding | None, int, dict[str, tuple[int, float]], _Binding, int]
        ] = {}
        # Ports being detached: out of _ports, their final counters not yet in _carried.
        self._stopping: dict[str, SerialPort] = {}
        # A loss a detached port could not get into a sys row (its store was refusing) stays
        # here: the next attach of the alias writes it, and a verdict reads it meanwhile.
        self._ledgers: dict[str, _LossLedger] = {}
        # Set by stop_all(): the manager is shutting down and takes no new ports. Checked
        # under the lock in attach, because priming now runs before the lock is taken.
        self._closed = False
        self.carried_evicted = 0   # detached aliases whose carried counters were dropped

    async def attach(
        self,
        alias: str,
        device: str | None = None,
        baud: int = 115200,
        serial_number: str | None = None,
        identify: bool = True,
        eol: str = p.DEFAULT_EOL,
        replaces: SerialPort | None = None,
        held: bool = False,
        resolve: bool = True,
    ) -> SerialPort:
        """Attach `alias`, replacing any port already under it.

        `held` registers it as hold() would leave it, without opening the device even once:
        a port lent to a flasher must not be touched when a restart brings it back.

        `replaces` is for reconnect: the port the caller read under `alias`. A detach, a
        re-attach or a disconnect that lands during the prime raises PortError rather
        than being undone.

        A device attached under another alias is refused, except to a port keeping its own
        binding: names that differed can come to mean one device after a replug, and a
        released port must be able to come back. `resolve=False` compares the names as
        written, for the config's ports at startup, where a match by resolving can be as
        brief and a refusal is for good. Two that do meet are told apart by the open, which
        fails for the second and is retried.
        """
        was_held = replaces is not None and replaces.held
        validate_device(device)  # reject file-write/SSRF device gadgets before opening anything
        # Cheap pre-checks, so the (unlocked) prime below is not what N concurrent attaches
        # each read the store for before the cap refuses them, and so an attach landing in
        # the shutdown window answers PortError/400 rather than the AssertionError/500 that
        # store.max_id() raises on a closed connection. Both are re-checked authoritatively
        # under the lock, which is the only place they can be true when the port starts.
        if alias not in self._ports and len(self._ports) >= MAX_PORTS:
            raise PortError(f"too many ports attached (max {MAX_PORTS})")
        if self._closed or not self._store.writer_alive:
            raise PortError(f"port {alias} detached")
        port = SerialPort(
            self._store, self._loop, alias, device, baud, serial_number,
            open_link_fn=self._open_link_fn, pj=self._pj, identify=identify, eol=eol,
        )
        # Prime before the manager lock is taken, and so before the old port is torn down.
        # Before the lock: it reads the store, and holding the lock across that queued every
        # attach, detach and stop_all (lifespan shutdown) behind it. Before the detach: a
        # StoreError here would otherwise answer 500 *and* leave the alias attached to
        # nothing, the one outcome `POST /ports/{alias}/reconnect` must not produce.
        # Constructing the port is inert; nothing starts until start() below.
        await port.prime_plot_defs()  # recover typed-stream defs (SPEC 9.2)
        # Off the loop and before the lock, as the prime is: it can enumerate the ports. An
        # alias attached or moved meanwhile is compared by name only, and the open refuses the
        # rest. Not for a reconnect, which keeps its binding and so is not compared.
        keys: dict[str, str] = {}
        bound = {a: pt.binding for a, pt in self._ports.items()}
        if resolve and replaces is None:
            keys = await asyncio.to_thread(_port_keys, {**bound, alias: port.binding})
        async with self._lock:
            # Re-checked here, not before the prime: stop_all() can drain every port while
            # this attach sits in its (unlocked) prime query, and starting the port then
            # left a reader thread and a device handle running with no owner, writing into
            # a store that had already been stopped.
            if self._closed:
                raise PortError(f"port {alias} detached")
            replacing = alias in self._ports
            if replaces is not None:
                current = self._ports.get(alias)
                if current is None:
                    raise PortError(f"no such port: {alias}")
                if current is not replaces:
                    raise PortError(f"port {alias} was re-attached during the reconnect")
                if replaces.held and not was_held:
                    raise PortError(f"port {alias} was disconnected during the reconnect")
            if not replacing and len(self._ports) >= MAX_PORTS:
                raise PortError(f"too many ports attached (max {MAX_PORTS})")
            old = self._ports.get(alias)
            if old is None or old.binding != port.binding:
                # Before the detach below, so a refusal leaves the old attachment running.
                self._refuse_twin(alias, port.binding, {
                    a: key for a, key in keys.items()
                    if a == alias or (a in self._ports and self._ports[a].binding == bound[a])})
            if replacing:
                # Replacing an alias is how a baud change is done.
                await self._detach_locked(alias, "re-attach")
                if self._closed:    # stop_all() saw no port to wait for during that
                    raise PortError(f"port {alias} detached")
                # The old port kept capturing through the prime above, so a `!pd` it stored
                # after that query is in its decoder and not in the primed one. Its defs are
                # never older than the primed ones, so they win.
                port.plot_decoder.adopt(old.plot_decoder)
            carried = self._carried.get(alias)     # written by the detach above
            if carried is not None:
                (port.lines_rx, port.lines_tx, port.rx_dropped, port._seq, health,
                 port.rx_replaced, port.plot_name_refused, port.plot_names,
                 port.plot_undecodable, port.rx_bytes, answered,
                 port.resets, ticks, ticked, port.can_undecodable) = carried
                # A flash is a release and a reconnect, so the clock before it is kept; another
                # board under the alias has a clock of its own.
                if ticked == (port.device, port.serial_number):
                    port.ticks = ticks
                # The alias may name another board now, which has answered nothing yet.
                port.answered = answered == (port.device, port.serial_number)
                port._write_health = health
            port.ledger = self._ledgers.setdefault(alias, port.ledger)
            if held:
                port.start_held()
            else:
                port.start()
            self._ports[alias] = port
            return port

    def _refuse_twin(self, alias: str, binding: _Binding, keys: dict[str, str]) -> None:
        """Raise if another alias has the device `binding` names; `keys` from _port_keys."""
        mine = keys.get(alias)
        for pt in self._ports.values():
            if pt.alias == alias or (binding[0] and is_url_device(binding[0])):
                continue
            if pt.binding == binding or (mine is not None and keys.get(pt.alias) == mine):
                raise PortError(
                    f"{binding[0] or f'serial {binding[1]}'} is already attached as "
                    f"{pt.alias}; detach that first, or use it under that name")

    async def detach(self, alias: str) -> bool:
        async with self._lock:
            return await self._detach_locked(alias)

    async def hold(self, alias: str) -> list[str] | None:
        """Release `alias`; None if there is no such port.

        Another alias of the same device waits for it to come free, and would take it from the
        program it is lent to: those are released too, and returned.
        """
        bound = {a: pt.binding for a, pt in self._ports.items()}
        # Off the loop and before the lock, as in attach.
        keys = await asyncio.to_thread(_port_keys, bound) if len(bound) > 1 else {}
        async with self._lock:
            port = self._ports.get(alias)
            if port is None:
                return None
            twins = [pt for a, pt in self._ports.items()
                     if a != alias and not pt.connected and not pt.held and a in keys
                     and keys[a] == keys.get(alias) and pt.binding == bound[a]
                     and port.binding == bound[alias]]
            for pt in [*twins, port]:   # the waiting ones first, or one could open it between
                await pt.hold()
            return [pt.alias for pt in twins]

    async def _detach_locked(self, alias: str, cause: str = "detach") -> bool:
        port = self._ports.pop(alias, None)
        if port is None:
            return False
        self._stopping[alias] = port
        try:
            # Snapshot after stop(), not before: stop() adds the lines stranded in the rx
            # queue to rx_dropped, and an earlier snapshot erased exactly those drops on
            # the next attach. In a finally so a raising stop() still carries the counters.
            await port.stop(cause)
        finally:
            # Insertion-ordered, so re-inserting keeps the most recently detached aliases
            # at the end and the oldest fall off first. Bounded because nothing else prunes
            # this: a client looping attach/detach over fresh aliases grew it without limit.
            self._carried.pop(alias, None)
            # The health's streak was ended by stop()'s locked close; its last error stays.
            self._carried[alias] = (
                port.lines_rx, port.lines_tx, port.rx_dropped, port._seq, port._write_health,
                port.rx_replaced, port.plot_name_refused, port.plot_names,
                port.plot_undecodable, port.rx_bytes,
                (port.device, port.serial_number) if port.answered else None,
                port.resets, port.ticks, (port.device, port.serial_number),
                port.can_undecodable,
            )
            del self._stopping[alias]
            self._ledgers[alias] = port.ledger   # an eviction can have dropped it meanwhile
            for loss in port.unrecorded_loss():
                if loss not in port.ledger.pending():   # its reader outlived the stop
                    port.ledger.add(loss)
            while len(self._carried) > CARRIED_MAX:
                gone = next(iter(self._carried))
                del self._carried[gone]
                self._ledgers.pop(gone, None)
                self.carried_evicted += 1
                if self.carried_evicted == 1:   # once: a client looping aliases must not flood
                    log.warning(
                        "more than %d detached aliases: counters of %r dropped, a later "
                        "attach of it starts at zero (further evictions are not logged)",
                        CARRIED_MAX, gone)
        return True

    def get(self, alias: str) -> SerialPort | None:
        return self._ports.get(alias)

    def rx_dropped(self, alias: str | None = None) -> dict[str, int]:
        """Received lines lost so far, per alias (just `alias` when given), detached ones
        included: what a live verdict compares across its window (SPEC 3.4)."""
        totals = {a: c[2] for a, c in self._carried.items()}
        totals.update((a, pt.rx_dropped) for a, pt in self._stopping.items())
        totals.update((a, pt.rx_dropped) for a, pt in self._ports.items())
        for a, ledger in self._all_ledgers().items():
            if a in totals:
                totals[a] += ledger.late
        return totals if alias is None else {alias: totals.get(alias, 0)}

    def mark_rx(self, alias: str | None = None) -> dict[str, RxMark]:
        """SerialPort.mark_rx of every port (just `alias` when given), one stopping included."""
        return {a: pt.mark_rx() for a, pt in (*self._stopping.items(), *self._ports.items())
                if alias in (None, a)}

    def held_rx(self, alias: str | None = None) -> dict[str, tuple[int, float, float]]:
        """SerialPort.held_rx of the ports that hold any (just `alias` when given), and what
        a port that has stopped left with the store, taken as received now."""
        now, out = time.time(), {}
        for a, ledger in self._all_ledgers().items():
            if owed := sum(not f.done() for f in ledger.owed):
                out[a] = (owed, now, now)
        for a, pt in (*self._stopping.items(), *self._ports.items()):
            if held := pt.held_rx():
                was = out.get(a, (0, now, now))
                out[a] = (held[0] + was[0], held[1], max(held[2], was[2] if was[0] else 0.0))
        return {a: held for a, held in out.items() if alias in (None, a)}

    def resets(self, alias: str | None = None) -> int:
        """Times a tick went back so far, on `alias` or on every port, detached ones included."""
        totals = {a: c[11] for a, c in self._carried.items()}
        totals.update((a, pt.resets) for a, pt in self._stopping.items())
        totals.update((a, pt.resets) for a, pt in self._ports.items())
        return sum(totals.values()) if alias is None else totals.get(alias, 0)

    def resets_before(self, alias: str | None = None) -> int:
        """resets as a live window opens: without those in no stored row yet, which a stored
        window ending here does not hold either."""
        pending = {a: pt.resets_pending for a, pt in (*self._stopping.items(),
                                                      *self._ports.items())}
        return self.resets(alias) - (
            sum(pending.values()) if alias is None else pending.get(alias, 0))

    def rx_dropped_before(self, alias: str | None = None) -> dict[str, int]:
        """rx_dropped as a live window opens: without the losses it will still reach, since
        the lines around them are judged inside it."""
        totals = self.rx_dropped(alias)
        for a, pt in (*self._stopping.items(), *self._ports.items()):
            if a in totals:
                totals[a] -= pt.rx_loss_ahead
        return totals

    def cuts(self, alias: str | None = None, before: bool = False) -> dict[str, int]:
        """The part of rx_dropped (`before`: of rx_dropped_before) that is partial lines cut
        off by a disconnect."""
        out = {a: ledger.cuts for a, ledger in self._all_ledgers().items()}
        if before:
            for a, pt in (*self._stopping.items(), *self._ports.items()):
                out[a] -= pt.cuts_ahead
        return out if alias is None else {alias: out.get(alias, 0)}

    def downs(self, alias: str | None = None) -> dict[str, list[LinkDown]]:
        """When the link was down, per alias (just `alias` when given), detached ones
        included."""
        return {a: list(ledger.downs) for a, ledger in self._all_ledgers().items()
                if alias in (None, a)}

    def _all_ledgers(self) -> dict[str, _LossLedger]:
        return {**self._ledgers, **{a: pt.ledger for a, pt in (
            *self._stopping.items(), *self._ports.items())}}

    def unrecorded_loss(self, alias: str | None = None) -> dict[str, list[_Loss]]:
        """Lost lines in no committed sys row, per alias (just `alias` when given), detached
        ones included."""
        out = {a: ledger.pending() for a, ledger in self._ledgers.items()}
        for a, pt in (*self._stopping.items(), *self._ports.items()):
            out[a] = pt.unrecorded_loss()
        return out if alias is None else {alias: out.get(alias, [])}

    def list(self) -> list[SerialPort]:
        return list(self._ports.values())

    def plot_channel_meta_by_port(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Each attached port's own channel metadata, keyed by alias then name."""
        return {alias: port.plot_decoder.channel_meta() for alias, port in self._ports.items()}

    async def stop_all(self) -> None:
        # Flag first and re-snapshot each round: an attach already past its prime can still
        # take the lock between two detaches, and a `for alias in list(...)` taken up front
        # would leave that port running. The flag makes such an attach refuse instead.
        self._closed = True
        while self._ports:
            async with self._lock:
                alias = next(iter(self._ports), "")
                try:
                    await self._detach_locked(alias, "shutdown")
                except Exception:   # its queued lines are lost; the other ports' need not be
                    log.exception("port %s: stopping it failed", alias)
