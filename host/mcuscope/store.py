"""SQLite capture storage (SPEC 3.5).

One writer connection, touched only from the event-loop thread. Writes go through a
single asyncio writer task draining a queue, so the ingestion path never blocks on
disk and row ids/broadcasts are assigned at one serialization point. Bounded reads run
on the loop; heavy ones go through `_offload` to per-worker read connections.

The serial reader threads never touch SQLite: they hand bytes to the loop via
`loop.call_soon_threadsafe`, and the loop-side consumer queues each line with
`submit_line_nowait` (falling back to `submit_line` when the queue is full).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import errno
import functools
import itertools
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, cast

# Third-party `regex`, not stdlib `re`, for every USER-supplied pattern: it releases the
# GIL while matching and supports a real timeout, neither of which `re` does. Internal
# patterns elsewhere in the package stay on `re`. See _make_regexp.
import regex

from . import dirs, diskfull
from . import protocol as p
from .disconnects import Disconnect
from .protocol import MATCH_BUDGET_S, WINDOW_TS_SLACK_S
from .render import DATA_TOKENS, fmt_age, one_line, without_sgr


async def _wait_for(aw: Any, timeout: float) -> Any:
    """asyncio.wait_for for Python 3.10 and 3.11, where it swallows a cancel that arrives in
    the loop pass `aw` finishes in: the caller then runs on, and whoever cancelled it and
    waits for it to end waits for good. Here the cancel always wins. Not for an `aw` whose
    result must not be dropped (a lock's acquire)."""
    task = asyncio.ensure_future(aw)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if done:
        return task.result()
    task.cancel()
    raise asyncio.TimeoutError


wait_for = asyncio.wait_for if sys.version_info >= (3, 12) else _wait_for

# An event row whose first token is not a plot or CAN data token (render.is_data_row is the
# same rule in Python). Token by token, because SQLite's substr() ends at a NUL: a line
# `!p\0 1 a=1`, which is noise, would pass for `!p`.
NOT_DATA_SQL = (
    "chan = 'event' AND NOT ("
    + " OR ".join(f"raw = '{t}' OR raw GLOB '{t} *'" for t in DATA_TOKENS) + ")"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS lines(
  id     INTEGER PRIMARY KEY,
  ts     REAL    NOT NULL,
  port   TEXT    NOT NULL,
  dir    TEXT    NOT NULL CHECK(dir IN ('rx','tx','-')),
  chan   TEXT    NOT NULL CHECK(chan IN ('debug','cmd','resp','event','marker','sys')),
  seq    INTEGER,
  raw    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lines_ts ON lines(ts);
-- Every /lines query orders by id, never by ts, so the channel index must carry id as its
-- second column: with (chan, ts) the planner picked the index and then sorted the whole
-- matching set into a temp b-tree. Measured on a 3M-row capture: `--chan debug` went from
-- 810 ms to 0.2 ms, `--port X --chan Y` from 420 ms to 0.2 ms, with no query regressing
-- and no extra space. The superseded index is dropped after the new one exists, so an
-- interrupted upgrade never leaves the table with neither. (idx_lines_ts stays: the
-- retention sweep selects by ts.)
CREATE INDEX IF NOT EXISTS idx_lines_chan_id ON lines(chan, id);
DROP INDEX IF EXISTS idx_lines_chan_ts;
-- `port` alone had no index, so `/lines?port=` with no `chan` planned as a full scan of
-- the table btree - and it runs inline on the event loop, because query_lines_safe only
-- offloads a query carrying `match` or a time bound. The cost is invisible on a busy
-- port, where the LIMIT fills from the newest rows, and paid in full on a *quiet* one,
-- which is the normal case: a board that is silent when idle still gets polled.
-- Measured at 1M rows, no ANALYZE: busy 0.3 ms, quiet 80 ms, absent 81 ms, linear in
-- table size. With this index all three are under 0.3 ms, and 200k inserts stayed
-- within noise (1.31 s against 1.43 s), because one more integer-keyed index on an
-- append-only table is nearly free.
CREATE INDEX IF NOT EXISTS idx_lines_port_id ON lines(port, id);
-- `port` with `chan`: neither index above serves both a quiet port with a busy channel
-- and a busy port with a rare one (either choice walked millions of rows on the loop at
-- 6M lines). This one seeks both columns; query_lines and count_lines name it with
-- INDEXED BY, since with a `chan IN (...)` list the planner otherwise takes the port index.
CREATE INDEX IF NOT EXISTS idx_lines_port_chan_id ON lines(port, chan, id);
-- The host's own rows (`dir` tx and '-', a small minority). No index carries `dir`, so
-- count_lines counts a verdict's rx-only window as every row less these: 0.9 s against
-- 47 ms for a whole 6M-line capture with the `dir` term read off the table.
CREATE INDEX IF NOT EXISTS idx_lines_host ON lines(id) WHERE dir <> 'rx';
-- The event rows that are not plot or CAN data, usually a handful among millions: a
-- `data=0` read seeks them here instead of walking every sample. `port` is carried so a
-- port filter is answered from the index. The WHERE is NOT_DATA_SQL, filled in below: a
-- query uses a partial index only when it repeats that text.
CREATE INDEX IF NOT EXISTS idx_lines_text_event ON lines(id, port) WHERE {NOT_DATA_SQL};
-- The same with another WHERE, which IF NOT EXISTS would have kept under one name.
DROP INDEX IF EXISTS idx_lines_plain_event;

CREATE TABLE IF NOT EXISTS can_frames(
  line_id INTEGER PRIMARY KEY REFERENCES lines(id) ON DELETE CASCADE,
  tick_ms INTEGER,
  bus     INTEGER NOT NULL DEFAULT 1,
  can_id  INTEGER NOT NULL,
  ext     INTEGER NOT NULL DEFAULT 0,
  rtr     INTEGER NOT NULL DEFAULT 0,
  dlc     INTEGER NOT NULL,
  data    BLOB
);
CREATE INDEX IF NOT EXISTS idx_can_id_line ON can_frames(can_id, line_id);

CREATE TABLE IF NOT EXISTS plot_points(
  line_id INTEGER NOT NULL REFERENCES lines(id) ON DELETE CASCADE,
  tick_ms INTEGER,
  sid     TEXT,                -- NULL for ad-hoc !p points
  name    TEXT NOT NULL,
  value   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plot_name_line ON plot_points(name, line_id);
-- The FK cascade from lines deletes by line_id alone, which (name, line_id) cannot serve:
-- without this index every retention chunk full-scans plot_points, so the cost is
-- O(chunk x plot_points). Measured on a 60k-line capture, one chunk against 200k points
-- took 97 s and blocked the event loop; with this index, 0.03 s.
CREATE INDEX IF NOT EXISTS idx_plot_line ON plot_points(line_id);

-- A session is a named span of the one capture timeline, stored as an id range rather
-- than a column on every line: nothing is written per row, existing captures need no
-- migration, and scoping a query to a session rides the primary key for free. The cost
-- is that sessions cannot overlap or nest - starting one closes the previous.
-- AUTOINCREMENT, so an id is never handed out twice: a plain rowid frees the newest id
-- when its row is deleted, which the daemon does on every quiet run (an empty automatic
-- session is dropped on close), and a client holding that id then addressed a different
-- run - including `DELETE /sessions/1?data=true`. Same rule as lines.id.
CREATE TABLE IF NOT EXISTS sessions(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT    NOT NULL,
  note       TEXT    NOT NULL DEFAULT '',
  started_ts REAL    NOT NULL,
  ended_ts   REAL,                       -- NULL while the session is running
  start_id   INTEGER NOT NULL,           -- first lines.id in the session (inclusive)
  end_id     INTEGER,                    -- last lines.id (inclusive); NULL while running
  auto       INTEGER NOT NULL DEFAULT 0  -- opened by the daemon, not named by anyone
);
CREATE INDEX IF NOT EXISTS idx_sessions_name ON sessions(name, id);
-- `active_session` asks for the newest row with `ended_ts IS NULL`, and it runs on the
-- event loop from GET /status and four other handlers. Without an index the predicate is
-- not sargable, so the LIMIT short-circuits only while a session is running and the quiet
-- case (none active) reads every row - and `sessions` is never trimmed by retention.
-- Partial, so it holds at most one row and costs nothing to maintain.
CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(id) WHERE ended_ts IS NULL;

-- Small key/value side table. `capture` is an opaque token identifying this id space,
-- handed to every client so none of them has to guess from id arithmetic whether the rows
-- it holds still belong to the stream it is reading (SPEC 3.4). `next_id` is where the id
-- sequence stood when ids had been spent on rows that were not stored (Store._mark_ids).
CREATE TABLE IF NOT EXISTS meta(
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
""".replace("{NOT_DATA_SQL}", NOT_DATA_SQL)

# (index, table) for every index SCHEMA creates; start() names the ones an older capture
# lacks before building them.
_SCHEMA_INDEXES = re.findall(r"CREATE INDEX IF NOT EXISTS (\w+) ON (\w+)", SCHEMA)
# The start and end of that build in the daemon's log; `mcu daemon start` matches them.
INDEX_BUILD_NOTICE = "building index"
INDEX_BUILT_NOTICE = "built index"

# Columns added after the first release, applied to an existing capture with ALTER TABLE.
# `CREATE TABLE IF NOT EXISTS` does nothing to a table that already exists, so a schema
# change needs this list as well as the definition above.
_MIGRATIONS = (
    ("sessions", "auto", "ALTER TABLE sessions ADD COLUMN auto INTEGER NOT NULL DEFAULT 0"),
    # SPEC 2.4 bus digit; rows from before multi-bus support were all bus 1.
    ("can_frames", "bus", "ALTER TABLE can_frames ADD COLUMN bus INTEGER NOT NULL DEFAULT 1"),
)

def _mint_capture_id() -> str:
    """A fresh capture identity. Opaque to clients: only equality is ever tested."""
    return uuid.uuid4().hex


class CaptureMark(str):
    """A capture change, queued to each /ws subscriber where it happened (SPEC 3.4).

    The JSON text of the `{"capture": ...}` object, so the pump joins it into a frame like
    any row, and `capture` for the pump's own bookkeeping. In the queue rather than read off
    the store when a frame is built: rows queued before the change belong to the old capture,
    and a token put ahead of them told a client to take their ids as the new capture's.
    """

    capture: str

    def __new__(cls, capture: str) -> CaptureMark:
        mark = super().__new__(cls, json.dumps({"capture": capture}, separators=(",", ":")))
        mark.capture = capture
        return mark


# Every channel a row can have, as the CHECK on lines.chan names them.
CHANS = ("debug", "cmd", "resp", "event", "marker", "sys")


def _lines_index(port: str | None, chans: list[str] | None) -> str:
    """The FROM-clause index hint a `lines` read filtered by `port` and `chan` needs.

    Without it, a `chan IN (...)` list sends the planner to idx_lines_port_id, which walks
    every row of a busy port for a rare channel (4.4 s at 6M lines); a single channel
    already gets the covering index, so the hint changes no plan there.
    """
    return " INDEXED BY idx_lines_port_chan_id" if port is not None and chans else ""


def _keep_recent_names(
    summary: dict[tuple[str, str], _PlotStat], port: str | None = None
) -> list[tuple[str, str]]:
    """Drop all but the `ADHOC_NAMES_MAX` most recent plot names of `port` (every port
    when None), ad-hoc and typed alike, from the plot summary; return the dropped keys.

    The decoder admits that many new names per port per daemon run, so across runs the
    summary would grow without bound. Older names' points stay stored and readable by name.
    """
    dropped: list[tuple[str, str]] = []
    by_port: dict[str, list[tuple[str, str]]] = {}
    for key in summary:
        if port is None or key[0] == port:
            by_port.setdefault(key[0], []).append(key)
    for keys in by_port.values():
        excess = len(keys) - p.ADHOC_NAMES_MAX
        if excess > 0:
            keys.sort(key=lambda k: summary[k].last_line_id)
            for key in keys[:excess]:
                del summary[key]
                dropped.append(key)
    return dropped


def _port_rows(port: str | None, own_rows: bool = True) -> bool:
    """Whether a read narrowed to `port` also takes the daemon's own rows (port '', SPEC
    3.5): markers, session boundaries and daemon notices are context for every board.
    A verdict passes `own_rows=False`: its scope is the port's rows only (REVIEW class 84).
    """
    return own_rows and bool(port)


def _in_schema(conn: sqlite3.Connection, name: str) -> bool:
    """Whether the capture already has a table or index of this name."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name=?", (name,)
    ).fetchone() is not None


_EXPORT_CHUNK = 10_000     # rows per page of a streamed plot export
_EXPORT_PAGE = 1000        # rows per page when a streaming export pages on the id cursor
_RETENTION_CHUNK = 5_000   # most rows one DELETE takes, committed one chunk at a time
# A chunk runs on the loop, and what a row costs depends on the plot points under it (16 of
# them: about 7 times a plain row), so each chunk is sized by the time the last one took.
_RETENTION_CHUNK_MIN = 500
_RETENTION_CHUNK_S = 0.03
# Pause between delete chunks. sleep(0) only yielded one loop iteration, which the writer
# used to take a single batch off the queue; 5 ms lets it drain what a chunk delayed.
_CHUNK_YIELD_S = 0.005
_VACUUM_PAGES = 2_000      # most pages one _reclaim_pages call hands back
_VACUUM_STEP_PAGES = 64    # pages per incremental_vacuum statement inside that call
_RECLAIM_BUDGET_S = 0.02   # a _reclaim_pages call starts no new step past this
_RECLAIM_MIN_PAGES = 256   # freelist below this is not worth a reclaim (1 MB at 4 kB pages)
# TRUNCATE attempts 50 ms apart (about a second) before a failed capture moves its -wal
# aside rather than wait out an open read (see _fail_capture).
_WAL_EMPTY_TRIES = 20
_JOURNAL_SIZE_LIMIT = 64 * 1024 * 1024   # bytes the -wal file is truncated to after a checkpoint
# Ticks in a row a passive checkpoint must leave the WAL past _JOURNAL_SIZE_LIMIT before
# another reader pinning it is announced (see _check_wal).
_WAL_STUCK_TICKS = 2
# The writer's busy timeout once started. Another process's write lock is then a quick
# SQLITE_BUSY that _insert_when_unlocked retries with the batch kept, not a 5 s wait on the loop.
_BUSY_TIMEOUT_MS = 5
_BUSY_BACKOFF_S = (0.01, 0.5)   # first and longest pause between retries of a locked batch
# What a stop waits for the writer to land what is queued, before it gives the rows up. A write
# lock another process keeps would otherwise hold the daemon open for as long as it lasts.
STOP_FLUSH_S = 5.0
# The daemon's own lifecycle rows (written by the server); _unclean_stop_notice reads them.
DAEMON_START_ROW = "daemon start"
DAEMON_STOP_ROW = "daemon stop"

# The port's sys rows a verdict reads back (SPEC 3.2): for a stored window they are the only
# record that received lines were lost, so their opening words are an interface. The writer
# (serial_link) and rx_loss read these constants; test_store_rx_loss.py pins the text.
# `{port}` is an alias, whose grammar holds no GLOB metacharacter.
RX_DROPPED = "port {port}: dropped "                     # + what, and why
RX_OVERFLOW = "port {port}: rx queue overflow"
RX_UNSTORABLE = " could not be stored between "          # "port X: N rx lines" + this
RX_CUT = "port {port} disconnected (dropped "            # a partial line lost with the link
# Counts an episode's losses after its opening row: "dropped N more received lines between A
# and B".
RX_MORE = " more received line"
# Every one of these rows says where the loss is, since the row itself can be written much
# later: the newest stored line at the first and at the last lost one.
_RX_SPAN_RE = re.compile(r" \(after lines? ([0-9]{1,19})(?: to ([0-9]{1,19}))?\)")


def rx_span(first: int, last: int) -> str:
    """The span as a loss row's text carries it, which _RX_SPAN_RE reads back."""
    return f" (after line {first})" if first == last else f" (after lines {first} to {last})"


_RX_LOSS_GLOBS = (
    RX_DROPPED + "*", RX_OVERFLOW + "*", "port {port}: *" + RX_UNSTORABLE + "*", RX_CUT + "*",
)

# The rows that say when a port was open (SPEC 3.2), read back by `disconnects` in the same
# way: LINK_UP + the device, LINK_DOWN + why if there is a reason (RX_CUT is one of them).
LINK_UP = "port {port} connected: "
LINK_DOWN = "port {port} disconnected"
LINK_DETACHED = "port {port} detached"

# A tick that went back (SPEC 3.2): + "A -> B (target reset?)", and RESET_MORE's text when
# the row stands for earlier ones too. Written by serial_link, counted by tick_resets.
RESET_ROW = "port {port}: tick went back "
RESET_MORE = "; {n} more since the last such row"
_RESET_MORE_RE = re.compile(r"; ([0-9]{1,19}) more since the last such row$")

# One page of query_plot_history: how long it may scan, and how many samples it may return.
PLOT_HISTORY_BUDGET_S = 0.4
PLOT_HISTORY_ROWS = 20000
PLOT_HISTORY_STEP_S = 300.0   # how far past a window's start a step back over it is looked for
PLOT_HISTORY_SEEK_LINES = 20000   # lines searched for the newest sample between budget checks


# /can/ids (SPEC 3.4): most ids one answer lists, and how many of an id's newest gaps its
# period is taken over.
CAN_IDS_MAX = 1000
CAN_PERIOD_GAPS = 20
# How long that read may take. It counts every frame in the window (2.4 s per million), and each
# one running holds one of the few threads the other analytical reads share.
CAN_IDS_BUDGET_S = 10.0


def _tick_period(ticks: list[int | None]) -> float | None:
    """The median gap between ticks given newest first, in ms, or None without a usable gap.

    By the board's tick, which it stamps at reception: rows of one serial read share a host
    time. A median, so one missed frame or one long silence does not move it. A backwards step
    is a counter restart, not a gap.
    """
    gaps = sorted(
        new - old for new, old in zip(ticks, ticks[1:], strict=False)
        if new is not None and old is not None and new >= old
    )
    if not gaps:
        return None
    mid = len(gaps) // 2
    return float(gaps[mid]) if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2


def fold_breaks(raw: str) -> str:
    """`raw` as stored: CR and LF folded to a space, so one row is one line."""
    if "\n" in raw or "\r" in raw:
        raw = raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return raw


def _reclaim_pages(conn: sqlite3.Connection) -> None:
    """Hand freed pages back to the filesystem, bounded, and actually stepping.

    `conn.execute("PRAGMA incremental_vacuum")` reclaims exactly ONE page. The pragma
    yields a row per page freed, and sqlite3 only steps the statement as rows are
    consumed, so an unconsumed execute() advances it once and stops. Measured on a
    20.5 MB capture with 5012 free pages: execute() alone took the freelist to 5011 and
    left the file byte-identical; fetching took it to 0 and the file to 12 kB. The size
    cap was therefore trimming rows correctly and returning ~0.02% of the space, with
    nothing on any surface saying so - the same request-versus-result shape as the
    auto_vacuum defect this mechanism was built to fix.

    executescript, not execute().fetchall(), because on Python 3.11 the pragma yields no
    rows at all: fetchall() gets an empty list, the statement is stepped once and one page
    comes back, which is the very defect above wearing the fetch. executescript steps it
    to completion on every supported version (measured 3.11/3.12/3.13: 4454 -> 2454).

    Bounded per call because every caller runs on the event loop: an unbounded reclaim is
    O(freelist), and a capture that has plateaued has a large one. The bound is in time as
    well as pages: the cost per page is not steady (2000 pages took 16 ms on a small
    capture and up to 1.2 s after a 1.5M-line trim of a 6M-line one), so the pages go in
    small steps and no step starts once `_RECLAIM_BUDGET_S` has passed. Because a call
    is bounded, `sweep_tick` calls this whenever the freelist is large, not only after a
    trim, so a backlog drains over successive ticks.
    """
    deadline = time.perf_counter() + _RECLAIM_BUDGET_S
    left = _VACUUM_PAGES
    while left > 0:
        step = min(_VACUUM_STEP_PAGES, left)
        conn.executescript(f"PRAGMA incremental_vacuum({step});")
        conn.commit()
        left -= step
        if time.perf_counter() >= deadline:
            return
_WRITE_QUEUE_MAX = 10_000  # bound the write queue so a stalled writer cannot eat RAM forever
_SIZE_CHECK_S = 60         # seconds between size-cap checks (see _retention_loop)
_RETENTION_TICKS = 60      # size-cap ticks per age sweep, i.e. hourly
_DISK_ROW_S = 86400        # between two sys rows about a disk that is filling up
MAX_SUBSCRIBERS = 256      # cap fan-out queues so connect/disconnect churn cannot eat RAM
# The CLI maps a 503 to exit 3 by the `daemon is shutting down` prefix; keep it.
SUBSCRIBERS_CLOSED_MSG = "daemon is shutting down; no new watch can start"
READ_STOPPED_MSG = "daemon is shutting down; the read was cut short"
# VM steps between looks at a worker read's stop flag (see _ReadConn): a few ms of scanning,
# and few enough that taking the GIL for each costs a long read nothing.
_READ_CHECK_STEPS = 100_000
_READ_STOP_WAIT_S = 1.0    # what stop() gives cut reads to return before it closes the writer

# Rows one commit may absorb. The writer runs on the event loop by design (that residency
# is what keeps broadcasts after commit, the Python-owned id sequence uninterleaved, and
# retention/vacuum tasks out of an open writer transaction), so its per-iteration cost is
# loop latency for everything else. Without a cap that cost scales with however full the
# queue happens to be, up to _WRITE_QUEUE_MAX; with it the insert half is bounded by
# construction. A backlog is not delayed, only split across successive iterations.
_MAX_BATCH_ROWS = 1_000
# And plot points, each a row of its own in `plot_points`: a legal `!ps` line of packed
# fields carries about 90 of them, so 1000 such lines were 94,000 inserts in one stall.
_MAX_BATCH_POINTS = 10_000

# Warn when one commit exceeds this. The cap above bounds the insert half only: a commit
# can still spike when SQLite checkpoints the WAL (wal_autocheckpoint, default 1000 pages,
# fsyncs), and that depends on WAL backlog rather than on batch size. Contended or slow
# media (antivirus-scanned Windows disks, SD cards) is where that tail shows up, so make it
# observable instead of theoretical.
_SLOW_COMMIT_S = 0.1

# Commit coalescing. Every commit rewrites the hot tail page of each index, so a commit per
# small batch wrote the WAL at about 20x the captured bytes, and a commit per line at about
# 350x. The writer therefore holds a commit until `_COMMIT_INTERVAL_S` after the previous
# one, at any rate: the first row after a quiet spell commits at once, the rows behind it
# together. It does not hold
# - a full batch, which is a backlog;
# - while `Store.no_hold()` is entered (a port with lines queued behind the batch it handed
#   over, a command in flight): the store's own queue does not show those;
# - a row its caller awaits (`add_line`, `drain_writes`), which ends a running hold too.
# A hold that ran out with nothing more queued here or received by a port means the rows
# come from a caller awaiting each in turn, which a hold only slows, so holds then stop for
# `_HOLD_BACKOFF_S`.
_COMMIT_INTERVAL_S = 0.1
_HOLD_BACKOFF_S = 1.0
_LIVE_INTERVAL_S = 0.01   # while a live window waits for rows (Store.watching)


def _commit_hold(since_commit: float, queued: int, live: bool = False) -> float:
    """Seconds the writer waits before its next batch (see _COMMIT_INTERVAL_S)."""
    if queued >= _MAX_BATCH_ROWS:
        return 0.0
    return max(0.0, (_LIVE_INTERVAL_S if live else _COMMIT_INTERVAL_S) - since_commit)

# SQLite's largest INTEGER, standing in for the upper bound of a session still running.
# COALESCE(end_id, this) keeps that bound a constant the planner can seek to; `end_id IS
# NULL OR id <= end_id` gave it a lower bound only, so counting a session's lines scanned
# to the end of the table (1M lines, 50 sessions: 2060 ms against 88 ms).
_MAX_LINE_ID = 9223372036854775807

# `GET /sessions` (see Store.list_sessions). Module level so a test can EXPLAIN the exact
# statement the daemon runs: the counts it returns are pinned already, the plan is not.
SESSION_LIST_SQL = (
    "SELECT s.id, s.name, s.note, s.started_ts, s.ended_ts, s.start_id, s.end_id, "
    "  s.auto, "
    "  (SELECT COUNT(*) FROM lines l WHERE l.id >= s.start_id "
    f"     AND l.id <= COALESCE(s.end_id, {_MAX_LINE_ID})) AS lines, "
    "  NOT EXISTS (SELECT 1 FROM lines f WHERE f.id = s.start_id) AS trimmed "
    "FROM sessions s ORDER BY s.id DESC LIMIT ?"
)

log = logging.getLogger(__name__)


class StoreError(RuntimeError):
    """A write could not be persisted (insert or commit failure)."""


class CaptureUnreadable(StoreError):
    """The capture cannot be used: corrupt, not a database, or not openable for writing."""


class CaptureLocked(StoreError):
    """Another process's write lock refused a delete; the rows before it stay deleted."""


class ReadStopped(StoreError):
    """A read on a worker cut short: the daemon is stopping, the capture failed, or nobody
    waits for its answer any more."""


class AmbiguousSession(ValueError):
    """A session reference that is one session's id and another one's name: a 400."""


class ReadBudgetExceeded(StoreError):
    """A read over too wide a window was stopped at its time budget: a 400, as below."""


class MatchBudgetExceeded(StoreError):
    """A user-supplied regex hit its time budget and was stopped (see _make_regexp).

    Surfaced to the client as a 400: the fault is in the submitted pattern. It must not
    become a CLI exit 2, which for `mcu wait` already means "pattern valid, nothing
    matched in the window" - conflating the two would corrupt scripted flows.
    """


class _ReadConn(sqlite3.Connection):
    """One worker thread's cached read connection (see Store._on_read_conn).

    The flags change only under Store._read_conns_lock. Closing a connection while another
    thread steps a statement on it is a use after free, so a busy one is never closed: it is
    cut and `retired`, and its worker closes it when the read returns.
    """

    busy = False      # its worker is running a read on it
    cut = False       # that read is to end now
    retired = False   # closed, or closed by its worker once the read returns


class _ReadCall:
    """One offloaded read, for stopping it whether it is still queued or running."""

    def __init__(self) -> None:
        self.stopped = False
        self.conn: _ReadConn | None = None


class _FailedConn:
    """Stands in for the writer connection once the capture has failed: every use raises
    the reason, where the closed connection said only "closed database"."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def close(self) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        raise StoreError(self._reason)


@dataclass
class _WriteReq:
    row: dict[str, Any]
    can: dict[str, Any] | None
    plot: list[p.PlotPoint] | None
    future: asyncio.Future


class _PlotStat:
    """One (port, name) entry of the plot channel summary (see Store._plot_summary)."""

    __slots__ = ("sid", "last_value", "last_tick", "last_ts", "last_line_id", "count")

    def __init__(self, sid, last_value, last_tick, last_ts, last_line_id, count) -> None:
        self.sid = sid
        self.last_value = last_value
        self.last_tick = last_tick
        self.last_ts = last_ts
        self.last_line_id = last_line_id
        self.count = count


@dataclass
class _Drain:
    """A barrier in the write queue: the writer resolves it once the lines ahead of it have
    been inserted and have their ids.

    Not a write, so it never reaches the database and is never counted as a lost line.
    Opening a session is what needs it (see `drain_writes`). The future's result is the newest
    id then: no row queued ahead of the barrier is past it, every row behind it is.
    """

    future: asyncio.Future


def _resolve_drain(item: _Drain, newest: int) -> None:
    if not item.future.done():
        item.future.set_result(newest)


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    """Whether `exc` is SQLITE_BUSY or SQLITE_LOCKED: another connection holds a lock."""
    code = getattr(exc, "sqlite_errorcode", None)   # Python 3.11+
    if code is not None:
        return code & 0xFF in (5, 6)
    return "database is locked" in str(exc) or "database is busy" in str(exc)


# SQLite writes to its log before it frees a page, and first moves what the log holds (about
# 4 MB) into the main file: a delete on a full disk fails, however little it takes away.
DISK_FULL_ADVICE = ("a purge needs some room to work in, so free about 10 MB on that disk by "
                    "other means first")


def _disk_free(path: str) -> int:
    """Free space on the disk that holds the file at `path`. A link's target is what grows,
    and SQLite keeps the -wal beside that."""
    return shutil.disk_usage(os.path.dirname(os.path.realpath(path))).free


def disk_full_advice(exc: BaseException, path: str) -> str:
    """DISK_FULL_ADVICE to end the message of `exc` with, if a full disk is why; else "".

    `path` is the capture: SQLite reports an existing one on a full disk as a plain I/O error,
    from creating its -shm, so the free space is what tells that from a failing disk.
    """
    full = getattr(exc, "errno", None) == errno.ENOSPC or "disk is full" in str(exc)
    if not full and "disk I/O error" in str(exc):
        with contextlib.suppress(OSError):
            if _disk_free(path) < 1 << 20:
                return f"; the disk is full: {DISK_FULL_ADVICE}"
    return f"; {DISK_FULL_ADVICE}" if full else ""


def _stop_reason(exc: BaseException) -> str:
    """Why a chunked delete stopped, for its partial count."""
    if isinstance(exc, asyncio.CancelledError):
        return "the daemon stopped"
    return str(exc) or type(exc).__name__


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Bring a pre-existing capture up to the current schema. Idempotent, safe on a new file."""
    for table, column, ddl in _MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if cols and column not in cols:
            conn.execute(ddl)
    _rebuild_sessions_for_autoincrement(conn)


def _rebuild_sessions_for_autoincrement(conn: sqlite3.Connection) -> None:
    """Give an existing capture's `sessions.id` the AUTOINCREMENT it was created without.

    AUTOINCREMENT cannot be added by ALTER TABLE, so the table is rebuilt once, ids and
    all; `sqlite_sequence` then carries the high-water mark across daemon runs, which an
    in-memory counter could not. Runs after the column migrations above, so the copy sees
    every column. See the SCHEMA comment for what reuse cost.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone()
    if row is None or "AUTOINCREMENT" in str(row[0]).upper():
        return
    cols = "id, name, note, started_ts, ended_ts, start_id, end_id, auto"
    # One transaction, and no executescript: a rebuild that is not atomic loses every session
    # row if the process dies mid-way, and silently, because the next open recreates an empty
    # `sessions` from SCHEMA and the AUTOINCREMENT guard above then reports the work done.
    # `executescript` cannot be used inside it - it commits any pending transaction first -
    # so the new table is built under its own name from SCHEMA's own text (one source of
    # truth) and renamed into place once the copy is in.
    create = _schema_statement("CREATE TABLE IF NOT EXISTS sessions(")
    # Every index on the table, or the rebuild silently drops the ones it forgets: DROP
    # TABLE takes them with it and only what is recreated here comes back.
    indexes = [
        _schema_statement("CREATE INDEX IF NOT EXISTS idx_sessions_name"),
        _schema_statement("CREATE INDEX IF NOT EXISTS idx_sessions_active"),
    ]
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(create.replace("IF NOT EXISTS sessions(", "sessions_autoinc(", 1))
        conn.execute(
            f"INSERT INTO sessions_autoinc({cols}) SELECT {cols} FROM sessions"
        )
        # The indexes go with the old table, so they must be dropped before the rename or
        # `CREATE INDEX IF NOT EXISTS` quietly skips rebuilding them under the wanted name.
        conn.execute("DROP INDEX IF EXISTS idx_sessions_name")
        conn.execute("DROP INDEX IF EXISTS idx_sessions_active")
        conn.execute("DROP TABLE sessions")
        conn.execute("ALTER TABLE sessions_autoinc RENAME TO sessions")
        for index in indexes:
            conn.execute(index)
    except Exception:
        conn.rollback()
        raise
    conn.commit()


def _schema_statement(marker: str) -> str:
    """The one SCHEMA statement containing `marker`, so a rebuild cannot drift from it.

    Line comments are stripped before splitting: SCHEMA's own column comments contain
    semicolons ("-- last lines.id (inclusive); NULL while running"), and splitting on `;`
    with them in place cuts a statement in half.
    """
    bare = "\n".join(line.split("--")[0] for line in SCHEMA.splitlines())
    for stmt in bare.split(";"):
        if marker in stmt:
            return stmt.strip()
    raise RuntimeError(f"SCHEMA has no statement containing {marker!r}")


MATCH_WORKERS = 4          # size of the dedicated regex pool (see match_executor)
READ_WORKERS = 4           # size of the pool for the other offloaded reads (see read_executor)
# Ceiling on one `search()` call. This is what actually kills a catastrophic pattern, so it
# is small: no honest single-line match on a <=255-byte protocol line comes near it.
MATCH_TIMEOUT_S = 0.25
# Every user pattern compiles with these flags: `\d \w \s \b` read as ASCII, as the web
# UI's JavaScript reads them, so a pane and the daemon match the same lines (SPEC 3.4).
USER_REGEX_FLAGS = regex.ASCII
# Largest expanded size a user pattern may compile to (see repeat_expansion). `regex`
# expands a counted repeat into copies at compile time, so a 24-character nested repeat
# compiles for a second and a 45-character one exhausts memory; this keeps `\d{65535}`.
MAX_REPEAT_EXPANSION = 100_000

_COUNT = re.compile(r"\{(\d*)(,?)(\d*)\}")
# A count as verbose mode reads it: `regex` skips any str.isspace() character and a `#`
# comment up to a newline anywhere in it, so `{ 1#}\n00 }` is 100 (regex._regex_core.Source).
_VERBOSE_COUNT = re.compile(r"\{((?:[0-9,]|\s|#[^\n]*)*)\}")
_VERBOSE_IGNORED = re.compile(r"\s|#[^\n]*")
_VERBOSE_OR_V1 = re.compile(r"\(\?[a-zA-Z0-9-]*[xV]")


class PatternTooLarge(ValueError):
    """A user pattern whose counted repeats expand past MAX_REPEAT_EXPANSION."""


def _repeat_factor(m: re.Match[str]) -> int:
    """Copies `regex` compiles for a `{m}`, `{m,n}`, `{m,}` or `{,n}` quantifier: the
    minimum, plus one for the loop when the upper bound is open (measured, 2026.7)."""
    lo = int(m[1] or 0)
    exact = not m[2]
    return max(lo, 1) if exact else lo + 1


def repeat_expansion(pattern: str) -> int:
    """An upper bound on the size `regex` expands `pattern` to at compile time.

    Each atom counts 1, a sequence or alternation sums its parts, and a quantifier
    multiplies the item it follows (`+` by 2, `*` and `?` by 1). Siblings add, so twenty
    `\\d{65535}` count 1.3M, not 65535: they cost the memory they add up to.
    Verbose mode (a comment can hide a paren) and V1 (nested sets) are not scanned: for
    those the bound is the pattern length times the product of every count, which is
    always at least the true size.
    """
    if _VERBOSE_OR_V1.search(pattern):
        bound = len(pattern) * 2 ** pattern.count("+")
        for i in (i for i, c in enumerate(pattern) if c == "{"):
            v = _VERBOSE_COUNT.match(pattern, i)
            m = v and _COUNT.fullmatch("{" + _VERBOSE_IGNORED.sub("", v[1]) + "}")
            if m:
                bound *= _repeat_factor(m)
        return bound
    stack = [[0, 0]]         # per open group: [size so far, size of the last item]
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        factor = None
        if c == "\\":
            # `\p{L}`, `\N{name}`, `\g<name>`: the bracketed part is one atom.
            close = {"{": "}", "<": ">"}.get(pattern[i + 2 : i + 3])
            if close and pattern[i + 1 : i + 2] in tuple("pPNxugkL"):
                end = pattern.find(close, i + 3)
                i = n if end < 0 else end + 1
            else:
                i += 2
            item = 1
        elif c == "[":
            i += 1
            if pattern[i : i + 1] == "^":
                i += 1
            if pattern[i : i + 1] == "]":
                i += 1
            while i < n and pattern[i] != "]":
                if pattern[i] == "\\":
                    i += 1
                elif pattern.startswith("[:", i):
                    end = pattern.find(":]", i + 2)
                    i = i if end < 0 else end + 1
                i += 1
            i += 1
            item = 1
        elif pattern.startswith("(?#", i):
            i += 3
            while i < n and pattern[i] != ")":
                i += 2 if pattern[i] == "\\" else 1
            i += 1
            continue
        elif c == "(":
            stack.append([0, 0])
            i += 1
            continue
        elif c == ")":
            if len(stack) > 1:
                item = stack.pop()[0]
            else:
                item = 1     # unbalanced: compile refuses it, count it as a literal
            i += 1
        elif c == "|":
            stack[-1][1] = 0
            i += 1
            continue
        elif c in "*?+":
            factor = 2 if c == "+" else 1
            i += 1
        elif c == "{" and (m := _COUNT.match(pattern, i)) and (m[1] or m[2]):
            factor = _repeat_factor(m)
            i = m.end()
        else:
            item = 1
            i += 1
        top = stack[-1]
        if factor is None:
            top[0] += item
            top[1] = item
        else:
            # A lazy or possessive suffix is part of this quantifier, not another one.
            if pattern[i : i + 1] in ("?", "+"):
                i += 1
            top[0] += top[1] * (factor - 1)
            top[1] *= factor
    while len(stack) > 1:
        size = stack.pop()[0]
        stack[-1][0] += size
    return stack[0][0]


def compile_user_regex(pattern: str) -> regex.Pattern[str]:
    """Compile a user-supplied pattern: bounded, with USER_REGEX_FLAGS.

    Blocking (up to tens of ms at the bound): callers on the loop run it in a thread.
    Raises PatternTooLarge, or `regex.error` for a pattern that does not compile.
    """
    size = repeat_expansion(pattern)
    if size > MAX_REPEAT_EXPANSION:
        raise PatternTooLarge(
            f"repeats expand to {size} (max {MAX_REPEAT_EXPANSION})"
        )
    try:
        return regex.compile(pattern, USER_REGEX_FLAGS)
    except ValueError as exc:
        # An inline (?u) or (?L) clashes with USER_REGEX_FLAGS: `regex` raises ValueError.
        raise regex.error(f"{exc} (user patterns always compile as ASCII)") from None

_match_pool: ThreadPoolExecutor | None = None
_read_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def match_executor() -> ThreadPoolExecutor:
    """The bounded thread pool that runs the stored-line regex scans (`match=` on /lines, the
    patterns of a stored /assert).

    All of it is user text, and one scan can take its whole budget (MATCH_BUDGET_S), so it
    shares no pool: not the default executor, which every other piece of thread work uses,
    nor read_executor. (The serial reader join, the one wait that must never queue, has its
    own pool in `serial_link`.)

    Process-wide and never explicitly shut down: the daemon owns it for its lifetime, and
    the threads are idle between queries. ThreadPoolExecutor joins its workers via atexit,
    so Store.stop() cuts what still runs.
    """
    global _match_pool
    with _pool_lock:
        if _match_pool is None:
            _match_pool = ThreadPoolExecutor(
                max_workers=MATCH_WORKERS, thread_name_prefix="mcu-match"
            )
        return _match_pool


def read_executor() -> ThreadPoolExecutor:
    """The pool for the reads that run no user pattern (`_offload`), kept like
    match_executor and apart from it: a 5 ms read must not wait out four regex scans."""
    global _read_pool
    with _pool_lock:
        if _read_pool is None:
            _read_pool = ThreadPoolExecutor(
                max_workers=READ_WORKERS, thread_name_prefix="mcu-read"
            )
        return _read_pool


SCAN_SLICE_S = 0.02


class _ScanTurn:
    """Scans on match_executor take turns at their rows. Each row is a call into Python and
    a `regex` search that releases the GIL, so scans side by side spend their time handing
    the GIL to each other: two took 13 times as long as one, three ran out their budget.

    One scans for SCAN_SLICE_S, then the one waiting longest goes. A holder that has not
    asked again a slice after its own ended (rows no pattern is run on, an exit that did
    not release) loses the turn, so nothing can keep it without scanning.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._waiting: collections.deque[object] = collections.deque()
        self.owner: object | None = None
        self.until = 0.0     # the end of the owner's slice

    def take(self, me: object, stopped: Callable[[], bool]) -> float:
        """Called by a scan that is not the owner inside its slice; seconds it waited.
        Raises InterruptedError once `stopped()` while it waits."""
        start = now = time.monotonic()
        with self._cond:
            if self.owner is me:
                if not self._waiting:
                    self.until = now + SCAN_SLICE_S
                    return 0.0
                self.owner = None
            self._waiting.append(me)
            try:
                while self._waiting[0] is not me or (
                        self.owner is not None and now < self.until + SCAN_SLICE_S):
                    self._cond.wait(SCAN_SLICE_S)
                    if stopped():
                        raise InterruptedError("read stopped")
                    now = time.monotonic()
            finally:
                self._waiting.remove(me)
                self._cond.notify_all()     # the next in line looks again
            self.owner, self.until = me, now + SCAN_SLICE_S
            return now - start

    def release(self, me: object) -> None:
        with self._cond:
            if self.owner is me:
                self.owner = None
                self._cond.notify_all()


_scan_turn = _ScanTurn()


def _make_regexp(
    budget_s: float = MATCH_BUDGET_S, stopped: Callable[[], bool] = lambda: False,
    turn: _ScanTurn | None = None,
):
    """A cached-pattern, time-budgeted REGEXP implementation for SQLite (`raw REGEXP ?`).

    User-supplied patterns run here, so this has to survive a hostile one. Running match
    queries off the event loop is NOT sufficient containment on its own: CPython's `re`
    holds the GIL for the whole of a backtrack, so `(a+)+$` against a 40-character line
    freezes the entire process, not just a pool worker (measured: a 10 ms heartbeat got 1
    tick in 2.4 s). `MAX_MATCH_LEN` does not help either, since 7 characters suffice.

    The third-party `regex` engine fixes both halves: it releases the GIL while matching
    (the same heartbeat kept every tick), and its `timeout=` genuinely interrupts a
    backtrack in progress. Two limits, because either alone has a hole - a per-call
    timeout is unbounded across millions of rows, and a whole-query budget alone would let
    one row eat all of it.

    The budget starts at the first call rather than at construction, so a closure can be
    armed when the connection is set up and still measure only the query it serves. Each
    closure carries its own `timed_out` flag: SQLite reports the raised TimeoutError to the
    caller as a generic OperationalError, and the flag is what tells a real budget stop
    from an unrelated SQL error. `window_spent` says which limit it was, because the two
    need different remedies (see _budget_error).

    `stopped` ends the scan between two rows, budget or no budget (see _ReadConn.cut).

    With `turn` the scan takes turns with the others that have it (see _ScanTurn), and the
    caller calls `release()` however the query ends. Time spent waiting is not the scan's.
    """
    cache: dict[str, regex.Pattern[str]] = {}
    deadline: list[float | None] = [None]
    me = object()

    def regexp(pattern: str, value: str | None) -> bool:
        if value is None:
            return False
        if stopped():
            raise InterruptedError("read stopped")
        pat = cache.get(pattern)
        if pat is None:
            pat = compile_user_regex(pattern)
            cache[pattern] = pat
        now = time.monotonic()
        if deadline[0] is None:
            deadline[0] = now + budget_s
        if turn is not None and (turn.owner is not me or now >= turn.until):
            waited = turn.take(me, stopped)
            deadline[0] += waited
            now += waited
        remaining = deadline[0] - now
        if remaining <= 0:
            regexp.timed_out = regexp.window_spent = True
            raise TimeoutError("match budget exceeded")
        try:
            if pat.search(value, timeout=min(MATCH_TIMEOUT_S, remaining)) is not None:
                return True
            plain = without_sgr(value)
            if plain is None:
                return False
            # Raw or colour-stripped (SPEC 3.4), the second search under its own ceiling.
            # max: a spent budget would hand `regex` a negative timeout.
            remaining = max(deadline[0] - time.monotonic(), 1e-6)
            return pat.search(plain, timeout=min(MATCH_TIMEOUT_S, remaining)) is not None
        except TimeoutError:
            regexp.timed_out = True
            regexp.window_spent = remaining < MATCH_TIMEOUT_S
            raise

    regexp.timed_out = False
    regexp.window_spent = False
    regexp.release = (lambda: None) if turn is None else (lambda: turn.release(me))
    return regexp


def _budget_error(rx: Callable[..., bool]) -> MatchBudgetExceeded:
    """The refusal for a match query `rx` stopped, worded for the limit that stopped it."""
    if rx.window_spent:
        return MatchBudgetExceeded(
            f"match scan used its {MATCH_BUDGET_S:.0f} s budget before covering the window: "
            "the window is too large, narrow it (session, last_ms, since_id)"
        )
    return MatchBudgetExceeded(
        "match pattern exceeded the matching time budget; simplify the regex"
    )


SESSION_ID_PREFIX = "id:"


def session_name_refusal(name: str) -> str | None:
    """Why a session cannot be called `name`: it would read as an id wherever a session is
    named (resolve_session). None when it can."""
    digits = name.removeprefix(SESSION_ID_PREFIX)
    if not (digits.isascii() and digits.isdecimal()):
        return None
    return "a session name cannot be a number or id:<number>: it would read as a session id"


class Store:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._queue: asyncio.Queue[_WriteReq | _Drain | None] | None = None
        self._in_hand = 0   # rows the writer has taken off the queue and not yet committed
        self._writer_task: asyncio.Task | None = None
        self._retention_task: asyncio.Task | None = None
        self._initial_sweep_task: asyncio.Task | None = None
        self._retention_days = 10
        self._max_db_bytes = 0   # 0 disables the size cap (SPEC 3.3)
        self._min_sessions = 0   # sessions kept regardless of age (0 disables the floor)
        # (cutoff, protected span) of the last age sweep that ran to the end: older than that
        # cutoff and outside that span nothing is left, so the next sweep starts there.
        self._last_age_sweep: tuple[float, tuple[int, int] | None] | None = None
        self.lines_trimmed = 0   # lines dropped by the size cap, reported on /status
        self.lines_expired = 0   # lines dropped by age retention, reported on /status
        # Lines a sweep deleted that no sys row records yet (see _sweep_row).
        self._trim_unannounced = 0
        self._trim_caps: list[int] = []   # the caps the pending lines were trimmed under
        self._expire_unannounced = 0
        self._chunk = 1_000           # rows the next delete chunk takes (see _chunk_rows)
        self._age_sweep_due = False   # an age sweep a held write lock put off to the next tick
        # time.time() when another process's write lock first refused a batch, None while
        # writes go through (see _insert_when_unlocked).
        self.db_locked_since: float | None = None
        # Why the capture stopped writing for good (file replaced or deleted, a tick check
        # failed), None while healthy (see _fail_capture).
        self.capture_error: str | None = None
        self._tick_checks: list[Callable[[], Any]] = []
        self._db_identity: tuple[int, int] | None = None   # (st_dev, st_ino) at start()
        # The same for this capture's -wal and -shm (see _move_wal_aside).
        self._side_identity: dict[str, tuple[int, int] | None] = {}
        self._wal_stuck_ticks = 0     # consecutive ticks a checkpoint left the WAL long
        self._wal_announced = False
        # Seconds until the capture fills its disk at the rate it grows, None while that is
        # not in sight (see _check_disk).
        self.disk_full_in_s: float | None = None
        self._disk_forecast = diskfull.DiskForecast()
        self._expired_seen = 0   # lines_expired at the forecast's last sample
        self._disk_row_at = -math.inf   # monotonic time of the last sys row about it
        self._unclean: str | None = None   # _unclean_stop_notice's row, queued by start()
        self._expiry_cutoff = 0.0   # the last age sweep's cutoff, for its sys row
        # Writes the writer task could not persist, reported on /status (SPEC 3.4). The
        # serial layer counts a line as received before handing it here, so a failed write
        # is a line counted and lost; without this counter the only trace was a log line
        # while every health surface stayed green.
        self.write_errors = 0
        self.write_error_detail: str | None = None   # why the last of them failed
        # queue -> (port filter, whether it also takes port '' rows; see _port_rows)
        self._subscribers: dict[asyncio.Queue, tuple[str | None, bool]] = {}
        # Set by stop_subscribers: no fan-out and no new subscriber after the sentinel.
        self._subscribers_closed = False
        # The same moment as an awaitable, for a watcher busy elsewhere (a send) to race.
        self._subscribers_stopped = asyncio.Event()
        # Rows shed from a slow subscriber's queue: per queue, so the pump can announce the
        # gap in-band, and a lifetime total for /status, because a feed that is losing rows
        # while every other field reads healthy is the shape class 12 exists for.
        self._sub_dropped: dict[asyncio.Queue, int] = {}
        # Subscribers that take each row as its JSON text (the /ws pumps): the text is
        # produced once per row here and shared, not once per subscriber per frame.
        self._json_subs: set[asyncio.Queue] = set()
        # The newest capture change shed from a full /ws queue (see take_shed_capture).
        self._shed_capture: dict[asyncio.Queue, str] = {}
        self.ws_dropped = 0
        # Next `lines.id` to hand out. The daemon owns this sequence (see _insert_batch);
        # it is seeded from the file at start() and only ever moves up (_resync_next_id).
        self._next_id = 1
        # Ids were spent on rows that are not stored (a failed commit), so SQL's MAX(id) no
        # longer tells a restart where the sequence stands: see _mark_ids.
        self._ids_unmarked = False
        # Commit coalescing state (see _commit_hold).
        self._last_commit = -math.inf     # monotonic, which can start near 0 at boot
        self._hold_off_until = 0.0
        self._hurry = asyncio.Event()   # ends a running hold; cleared once its cause is in hand
        self.watching = 0    # live windows open
        self._no_hold = 0               # no_hold() contexts entered
        # Set by a port that received lines while its last batch was with the writer: a hold
        # that collected nothing here was still not kept for nothing.
        self.rx_waiting = False
        # Stamp order (see _check_stamp_order): the newest `ts` stored, and the current
        # episode of rows committing past the window slack behind it.
        self._top_ts = 0.0
        self._late_rows = 0
        self._late_worst = 0.0
        self._capture_id = ""
        # Serialises the retention/size sweeps against each other. Both compute how much to
        # delete up front and then delete in yielding chunks, so two overlapping sweeps each
        # trim a target the other has already met: measured on a 200k-row capture, one sweep
        # correctly dropped 159k rows and two gathered dropped all 200k. The startup sweep
        # can still be running when the 60 s tick fires, so the overlap is routine.
        # `delete_range` takes it too: a purge frees space the sweep already counted.
        self._sweep_lock = asyncio.Lock()
        # Serialises the session-mutating methods (replace_session, open_auto_session,
        # remove_session, stop_session) against each other. `stop_session` suspends at the
        # end marker's `add_line` before `end_id` is written, so two overlapping starts both
        # saw the same active session, both closed it and both opened one: sessions cannot
        # overlap or nest (see the SCHEMA comment), and the extra open row was then never
        # closed. A delete takes it too, through `remove_session`: `delete_session` is
        # synchronous, but can still run while `stop_session` is suspended, and take the
        # session it is closing. The bare `delete_session` is for code that holds this lock,
        # or start-up.
        self._session_lock = asyncio.Lock()
        # Per-(port, name) plot channel summary, served by query_plot_channels_safe instead
        # of a GROUP BY over plot_points on every poll. Only the loop thread mutates it: the
        # writer after each committed batch, a delete by subtracting what it removed
        # (_forget_plot_points). Start, and a delete it cannot subtract, mark it dirty, and
        # the next read rebuilds it off the loop from SQL (_rebuild_plot_summary).
        self._plot_summary: dict[tuple[str, str], _PlotStat] = {}
        # Names per port in the summary, so a new name prunes only past the cap. None
        # after a delete or a rebuild: recounted on next use, so it cannot drift.
        self._plot_counts: collections.Counter[str] | None = None
        self._plot_dirty = True
        self._plot_lock = asyncio.Lock()
        # Keys _keep_recent_names dropped: one that comes back has older points the summary
        # no longer counts, so it forces a rebuild. ponytail: grows with the plot names a
        # capture has ever held (the rebuild's own scan holds as many at once).
        self._plot_evicted: set[tuple[str, str]] = set()
        # One cached read connection per pool worker (see _on_read_conn), listed so the loop
        # can stop their reads and close them. `_reads_over` says why no read runs any more.
        self._read_local = threading.local()
        self._read_conns: set[_ReadConn] = set()
        self._read_conns_lock = threading.Lock()
        self._reads_over: str | None = None

    # -- lifecycle --------------------------------------------------------------------

    def add_tick_check(self, fn: Callable[[], Any]) -> None:
        """Run `fn` on every maintenance tick, off the loop. It reports failure by raising;
        the store then stops writing as for a replaced capture (see _fail_capture)."""
        self._tick_checks.append(fn)

    def _check_path(self) -> None:
        """Raise StoreError unless `db_path` still names the file this store opened.

        The writer holds its file by handle, while read connections open by path: after a
        replace they would pair the foreign file with this capture's -wal, and a delete
        leaves the writer filling an unlinked inode.
        """
        if self.capture_error is not None:
            raise StoreError(self.capture_error)
        if self._db_identity is None:
            return
        try:
            now = self._file_identity()
        except FileNotFoundError:
            raise StoreError(f"capture {self._db_path} was deleted while the daemon was "
                             "writing it; capture stopped") from None
        except OSError as exc:
            raise StoreError(f"capture {self._db_path} could not be checked ({exc}); "
                             "capture stopped") from None
        if now != self._db_identity:
            raise StoreError(f"capture {self._db_path} was replaced by another file while "
                             "the daemon was writing it; capture stopped")

    def _tick_checks_blocking(self) -> None:
        self._check_path()
        for fn in self._tick_checks:
            fn()

    async def _run_tick_checks(self) -> bool:
        """The path check and every add_tick_check hook, off the loop. False once the
        capture has failed."""
        try:
            if self._db_path in (":memory:", ""):
                self._tick_checks_blocking()
            else:
                await asyncio.get_running_loop().run_in_executor(
                    read_executor(), self._tick_checks_blocking)
        except Exception as exc:
            await self._fail_capture(str(exc) or type(exc).__name__)
            return False
        return True

    async def _fail_capture(self, reason: str) -> None:
        """Stop capturing for good: no write lands in a file `db_path` no longer names.

        The writer stops (so `writer_alive` is false and every later write is refused and
        counted), and the writer and read connections close, so no -wal is left paired
        with a foreign main file. `capture_error` says why on /status.
        """
        if self.capture_error is not None:
            return
        self.capture_error = reason
        self.disk_full_in_s = None   # it has stopped growing
        log.error("%s; restart the daemon to capture again", reason)
        task = self._writer_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._fail_queued(reason)
        self._end_feeds()    # nothing more will come; a feed that stayed would look quiet
        self._cut_reads(reason)
        if self._conn is not None:
            # SQLite skips its checkpoint on close once the main file has moved, so the
            # -wal would stay at the path and be replayed into whatever file is there now.
            # Emptying it through the old handle first, before any reader closes, leaves
            # nothing to replay. An open read (ours are cut, another program's is not)
            # refuses that;
            # then the -wal and -shm are moved off the path instead (also when stop()
            # cancels the wait).
            emptied = False
            try:
                emptied = await self._empty_wal()
            finally:
                if not emptied and not self._move_wal_aside():
                    reason += (f"; its WAL could not be emptied: move {self._db_path}-wal "
                               f"and {self._db_path}-shm aside before restarting, or the "
                               "restart replays it into the file now at that path")
                    self.capture_error = reason
                    log.error("%s", reason)
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = cast(sqlite3.Connection, _FailedConn(reason))
                self._close_read_conns()
            return
        self._close_read_conns()

    async def _empty_wal(self) -> bool:
        """TRUNCATE-checkpoint the writer's WAL, waiting up to about a second for open
        reads to end without blocking the loop. True once the WAL is empty."""
        conn = self._conn
        assert conn is not None
        for _ in range(_WAL_EMPTY_TRIES):
            try:
                if not conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return True
            except sqlite3.Error as exc:
                log.error("capture %s: emptying the WAL failed: %s", self._db_path, exc)
                return False
            await asyncio.sleep(0.05)
        return False

    def _move_wal_aside(self) -> bool:
        """Rename this capture's -wal and -shm, still at the path, out of the way of the
        next open. A side file whose identity differs is not this capture's and stays.
        True when nothing of this capture's is left to be replayed."""
        try:
            if self._file_identity() == self._db_identity:
                return True   # still this file (or no identity): its -wal holds its commits
        except FileNotFoundError:
            pass
        except OSError:
            return False   # unreadable is not proof the file was replaced: rename nothing
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for suffix, ident in self._side_identity.items():
            side = self._db_path + suffix
            try:
                if ident is None or self._file_identity(side) != ident:
                    if ident is None and os.path.exists(side):
                        return False
                    continue
                os.rename(side, f"{side}.stale-{stamp}")
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.error("capture %s: could not move %s aside: %s", self._db_path, side, exc)
                return False
            log.error("capture %s: a read was open, so its %s could not be emptied; moved "
                      "it to %s.stale-%s", self._db_path, suffix, side, stamp)
        return True

    def set_retention_days(self, days: int) -> None:
        """Live-apply a retention change (SPEC 3.3.1); picked up on the next sweep."""
        self._retention_days = days

    async def start(
        self, retention_days: int = 10, max_db_bytes: int = 0, min_sessions: int = 0
    ) -> None:
        self._reads_over = None
        self._retention_days = retention_days
        self._max_db_bytes = max(0, int(max_db_bytes))
        self._min_sessions = max(0, int(min_sessions))
        try:
            self._open_capture()
        except sqlite3.DatabaseError as exc:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            if type(exc) is not sqlite3.DatabaseError:
                # A code fault (Integrity, Programming...): the file is not to blame.
                # Corruption and not-a-database raise the base class itself.
                raise
            raise CaptureUnreadable(
                f"capture {self._db_path} is unreadable ({exc}): move it aside or set "
                "storage.db_path"
            ) from None
        assert self._conn is not None
        # From here on the writer waits only milliseconds for another process's write lock:
        # it runs on the loop, and a held lock is retried by _insert_when_unlocked, not
        # waited out.
        self._conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        self._queue = asyncio.Queue(maxsize=_WRITE_QUEUE_MAX)
        self._writer_task = asyncio.create_task(self._writer())
        self._writer_task.add_done_callback(self._writer_exited)
        if self._unclean is not None:
            self._submit_notice(self._unclean)
        # The initial sweep runs in the background: a large expired backlog must not
        # hold up daemon startup (the chunked sweep yields the loop between chunks).
        self._initial_sweep_task = asyncio.create_task(self._initial_sweep())
        self._retention_task = asyncio.create_task(self._retention_loop())

    def _open_capture(self) -> None:
        """Open the writer and read what this run continues from. Every read of the existing
        file is here, so a corrupt one fails as CaptureUnreadable before anything runs."""
        try:
            self._read_capture()
        except (sqlite3.OperationalError, OSError) as exc:
            # Full, locked, read-only, unopenable: one line naming the file, and no advice to
            # move it aside, which is for a corrupt one.
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            raise CaptureUnreadable(f"cannot open capture {self._db_path}: {exc}"
                                    f"{disk_full_advice(exc, self._db_path)}") from exc

    def _read_capture(self) -> None:
        self._conn = conn = self._open_writer()
        # Seed past any id a stored session still refers to, not just past the live rows.
        # Sessions are never deleted by retention or `purge --all`, so an emptied `lines`
        # table would otherwise restart the sequence inside an old session's range.
        self._next_id = max(self._max_id_sql(conn), self._max_session_ref_id()) + 1
        # And past ids a failed commit spent (see _mark_ids): they were handed out as newest.
        mark = conn.execute("SELECT value FROM meta WHERE key = 'next_id'").fetchone()
        if mark is not None and str(mark["value"]).isdecimal():
            self._next_id = max(self._next_id, int(mark["value"]))
        # A clock stepped back across a restart leaves stored rows ahead of the new ones.
        self._top_ts = conn.execute("SELECT MAX(ts) FROM lines").fetchone()[0] or 0.0
        # The capture identity outlives the daemon process: a restart against the same file
        # continues the same id space, so a client that kept its rows across the reconnect
        # must NOT be told to throw them away. A capture created here (a fresh file, or one
        # deleted and recreated) gets a new token, which is exactly what a client needs to
        # see. An older capture predating this table gets one on first open.
        row = conn.execute("SELECT value FROM meta WHERE key = 'capture'").fetchone()
        if row is None:
            self._capture_id = _mint_capture_id()
            conn.execute("INSERT INTO meta(key, value) VALUES('capture', ?)",
                         (self._capture_id,))
            conn.commit()
        else:
            self._capture_id = str(row["value"])
        self._unclean = self._unclean_stop_notice()
        self._close_crashed_auto_session()

    def _open_writer(self) -> sqlite3.Connection:
        """Open and set up the writer connection; record the file's identity."""
        private = os.name == "posix" and self._db_path not in (":memory:", "")
        parent = os.path.dirname(self._db_path)
        if parent and self._db_path != ":memory:":
            dirs.make_private_dirs(parent)
        if private:
            # SQLite gives -wal and -shm the main file's mode, so creating it 0600 first
            # covers all three. An existing file keeps its mode.
            with contextlib.suppress(FileExistsError):
                os.close(os.open(self._db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        # The identity is the file the handle holds only if the path named the same file
        # before the connect and after the setup; a replace in between would otherwise be
        # recorded as the capture and pass every tick check.
        try:
            before = self._file_identity()
        except OSError:
            before = None   # created by the connect (no POSIX pre-create)
        conn = sqlite3.connect(self._db_path)
        try:
            self._setup_writer(conn)
            self._db_identity = self._file_identity()
            if before is not None and self._db_identity != before:
                raise CaptureUnreadable(
                    f"capture {self._db_path} was replaced while it was being opened: "
                    "start the daemon again")
        except BaseException:
            conn.close()
            raise
        for suffix in ("-wal", "-shm"):
            try:
                self._side_identity[suffix] = self._file_identity(self._db_path + suffix)
            except OSError:
                self._side_identity[suffix] = None
        return conn

    def _file_identity(self, path: str | None = None) -> tuple[int, int] | None:
        """(st_dev, st_ino) of `path` (default `db_path`), None for an in-memory capture
        or a filesystem that reports no inode numbers. Raises OSError when the path names
        nothing."""
        if self._db_path in (":memory:", ""):
            return None
        st = os.stat(path or self._db_path)
        return (st.st_dev, st.st_ino) if st.st_ino else None

    def _setup_writer(self, conn: sqlite3.Connection) -> None:
        conn.row_factory = sqlite3.Row
        # No `regexp` function is registered here on purpose: `_make_regexp` arms its budget
        # on the first call and never re-arms, so a long-lived closure is a trap. Every match
        # query builds its own (query_lines_safe inline, _query_lines_on on a worker);
        # a direct `query_lines(match=...)` against this connection fails loudly with
        # "no such function: REGEXP" rather than raising TimeoutError 30 s in.
        # Incremental auto-vacuum lets a size-capped capture hand freed pages back to the
        # filesystem after a trim, instead of the file sitting at its high-water mark. It
        # can only be chosen before the database header is materialised, so this applies to
        # captures this daemon creates; an older one keeps its setting and simply plateaus.
        # This MUST precede journal_mode=WAL: setting the journal mode writes the header,
        # after which auto_vacuum silently stays 0 and every PRAGMA incremental_vacuum
        # below becomes a no-op (a trimmed capture then never gives space back).
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        # Read it back for the same reason as journal_mode below: the pragma reports its
        # refusal in the result set rather than raising, and on a pre-existing capture it
        # silently stays 0.
        av_row = conn.execute("PRAGMA auto_vacuum").fetchone()
        auto_vacuum = int(av_row[0]) if av_row else 0
        if auto_vacuum != 2 and self._db_path not in (":memory:", ""):
            log.warning(
                "capture %s has auto_vacuum=%d, not INCREMENTAL: freed pages are never "
                "handed back to the filesystem, so the file plateaus at its high-water "
                "mark until someone runs VACUUM on it by hand",
                self._db_path, auto_vacuum,
            )
        # This PRAGMA reports a refusal in its result set rather than raising: a filesystem
        # with no shared-memory support answers 'delete' and the whole batched-commit design
        # silently degrades to a journal per commit. Read it back and say so.
        mode_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        mode = (mode_row[0] if mode_row else "") or ""
        if str(mode).lower() != "wal" and self._db_path not in (":memory:", ""):
            log.warning(
                "capture %s is in journal mode %r, not WAL: commits are slower and "
                "readers cannot run concurrently with the writer",
                self._db_path, mode,
            )
        # NORMAL is crash-safe under WAL (a crash can lose the last commit, never corrupt the
        # DB) and skips the per-commit fsync that FULL forces - the right tradeoff for a
        # high-rate capture tool that batches its commits.
        conn.execute("PRAGMA synchronous=NORMAL")
        # The writer ran on SQLite's 2 MB default against a capture that reaches hundreds
        # of MB, re-reading index pages per batch: 64 MB of cache is worth 4% on its own
        # (36,495 -> 38,126 rows/s at the flood rate). Read connections get their own
        # (-8000, see _open_read_conn). wal_autocheckpoint is deliberately left alone:
        # raising it improves the mean and worsens the _SLOW_COMMIT_S tail.
        conn.execute("PRAGMA cache_size=-65536")
        # Bounds the -wal file once a checkpoint passes it: without it the file stays at
        # the high-water mark a long read left behind, until restart.
        conn.execute(f"PRAGMA journal_size_limit={_JOURNAL_SIZE_LIMIT}")
        conn.execute("PRAGMA foreign_keys=ON")
        # An older capture builds the indexes it lacks here, before the daemon answers.
        # `mcu daemon start` keys its readiness wait on these two notices.
        building = [name for name, table in _SCHEMA_INDEXES
                    if _in_schema(conn, table) and not _in_schema(conn, name)]
        if building:
            log.warning("capture %s: %s %s once (about 2.5 s per million lines)",
                        self._db_path, INDEX_BUILD_NOTICE, ", ".join(building))
            t0 = time.monotonic()
        conn.executescript(SCHEMA)
        _apply_migrations(conn)
        conn.commit()
        if building:
            log.warning("capture %s: %s %s in %.1f s", self._db_path, INDEX_BUILT_NOTICE,
                        ", ".join(building), time.monotonic() - t0)

    def _unclean_stop_notice(self) -> str | None:
        """The sys row saying the previous run did not stop cleanly, or None.

        The previous run's last word is its newest `daemon start` or `daemon stop` row; a
        start with no stop after it ended some other way (a kill, a crash, power loss).
        """
        assert self._conn is not None
        last = self._conn.execute(
            "SELECT raw FROM lines WHERE chan = 'sys' AND raw IN (?, ?) ORDER BY id DESC "
            "LIMIT 1", (DAEMON_START_ROW, DAEMON_STOP_ROW),
        ).fetchone()
        if last is None or last[0] != DAEMON_START_ROW:
            return None
        newest = self._conn.execute(
            "SELECT id, ts FROM lines ORDER BY id DESC LIMIT 1").fetchone()
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(newest[1]))
        return (f"previous run ended without a clean stop after line {newest[0]} ({when}); "
                "lines in flight were lost")

    def _submit_notice(self, raw: str) -> None:
        """Queue a daemon-level sys row nobody awaits."""
        fut = self.submit_line_nowait(ts=time.time(), port="", dir="-", chan="sys", seq=None,
                                      raw=raw)
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())

    def _close_crashed_auto_session(self) -> None:
        """Close an automatic session a crashed run left open, where that run ended.

        Its end is the capture's newest row (id and `ts`), read before this run writes
        anything, so neither the restart's time nor its rows land in the dead run. No end
        marker: one written now would carry the restart's time. Dropped when it holds no
        device traffic, as stop_session drops one.
        """
        assert self._conn is not None
        session = self.active_session()
        if session is None or not session["auto"]:
            return
        last = self._conn.execute(
            "SELECT id, ts FROM lines ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if last is not None and last[0] >= session["start_id"]:
            end_id, ended_ts = int(last[0]), float(last[1])
        else:
            end_id, ended_ts = session["start_id"] - 1, session["started_ts"]
        self._conn.execute(
            "UPDATE sessions SET ended_ts = ?, end_id = ? WHERE id = ?",
            (ended_ts, end_id, session["id"]),
        )
        self._conn.commit()
        if not self._captured_traffic({**session, "end_id": end_id}):
            self.delete_session(session["id"])
        log.info("closed session %s, left open by a run that did not stop cleanly",
                 session["name"])

    async def _initial_sweep(self) -> None:
        try:
            await self._sweep_retention_reported()
            await self._sweep_size_reported()
        except Exception as exc:
            if self._sweep_refused(exc):
                self._age_sweep_due = True   # the first tick retries it
            else:
                log.error("startup retention sweep failed: %s", exc)

    async def stop(self, timeout: float = STOP_FLUSH_S) -> None:
        for task_attr in ("_initial_sweep_task", "_retention_task"):
            task = getattr(self, task_attr, None)
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._retention_task = None
        if self._queue is not None and self._writer_task is not None:
            # Bounded shutdown: a full queue behind a wedged writer means the flush can
            # never complete (a blocking put would hang here forever), and the join gets
            # a timeout for the same reason. Cancelling loses queued writes, but only in
            # a state where they were never going to land anyway.
            in_hand, gave_up = 0, False
            try:
                self._queue.put_nowait(None)  # sentinel: flush and exit
                self.hurry()
            except asyncio.QueueFull:
                log.error("store writer queue full at shutdown; cancelling writer")
                # Read before the cancel: a cancelled writer takes the count with it.
                in_hand, gave_up = self._in_hand, True
                self._writer_task.cancel()
            done, _pending = await asyncio.wait({self._writer_task}, timeout=timeout)
            if not done:
                in_hand, gave_up = self._in_hand, True
                self._writer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._writer_task
            lost = in_hand + self._fail_queued("store stopped")
            # Emptying a full queue lets in the callers that were waiting for room in it.
            await asyncio.sleep(0)
            while not self._queue.empty():
                lost += self._fail_queued("store stopped")
                await asyncio.sleep(0)
            if gave_up:
                why = ("is still locked by another process" if self.db_locked_since is not None
                       else "did not take its last writes in time")
                log.error("capture %s %s; stopping without them: %d row%s not saved",
                          self._db_path, why, lost, "" if lost == 1 else "s")
        self.stop_subscribers()
        await self._cut_reads_returned(_READ_STOP_WAIT_S)
        if self._conn is not None:
            self._mark_ids()
            self._conn.close()
            self._conn = None
        self._close_read_conns()

    def stop_subscribers(self) -> None:
        """Push a `None` sentinel into every subscriber queue: the capture is closing.

        Public because the daemon calls it from uvicorn's exit hook: `stop()` runs in the
        lifespan finaliser, which uvicorn reaches only after its graceful wait has already
        cancelled every parked handler, too late for the sentinel to reach anyone.

        A handler parked on `q.get()` otherwise sits there until uvicorn's graceful
        shutdown cancels it, and the client is answered with a generic 500 after the
        5 s cap (`/wait`, `/assert`, `mcu tail`). Drop-oldest to make room, as the
        fan-out does: at shutdown the sentinel matters more than one more row.

        Closes the feed too. The capture keeps committing for the graceful wait, and a
        fan-out after the sentinel sheds it from a full queue; a subscriber arriving after
        this call would never be sent one.

        The reads on workers end here as well, so their clients get the shutdown's 503 rather
        than the graceful wait's cancel, and none is still running when stop() closes up.
        """
        self._cut_reads(READ_STOPPED_MSG)
        self._subscribers_closed = True
        self._subscribers_stopped.set()
        self._end_feeds()

    def _end_feeds(self) -> None:
        """The `None` sentinel for every subscriber there is."""
        for q in self._subscribers:
            if q.full():
                # Counted like the fan-out's shed, so /ws still announces the gap.
                self._shed_oldest(q)
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)

    def _cut_reads(self, reason: str) -> None:
        """End every read running on a worker and refuse the later ones, with `reason`."""
        with self._read_conns_lock:
            if self._reads_over is None:
                self._reads_over = reason
            for conn in self._read_conns:
                if conn.busy:
                    self._cut_locked(conn)

    @staticmethod
    def _cut_locked(conn: _ReadConn) -> None:
        # Both: interrupt() reaches a statement at once, one that is a single long VM step
        # (a bare COUNT(*)) included, and is lost between two statements; the flag is not.
        conn.cut = True
        conn.interrupt()

    async def _cut_reads_returned(self, timeout: float) -> None:
        """Wait up to `timeout` for the cut reads to be off their connections."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._read_conns_lock:
                if not any(conn.busy for conn in self._read_conns):
                    return
            await asyncio.sleep(0.005)

    def _close_read_conns(self) -> None:
        """Close the idle read connections; a busy one is left to its worker (_ReadConn).
        Follows _cut_reads, so no worker takes one up again."""
        with self._read_conns_lock:
            idle = {conn for conn in self._read_conns if not conn.busy}
            for conn in self._read_conns:
                conn.retired = True
            self._read_conns -= idle
        for conn in idle:
            with contextlib.suppress(Exception):
                conn.close()

    def _writer_exited(self, task: asyncio.Task) -> None:
        """Fail what is queued when the writer dies of an unexpected exception.

        stop() drains the queue itself after its join, and a cancelled writer is that path
        or a caller taking the task down; both leave the queue to stop(). Any other exit
        would strand every queued future, and `_store_rx_batch` awaits exactly those.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        log.error("store writer died: %s", exc)
        self._fail_queued("store writer exited")

    def _fail_queued(self, reason: str) -> int:
        """Resolve the futures of anything the writer never got to; returns how many rows
        that was, those nobody awaits any more included.

        A cancelled writer (queue full at shutdown, or the deadline) leaves requests in
        the queue whose futures nobody completes, and `SerialPort._store_rx_batch` awaits
        exactly those - so the awaiter hangs until the loop closes and dies pending. Failing
        them turns that into an ordinary StoreError the caller already handles.
        """
        if self._queue is None:
            return 0
        pending = rows = 0
        while True:
            try:
                req = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if req is None:
                continue
            if isinstance(req, _Drain):
                # A barrier is not a write: resolve it rather than failing it, or the
                # counter would report a lost line that never existed. "Everything ahead
                # of me is done" is true once the queue has been abandoned.
                _resolve_drain(req, self._next_id - 1)
                continue
            rows += 1
            if not req.future.done():
                self._fail_write(req, StoreError(reason))
                pending += 1
        if pending:
            log.warning("store: failed %d queued write(s): %s", pending, reason)
        return rows

    def _fail_write(self, item: _WriteReq | None, exc: Exception) -> None:
        """Resolve one queued write as failed, counting it on the way.

        Every path that loses a line goes through here so `write_errors` is the count of
        lines the capture was handed and did not store, whatever the reason (insert,
        commit, a shutdown that left the queue undrained, or a refusal before the line was
        ever queued). `item` is None for that last case, where there is no future to
        resolve and the caller raises instead.
        """
        self.write_errors += 1
        self.write_error_detail = str(exc)
        if item is not None and not item.future.done():
            item.future.set_exception(exc)
            # Counted and logged here, so a row whose submitter was cancelled meanwhile (a
            # stopping port's burst) is not also asyncio's "exception was never retrieved".
            item.future.exception()

    # -- write path -------------------------------------------------------------------

    @property
    def writer_alive(self) -> bool:
        """Whether the single writer task is running, so `/status` can report it.

        False before start() and once the task has exited for any reason. A writer that
        died is total loss of capture, and no other field on the health surface moves.
        """
        return self._writer_task is not None and not self._writer_task.done()

    async def _writer(self) -> None:
        """Drain the queue in batches: one fsync-bounded commit covers every line that was

        already waiting, instead of a commit (and fsync) per line. Each caller still gets
        its own inserted row id back via its future, and each broadcast happens after the
        single commit so subscribers never see a row that a crash could roll back.

        A batch is capped at `_MAX_BATCH_ROWS`: insert plus commit run synchronously on the
        event loop, so an uncapped batch made that stall scale with queue depth. A larger
        backlog is not held back, it is committed over successive iterations of this loop.
        """
        assert self._queue is not None
        capped = False
        while True:
            self._in_hand = 0
            req = await self._queue.get()
            if req is None:
                return
            self._in_hand = 1
            if isinstance(req, _Drain):
                # nothing is in flight: the last batch is committed
                _resolve_drain(req, self._next_id - 1)
                continue
            now = time.monotonic()
            hold = 0.0 if self._no_hold or capped or now < self._hold_off_until else _commit_hold(
                now - self._last_commit, self._queue.qsize() + 1, self.watching > 0
            )
            if hold and not self._hurry.is_set():
                self.rx_waiting = False
                try:
                    await wait_for(self._hurry.wait(), hold)
                except asyncio.TimeoutError:   # not builtin TimeoutError on 3.10
                    if self._queue.empty() and not self.rx_waiting:
                        self._hold_off_until = time.monotonic() + _HOLD_BACKOFF_S
                except asyncio.CancelledError:
                    # `req` is off the queue, so _fail_queued cannot reach it.
                    self._fail_write(req, StoreError("store writer exited"))
                    raise
            batch = [req]
            stop = False
            drain: _Drain | None = None
            points = len(req.plot or ())
            # absorb what is queued, up to the caps
            while len(batch) < _MAX_BATCH_ROWS and points < _MAX_BATCH_POINTS:
                try:
                    nxt = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is None:
                    stop = True  # sentinel: flush this batch, then exit
                    break
                if isinstance(nxt, _Drain):
                    # Stop absorbing at the barrier: it is resolved once THIS batch has its
                    # ids, and lines queued behind it must not be pulled in ahead of that,
                    # or `_next_id` would already count them.
                    drain = nxt
                    break
                batch.append(nxt)
                points += len(nxt.plot or ())
            # Cut at the point cap with rows left: a backlog, which the next pass does not hold.
            capped = points >= _MAX_BATCH_POINTS and not self._queue.empty()
            if self._queue.empty():
                self._hurry.clear()   # whatever asked for it is in this batch
            notice = self._check_stamp_order(batch)
            if notice is not None:
                batch.append(notice)
            self._in_hand = len(batch)
            assert self._conn is not None
            try:
                try:
                    await self._insert_when_unlocked(batch)
                    results = [(item, item.row, None) for item in batch]
                except Exception as exc:
                    # A single bad row aborts the whole executemany, so redo the batch one
                    # row at a time to isolate it: the others must still land. This is also
                    # the self-heal for a stale id sequence (see _insert_batch).
                    log.warning("batched insert failed (%s); retrying row by row", exc)
                    with contextlib.suppress(Exception):
                        self._conn.rollback()
                    try:
                        results = self._insert_individually(batch)
                    except Exception as exc2:
                        # The row-by-row fallback itself can fail (its resync reads MAX(id)
                        # from SQL, so a connection-level error reaches here).
                        # Letting it escape kills the writer task: this batch's futures would
                        # never resolve, every later submit_line would hang, and the queue
                        # would fill to _WRITE_QUEUE_MAX and block the serial consumer for
                        # good. Fail this batch's callers instead and keep draining.
                        log.error("row-by-row insert failed: %s", exc2)
                        for item in batch:
                            self._fail_write(item, StoreError(f"insert failed: {exc2}"))
                        if stop:
                            return
                        continue
                try:
                    t0 = time.perf_counter()
                    self._conn.commit()  # single durability point for the whole batch
                    elapsed = time.perf_counter() - t0
                    self._last_commit = time.monotonic()
                    if self._ids_unmarked:
                        self._mark_ids()
                    if elapsed >= _SLOW_COMMIT_S:
                        log.warning(
                            "slow capture commit: %.0f ms for %d rows",
                            elapsed * 1000, len(batch),
                        )
                except Exception as exc:
                    # A commit failure (disk full, I/O error) must not kill the writer:
                    # fail this batch's callers, roll back, and keep draining the queue.
                    log.error("batch commit failed: %s", exc)
                    with contextlib.suppress(Exception):
                        self._conn.rollback()
                    # The rolled-back ids stay spent (a gap). The plot summary is untouched:
                    # it is fed only after a commit (below).
                    self._ids_unmarked = True
                    for item, _row, item_exc in results:
                        self._fail_write(
                            item,
                            item_exc if item_exc is not None
                            else StoreError(f"commit failed: {exc}"),
                        )
                    if stop:
                        return
                    continue
                rows = []
                for item, row, exc in results:
                    if exc is not None:
                        self._fail_write(item, exc)
                        continue
                    if not item.future.done():
                        item.future.set_result(row)
                    rows.append(row)
                    if item.plot:
                        self._note_plot(row, item.plot)
                self._broadcast_batch(rows)
                if stop:
                    return
            except Exception:
                # Anything not guarded above (a broadcast raising, say) ends the task, and
                # this batch is already off the queue, so `_writer_exited` cannot reach it:
                # its futures are only resolvable here.
                for item in batch:
                    if not item.future.done():
                        self._fail_write(item, StoreError("store writer exited"))
                raise
            finally:
                # Every exit from this batch releases the barrier, failures included: a
                # waiter that outlived the rows it was waiting for must not hang.
                if drain is not None:
                    _resolve_drain(drain, self._next_id - 1)

    async def _insert_when_unlocked(self, batch: list[_WriteReq]) -> None:
        """`_insert_batch`, retried with the batch kept while another process holds the
        capture's write lock.

        Awaits only between attempts, when the failed attempt is rolled back, so no
        transaction is open across a suspension. The row-by-row fallback is not used for a
        lock: each row would wait again. While the lock lasts the queue fills and the
        serial layer sheds and counts what it cannot queue.
        """
        assert self._conn is not None
        delay = _BUSY_BACKOFF_S[0]
        while True:
            try:
                self._insert_batch(batch)   # raises before it moves _next_id
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc):
                    raise
                with contextlib.suppress(Exception):
                    self._conn.rollback()
            else:
                if self.db_locked_since is not None:
                    notice = self._lock_cleared_notice()
                    self._insert_batch([notice])
                    batch.append(notice)
                return
            self._lock_held()
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                for item in batch:
                    if not item.future.done():
                        self._fail_write(item, StoreError("store writer exited"))
                raise
            delay = min(delay * 2, _BUSY_BACKOFF_S[1])

    def _lock_held(self) -> None:
        """Open a write-lock episode, once: `db_locked_since` and one log line."""
        if self.db_locked_since is None:
            self.db_locked_since = time.time()
            log.warning("capture %s is locked by another process; writes are held "
                        "until it is released", self._db_path)

    def _sweep_refused(self, exc: BaseException) -> bool:
        """Whether `exc` is another process's write lock refusing a sweep. If so the failed
        statement's transaction is rolled back and the lock episode opened (its clearing
        sys row covers the skipped sweep)."""
        if not (isinstance(exc, sqlite3.OperationalError) and _is_busy(exc)):
            return False
        assert self._conn is not None
        with contextlib.suppress(Exception):
            self._conn.rollback()
        self._lock_held()
        return True

    def _close_lock_episode(self) -> None:
        """With a lock episode open and room to queue its closing row, take and drop the
        write lock (one 5 ms wait at most) and, if that worked, queue the row.

        The writer closes an episode on its next commit; this closes one a sweep opened on
        a board with nothing to write. The room check comes first: the row's req resets
        `db_locked_since`, so one that could not be queued would lose the episode.
        """
        assert self._conn is not None and self._queue is not None
        if self.db_locked_since is None or self._queue.full():
            return
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                return   # still held
            raise
        self._conn.rollback()
        self._queue.put_nowait(self._lock_cleared_notice())

    def still_locked(self) -> str | None:
        """What to say while another process holds the write lock, None when none does.

        Asked for a send, which would be recorded by nothing: a board with nothing to write
        can leave an episode open after the lock has gone, so it is looked at again here.
        """
        if self.db_locked_since is not None and self.writer_alive:
            self._close_lock_episode()
        return self.lock_text()

    def find_lock(self) -> str | None:
        """still_locked, for a write to the capture that must not start waiting: on a board with
        nothing to write no row has met the lock yet, so it is tried here (5 ms at most).

        It opens no episode: nothing is held up, and no commit would come to close it. So the
        time such a lock began is not known, and the text gives none.
        """
        if not self.writer_alive or self._conn is None:
            return self.still_locked()
        # No transaction of ours is open across an await, so one here was left by a statement
        # that a lock refused.
        self._conn.rollback()
        if why := self.still_locked():
            return why
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                raise
            return "the capture is locked by another process"
        self._conn.rollback()
        return None

    def lock_text(self) -> str | None:
        if self.db_locked_since is None:
            return None
        return ("the capture is locked by another process since "
                f"{time.strftime('%H:%M:%S', time.localtime(self.db_locked_since))}")

    def _lock_cleared_notice(self) -> _WriteReq:
        """The sys row closing a write-lock episode; resets `db_locked_since`."""
        since, self.db_locked_since = self.db_locked_since, None
        assert since is not None
        held = time.time() - since
        log.warning("capture %s: the other process released its lock after %.1f s",
                    self._db_path, held)
        raw = (f"storage: capture database locked by another process for {held:.1f} s "
               f"from {time.strftime('%H:%M:%S', time.localtime(since))}; writes were held "
               "meanwhile")
        req = self._write_req(ts=time.time(), port="", dir="-", chan="sys", seq=None, raw=raw)
        req.future.add_done_callback(lambda f: f.cancelled() or f.exception())
        return req

    def _check_stamp_order(self, batch: list[_WriteReq]) -> _WriteReq | None:
        """Count rows committing more than WINDOW_TS_SLACK_S behind the newest `ts` stored.

        Past the slack a `since_ts`/`last_ms` window can miss rows (see _window_id_floor),
        so an episode of such rows is announced in the capture: a sys row when the first
        commits, and one with the count when a batch commits without any. Returns the sys
        row to append to this batch, or None.
        """
        top, late, worst, low = self._top_ts, 0, 0.0, math.inf
        for item in batch:
            ts = item.row["ts"]
            low = min(low, ts)
            if ts > top:
                top = ts
            elif top - ts > WINDOW_TS_SLACK_S:
                late += 1
                worst = max(worst, top - ts)
        self._top_ts = top
        if self._last_age_sweep is not None and low < self._last_age_sweep[0]:
            # A row older than the last age sweep's cutoff (a clock stepped back, or a
            # caller's own ts): the next sweep must walk from the start to find it.
            self._last_age_sweep = None
        if late:
            starts = not self._late_rows
            self._late_rows += late
            self._late_worst = max(self._late_worst, worst)
            if not starts:
                return None
            raw = (f"storage: rows are committing up to {worst:.1f} s behind newer "
                   f"timestamps, past the {WINDOW_TS_SLACK_S:g} s window slack; time "
                   "windows (since_ts, until_ts, last_ms) that reach across them select by "
                   "a clock that went back, so they can miss rows or include rows from "
                   "before the step")
        elif self._late_rows:
            raw = (f"storage: rows are back in time order; {self._late_rows} committed up "
                   f"to {self._late_worst:.1f} s behind newer timestamps")
            self._late_rows, self._late_worst = 0, 0.0
        else:
            return None
        req = self._write_req(ts=time.time(), port="", dir="-", chan="sys", seq=None,
                              raw=raw)
        # Nobody awaits it; retrieve a failure so asyncio does not log it as unhandled.
        req.future.add_done_callback(lambda f: f.cancelled() or f.exception())
        return req

    def _insert_batch(self, batch: list[_WriteReq]) -> None:
        """Insert a whole batch as one statement per table, filling in each row's id.

        The daemon is the sole writer of this database (SPEC 3.5), so it owns the `lines`
        id sequence and takes the next id in Python rather than reading `lastrowid` back
        per row. That is what makes the batch expressible as three `executemany` calls
        instead of one `execute` per line (plus one per can/plot child) - the largest
        single cost of capture once commits were batched.

        If the sequence is ever wrong - another process wrote to the same file - the
        primary-key collision surfaces as an exception here and the caller falls back to
        `_insert_individually`, which resyncs the counter first.
        """
        assert self._conn is not None
        first = self._next_id
        line_rows = []
        can_rows = []
        plot_rows = []
        for i, item in enumerate(batch):
            line_id = first + i
            r = item.row
            r["id"] = line_id
            line_rows.append(
                (line_id, r["ts"], r["port"], r["dir"], r["chan"], r["seq"], r["raw"])
            )
            for tick_ms, sid, name, value in item.plot or ():
                plot_rows.append((line_id, tick_ms, sid, name, value))
            can = item.can
            if can is not None:
                can_rows.append(
                    (line_id, can["tick_ms"], can["bus"], can["can_id"], int(can["ext"]),
                     int(can["rtr"]), can["dlc"], can["data"])
                )
        self._conn.executemany(
            "INSERT INTO lines(id, ts, port, dir, chan, seq, raw) VALUES(?,?,?,?,?,?,?)",
            line_rows,
        )
        if plot_rows:
            self._conn.executemany(
                "INSERT INTO plot_points(line_id, tick_ms, sid, name, value) VALUES(?,?,?,?,?)",
                plot_rows,
            )
        if can_rows:
            self._conn.executemany(
                "INSERT INTO can_frames(line_id, tick_ms, bus, can_id, ext, rtr, dlc, data) "
                "VALUES(?,?,?,?,?,?,?,?)",
                can_rows,
            )
        self._next_id = first + len(batch)

    def _insert_individually(
        self, batch: list[_WriteReq]
    ) -> list[tuple[_WriteReq, dict[str, Any] | None, Exception | None]]:
        """Fallback for a batch that would not go in as one statement: one row at a time.

        Each row is inserted on its own so a single bad one (a CHECK violation, a duplicate
        id) fails alone. Ids still come from the daemon's sequence, resynced first so a
        foreign row cannot collide again. A failure that rolls the transaction back fails
        every row inserted before it too: they are not there to commit.
        """
        self._resync_next_id()
        results: list[tuple[_WriteReq, dict[str, Any] | None, Exception | None]] = []
        for item in batch:
            try:
                row = self._insert(self._next_id, item.row, item.can, item.plot)
                self._next_id += 1
                results.append((item, row, None))
            except Exception as exc:  # one bad insert must not lose the others
                log.warning("line insert failed: %s", exc)
                assert self._conn is not None
                if not self._conn.in_transaction:
                    # SQLite rolled the transaction back by itself (database full, I/O
                    # error), and the rows inserted before this one went with it.
                    self._ids_unmarked = True
                    results = [(it, None, exc if err is None else err)
                               for it, _row, err in results]
                results.append((item, None, exc))
        return results

    def _mark_ids(self) -> None:
        """Record where the id sequence stands, once ids were spent on rows that are not
        stored. `max_id()` has handed them out as newest, and a restart seeds the sequence
        from the rows it finds: without the record it gave them to new lines, under the same
        capture identity, and a `since_id` cursor taken before the restart missed those.

        Tried after the next commit, on the maintenance tick and at stop, until it lands."""
        if not self._ids_unmarked or self._conn is None:
            return
        try:
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('next_id', ?)",
                               (str(self._next_id),))
            self._conn.commit()
        except sqlite3.Error as exc:
            log.debug("id sequence not recorded yet: %s", exc)
            with contextlib.suppress(sqlite3.Error):
                self._conn.rollback()
            return
        self._ids_unmarked = False

    def _resync_next_id(self) -> None:
        """Move the id sequence past any row another writer put in the file. Never down.

        SQLite's MAX(id) drops when the newest rows are deleted, and ids above it may
        already be in clients' hands (`max_id()` answers from this sequence) or inside a
        session's span; handing them out again put new lines where clients and sessions
        expected the old ones. Sessions take their ids from this sequence, so it is past
        theirs already (start() seeds it past them).
        """
        assert self._conn is not None
        self._next_id = max(self._next_id, self._max_id_sql(self._conn) + 1)

    def _insert(
        self,
        line_id: int,
        row: dict[str, Any],
        can: dict[str, Any] | None,
        plot: list[p.PlotPoint] | None = None,
    ) -> dict[str, Any]:
        """Insert one line (+ optional can/plot rows) under `line_id`.

        If a can/plot child insert fails, the freshly inserted line row is deleted
        again so the batch commit cannot persist an orphan line.
        """
        assert self._conn is not None
        self._conn.execute(
            "INSERT INTO lines(id, ts, port, dir, chan, seq, raw) VALUES(?,?,?,?,?,?,?)",
            (line_id, row["ts"], row["port"], row["dir"], row["chan"], row["seq"], row["raw"]),
        )
        try:
            self._insert_children(line_id, can, plot)
        except Exception:
            # Unless the failure rolled the transaction back, line row included: a DELETE
            # would then open a new one, and hide the rollback from _insert_individually.
            if self._conn.in_transaction:
                with contextlib.suppress(Exception):
                    self._conn.execute("DELETE FROM lines WHERE id = ?", (line_id,))
            raise
        row["id"] = line_id
        return row

    def _insert_children(
        self,
        line_id: int,
        can: dict[str, Any] | None,
        plot: list[p.PlotPoint] | None,
    ) -> None:
        assert self._conn is not None
        if plot:
            self._conn.executemany(
                "INSERT INTO plot_points(line_id, tick_ms, sid, name, value) VALUES(?,?,?,?,?)",
                [(line_id, *pt) for pt in plot],
            )
        if can is not None:
            self._conn.execute(
                "INSERT INTO can_frames(line_id, tick_ms, bus, can_id, ext, rtr, dlc, data) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    line_id,
                    can["tick_ms"],
                    can["bus"],
                    can["can_id"],
                    int(can["ext"]),
                    int(can["rtr"]),
                    can["dlc"],
                    can["data"],
                ),
            )

    def _write_req(
        self,
        *,
        ts: float,
        port: str,
        dir: str,
        chan: str,
        seq: int | None,
        raw: str,
        can: dict[str, Any] | None = None,
        plot: list[p.PlotPoint] | None = None,
    ) -> _WriteReq:
        assert self._queue is not None
        if not self.writer_alive:
            # A dead writer never drains the queue, so the future below would never
            # resolve: every caller (including the lifespan's own shutdown rows, awaited
            # under a suppress that cannot catch a hang) would block forever. Fail fast
            # instead, so the failure is visible and shutdown still completes. The refusal
            # is counted like any other lost line: `write_errors` is what /status offers as
            # "lines handed to the capture and not stored", and a dead writer is the state
            # it exists to reveal.
            exc = StoreError("store writer is not running")
            self._fail_write(None, exc)
            raise exc
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        # One stored row is one line, and every write path converges here (serial rx,
        # POST /marker, the tx echo of a send). A `raw` carrying CR or LF renders as two
        # lines in a text or csv export and is counted as two, so the row count and the
        # file disagree about how much was captured. Folded to a space rather than
        # dropped, so the text either side stays separated.
        raw = fold_breaks(raw)
        # `id` is filled in by the writer; it leads so the row serializes in schema order.
        row = {"id": None, "ts": ts, "port": port, "dir": dir, "chan": chan,
               "seq": seq, "raw": raw}
        return _WriteReq(row=row, can=can, plot=plot, future=fut)

    def submit_line_nowait(self, **kwargs: Any) -> asyncio.Future:
        """Queue a line without suspending; raises `asyncio.QueueFull` when there is no room.

        The ingest fast path: a coroutine per line cost a wakeup and a frame for a put that
        never suspends while the queue has room. Callers fall back to `submit_line` on
        QueueFull, which is where the backpressure lives.
        """
        req = self._write_req(**kwargs)
        assert self._queue is not None
        self._queue.put_nowait(req)
        return req.future

    async def submit_line(self, **kwargs: Any) -> asyncio.Future:
        """Queue a line for the writer and return the future carrying its stored row.

        This is `add_line` without the await, so a caller holding a whole burst can queue
        every line before yielding. That is what lets the writer batch them: awaiting each
        row before queueing the next leaves the writer's queue with one item at a time, so
        the batching loop in `_writer` degenerates into a commit (and a loop wakeup) per
        line, which at a few thousand lines a second dominates the cost of capture.

        Only a full queue suspends (`put_nowait` first), so a burst that fits is queued
        without an intervening loop iteration. Keyword-only: ts, port, dir, chan, seq, raw,
        and optional can/plot (see `_write_req`).
        """
        req = self._write_req(**kwargs)
        assert self._queue is not None
        try:
            self._queue.put_nowait(req)
        except asyncio.QueueFull:
            await self._queue.put(req)
        return req.future

    async def add_line(self, **kwargs: Any) -> dict[str, Any]:
        """Enqueue a line and return the stored row (with its id): `submit_line` + await.

        The caller waits for this row, so no commit hold is spent on it (see _commit_hold).
        """
        fut = await self.submit_line(**kwargs)
        self.hurry()
        return await fut

    def hurry(self) -> None:
        """The caller waits for a row it has queued: commit it without a hold."""
        self._hurry.set()

    @contextlib.contextmanager
    def no_hold(self) -> Iterator[None]:
        """While entered, the writer holds no commit (see _commit_hold) and ends a running
        hold: for rows that wait where the write queue does not show them."""
        self._no_hold += 1
        self._hurry.set()
        try:
            yield
        finally:
            self._no_hold -= 1

    async def drain_writes(self) -> None:
        """Wait until every line queued before this call has been written and given its id.

        `submit_line` returns before the writer has seen the line, so up to
        `_WRITE_QUEUE_MAX` lines can be waiting for an id at any moment. Anything reading
        `_next_id` as "the id the next captured line will take" needs those assigned first;
        `replace_session` and `_open_auto_locked` are the callers.

        A no-op with no writer running: nothing can be pending then, and the barrier would
        never be resolved.
        """
        if self._queue is None or not self.writer_alive:
            return
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._queue.put(_Drain(future=fut))
        self.hurry()
        await fut

    def barrier(self) -> asyncio.Future | None:
        """drain_writes without the wait: a future for the newest id once every row queued
        before this call is written. A row queued later gets an id above it, and no row is
        broadcast from behind the barrier before the future is done. None with no writer
        running or no room in the queue."""
        if self._queue is None or not self.writer_alive or self._queue.full():
            return None
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(_Drain(future=fut))
        self.hurry()
        return fut

    # -- WebSocket fan-out ------------------------------------------------------------

    def subscribe(
        self, port_filter: str | None = None, maxsize: int = 2000, as_json: bool = False,
        own_rows: bool = True,
    ) -> asyncio.Queue:
        """A queue fed every committed row: dicts, or with `as_json` each row's JSON text.
        A `port_filter` feed also carries port '' rows unless `own_rows` is False
        (see _port_rows)."""
        if self._subscribers_closed:
            raise StoreError(SUBSCRIBERS_CLOSED_MSG)
        if len(self._subscribers) >= MAX_SUBSCRIBERS:
            raise StoreError(f"too many subscribers (max {MAX_SUBSCRIBERS})")
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subscribers[q] = (port_filter, own_rows and bool(port_filter))
        self._sub_dropped[q] = 0
        if as_json:
            self._json_subs.add(q)
        return q

    @property
    def subscribers_closed(self) -> bool:
        """True once stop_subscribers has run: `subscribe` refuses for shutdown, not the cap."""
        return self._subscribers_closed

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.pop(q, None)
        self._sub_dropped.pop(q, None)
        self._json_subs.discard(q)
        self._shed_capture.pop(q, None)

    def take_dropped(self, q: asyncio.Queue) -> int:
        """Rows dropped for this subscriber since the last call, and reset.

        The feed sheds the oldest row rather than blocking the writer, which is right, but
        it did so silently: a subscriber that stopped reading for 60 s lost 36.7% of the
        span while `connected` stayed true and `rx_dropped` stayed 0, and the web UI builds
        its plots from this stream, so the chart simply had holes. The count is handed to
        the pump so the gap is announced in-band; an id gap alone cannot be inferred by the
        client, because `port=` filtering makes gaps legitimate.
        """
        n = self._sub_dropped.get(q, 0)
        if n:
            self._sub_dropped[q] = 0
        return n

    def take_shed_capture(self, q: asyncio.Queue) -> str | None:
        """The capture change shed from this queue since the last call, or None; and reset.

        A queue sheds its oldest item, so a change shed that way had nothing older left
        behind it: every item still queued belongs to the capture it named, and the pump
        names that capture ahead of all of them.
        """
        return self._shed_capture.pop(q, None)

    def _queue_capture_mark(self) -> None:
        """Queue the new capture identity to every /ws subscriber, after the rows it ends."""
        if self._subscribers_closed:
            return
        mark = CaptureMark(self._capture_id)
        for q in self._json_subs:
            if q.full():
                self._shed_oldest(q)
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(mark)

    def _shed_oldest(self, q: asyncio.Queue) -> None:
        """Drop the oldest item of a full queue: a row is counted for the gap notice, a
        capture change is handed to the pump (take_shed_capture), since it is no line."""
        try:
            item = q.get_nowait()
        except asyncio.QueueEmpty:
            return
        if isinstance(item, CaptureMark):
            self._shed_capture[q] = item.capture
            return
        self._sub_dropped[q] = self._sub_dropped.get(q, 0) + 1
        self.ws_dropped += 1

    def _broadcast(self, row: dict[str, Any]) -> None:
        self._broadcast_batch([row])

    def _broadcast_batch(self, rows: list[dict[str, Any]]) -> None:
        """Fan one committed batch out to every subscriber, walking the subscribers once.

        The row dicts are shared by every queue they land in (and by the caller's future):
        subscribers read them and must never mutate them.
        """
        if not self._subscribers or not rows or self._subscribers_closed:
            return
        texts: list[str] | None = None
        for q, (port_filter, own) in self._subscribers.items():  # no awaits: no copy needed
            as_json = q in self._json_subs
            if as_json and texts is None:
                texts = [json.dumps(r, separators=(",", ":")) for r in rows]
            for i, row in enumerate(rows):
                if port_filter is not None and row["port"] != port_filter and not (
                    own and row["port"] == ""
                ):
                    continue
                item: Any = texts[i] if as_json else row
                if q.full():  # slow consumer: drop the oldest, never block the writer
                    self._shed_oldest(q)
                try:
                    q.put_nowait(item)
                except asyncio.QueueFull:
                    pass

    # -- sessions ---------------------------------------------------------------------
    #
    # The session table is written directly on the loop connection rather than through the
    # write queue. That is safe because the writer's insert-and-commit block contains no
    # await, so it can never be interleaved with these calls; and it is necessary because
    # a session's boundary marker has to be able to see the row it belongs to.

    _SESSION_COLS = "id, name, note, started_ts, ended_ts, start_id, end_id, auto"

    @staticmethod
    def _session_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        out["auto"] = bool(out.get("auto"))   # SQLite has no bool; clients get a real one
        if "trimmed" in out:
            out["trimmed"] = bool(out["trimmed"])
        return out

    def active_session(self) -> dict[str, Any] | None:
        """The running session (the one with no end), or None. None once the capture has
        failed (`capture_error`), whose connection is closed."""
        assert self._conn is not None
        if self.capture_error is not None:
            return None
        row = self._conn.execute(
            f"SELECT {self._SESSION_COLS} FROM sessions WHERE ended_ts IS NULL "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return self._session_dict(row)

    def _max_session_ref_id(self) -> int:
        """The highest `lines.id` any stored session still refers to (0 if none do)."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT MAX(MAX(COALESCE(start_id, 0), COALESCE(end_id, 0))) FROM sessions"
        ).fetchone()
        return int(row[0] or 0)

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        """Look up a session by id alone, with no fallback to a name match.

        Callers that act destructively on the row they get back must use this rather than
        resolve_session(): the name fallback means a lookup for a missing id can return a
        session merely *named* that number, which is not what "delete session 99" asks for.
        """
        assert self._conn is not None
        row = self._conn.execute(
            f"SELECT {self._SESSION_COLS} FROM sessions WHERE id = ?", (int(session_id),)
        ).fetchone()
        return self._session_dict(row)

    def resolve_session(self, ref: str) -> dict[str, Any] | None:
        """Look up a session by id (`4` or `id:4`) or by name (the newest match wins).

        A number that is one session's id and another's name raises AmbiguousSession, since a
        purge or a verdict over the wrong one of them goes unnoticed. New sessions cannot take
        such a name (`session_name_refusal`), older captures hold them.
        """
        assert self._conn is not None
        # is_decimal_token(), not isdigit() or isdecimal(). isdigit() is true for e.g. "²",
        # which int() rejects with ValueError - so a session named "²" crashed the lookup
        # instead of falling through to the name branch that would have found it. isdecimal()
        # has both halves of that same problem: it is true for other scripts' digits, which
        # int() silently converts (a session named "٣" resolved to session id 3), and it
        # bounds the length not at all, so a 5000-digit ref raised past CPython's conversion
        # limit - a 500 with a traceback on /sessions/{ref}/export and on every endpoint
        # taking session=.
        digits = ref.removeprefix(SESSION_ID_PREFIX)
        by_id = None
        if p.is_decimal_token(digits) and int(digits) <= _MAX_LINE_ID:   # else no id
            by_id = self.get_session(int(digits))
        if digits != ref and p.is_decimal_token(digits):
            return by_id
        by_name = self._session_dict(self._conn.execute(
            f"SELECT {self._SESSION_COLS} FROM sessions WHERE name = ? ORDER BY id DESC LIMIT 1",
            (ref,),
        ).fetchone())
        if by_id is None or by_name is None or by_id["id"] == by_name["id"]:
            return by_id or by_name
        raise AmbiguousSession(
            f"session {ref} is ambiguous: it is the id of session {by_id['id']} "
            f"({one_line(by_id['name'][:80])}) and the name of session {by_name['id']}; give "
            f"{SESSION_ID_PREFIX}{by_id['id']} or {SESSION_ID_PREFIX}{by_name['id']}")

    def session_trimmed(self, session: dict[str, Any]) -> bool:
        """Whether retention, the size cap or a purge took this session's oldest lines.

        Its first line is its start marker, so a missing one is the test. Not "the capture's
        lowest id is above it": age expiry deletes around the protected sessions, so an older
        protected run can outlive the start of a newer one.
        """
        assert self._conn is not None
        return self._conn.execute(
            "SELECT 1 FROM lines WHERE id = ?", (session["start_id"],)
        ).fetchone() is None

    def trimmed_above(self, since_id: int) -> bool:
        """Whether lines just above `since_id` are gone (retention, the size cap, a purge).

        The next id is unused only when its line was deleted, or never stored (a refused
        commit), so a missing next line is the test. 0 or less names no line: it asks for
        whatever is stored.
        """
        assert self._conn is not None
        return 0 < since_id < self.max_id() and self._conn.execute(
            "SELECT 1 FROM lines WHERE id = ?", (since_id + 1,)
        ).fetchone() is None

    def list_sessions(
        self, limit: int = 50, conn: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        """Recent sessions, newest first, each with the number of lines still stored.

        The count is computed rather than remembered because retention (and the size cap)
        remove a session's lines out from under it; a finished run that has aged out reads
        as 0 lines instead of claiming rows that are gone.

        Both ends of each count must be a plain comparison against `l.id`, so the planner
        seeks to `end_id` instead of scanning to the end of the table (see _MAX_LINE_ID);
        this runs once per listed session, and `limit` reaches 1000 - hence
        `list_sessions_safe`, which is what a request handler should call.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        limit = max(0, min(int(limit), 1000))
        rows = c.execute(SESSION_LIST_SQL, (limit,)).fetchall()
        return [self._session_dict(r) for r in rows]

    async def list_sessions_safe(self, limit: int = 50) -> list[dict[str, Any]]:
        """list_sessions, off the loop (see _offload).

        Sargable at both ends, and still O(lines in the span): the count steps every id in
        each session's range, 135 ms for one session over 1M lines, times up to `limit`
        sessions, from a GET the web UI issues on a timer.
        """
        return await self._offload(self.list_sessions, limit=limit)

    async def start_session(
        self, name: str, note: str = "", auto: bool = False
    ) -> dict[str, Any]:
        """replace_session, for a caller with no use for the session it closed."""
        return (await self.replace_session(name, note, auto))[0]

    async def replace_session(
        self, name: str, note: str = "", auto: bool = False
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Open a session, closing any running one first. Returns (new, closed or None).

        Closing one opens the new one at its `end_id + 1`, so the two abut: the lines
        committed while the end marker was written belong to the new run, not to neither.
        With none running, `start_id` is the id the next stored line will take, after the
        write queue is drained (`_next_id` only counts lines the writer has given ids, and
        a queued backlog would otherwise land inside the new session).

        `auto` marks a session the daemon opened for its own run rather than one someone
        named. The two are stored identically and both count towards the retention floor;
        the flag exists so the UI can keep offering "start a run" while one is open, and so
        an empty one can be dropped on close (see `stop_session`).

        Runs under `_session_lock`, so a second start cannot enter while this one is
        suspended writing the previous session's end marker.
        """
        async with self._session_lock:
            closed = await self._stop_session_locked()
            if closed is not None:
                return await self._open_session_locked(
                    name, note, auto, closed["end_id"] + 1), closed
            await self.drain_writes()
            return await self._open_session_locked(name, note, auto, self._next_id), None

    async def open_auto_session(self, name: str) -> None:
        """Open an automatic session, unless one runs once every session change ahead of this
        call is through: a named one being started must not be closed by it."""
        async with self._session_lock:
            await self._open_auto_locked(name)

    async def remove_session(self, session_id: int, reopen_auto: str | None = None) -> None:
        """delete_session, not while another session change is in the middle of closing it, and
        with none left running an automatic one named `reopen_auto`."""
        async with self._session_lock:
            self.delete_session(session_id)
            if reopen_auto is not None:
                await self._open_auto_locked(reopen_auto)

    async def _open_auto_locked(self, name: str) -> None:
        if self.active_session() is None:
            await self.drain_writes()
            await self._open_session_locked(name, "", True, self._next_id)

    async def _open_session_locked(
        self, name: str, note: str, auto: bool, start_id: int
    ) -> dict[str, Any]:
        """Insert the session row and its start marker; `_session_lock` is held."""
        assert self._conn is not None
        cur = self._conn.execute(
            "INSERT INTO sessions(name, note, started_ts, start_id, auto) VALUES(?,?,?,?,?)",
            (name, note, time.time(), start_id, int(bool(auto))),
        )
        self._conn.commit()
        session_id = cur.lastrowid
        # A marker, not a sys row: the UI draws markers as a full-width divider, which
        # is exactly how a run boundary should read in the terminal.
        await self.add_line(
            ts=time.time(), port="", dir="-", chan="marker", seq=None,
            raw=f"session start: {name}" + (f" ({note})" if note else ""),
        )
        assert session_id is not None
        return self.get_session(session_id) or {}

    async def stop_session(
        self, reopen_auto: str | None = None, only_id: int | None = None
    ) -> dict[str, Any] | None:
        """Close the running session, if any, and return it. Idempotent.

        `only_id` leaves any other session running and returns None. Checked under the lock,
        so a start that gets in after the caller looked is not stopped in its place.

        An automatic session that captured no device traffic is dropped rather than kept:
        a daemon started and stopped without a board attached is not a run, and a list
        full of those would bury the ones that are. Its lines stay in the capture; only
        the label goes.

        `reopen_auto` names an automatic session to open at the closed one's `end_id + 1`
        under the same lock hold, so the two abut as they do in `start_session`.
        """
        async with self._session_lock:
            if only_id is not None:
                active = self.active_session()
                if active is None or active["id"] != only_id:
                    return None
            closed = await self._stop_session_locked()
            if closed is not None and reopen_auto is not None:
                await self._open_session_locked(reopen_auto, "", True, closed["end_id"] + 1)
            return closed

    async def _stop_session_locked(self) -> dict[str, Any] | None:
        """stop_session's body, with `_session_lock` already held by the caller."""
        assert self._conn is not None
        session = self.active_session()
        if session is None:
            return None
        # Write the closing marker first so it falls inside the session it closes.
        row = await self.add_line(
            ts=time.time(), port="", dir="-", chan="marker", seq=None,
            raw=f"session end: {session['name']}",
        )
        self._conn.execute(
            "UPDATE sessions SET ended_ts = ?, end_id = ? WHERE id = ?",
            (time.time(), row["id"], session["id"]),
        )
        self._conn.commit()
        closed = self.get_session(session["id"])
        if closed is not None and closed["auto"] and not self._captured_traffic(closed):
            self.delete_session(closed["id"])
        return closed

    def _captured_traffic(self, session: dict[str, Any]) -> bool:
        """Did this session record anything from a device?

        Sys rows, and the markers the daemon or a client wrote (`dir` '-': its own
        start/stop rows, the session's own boundaries, `POST /marker`), are the host
        talking to itself and do not make a run. A firmware `!m` marker is not: it
        arrives on `dir` 'rx' like any other device line, and for a board whose only
        instrumentation is markers it may be the sole traffic of a real run.
        """
        assert self._conn is not None
        start_id, end_id = self.session_span(session)
        row = self._conn.execute(
            "SELECT 1 FROM lines WHERE id >= ? AND id <= ? "
            "AND (chan IN ('debug','resp','event') OR (chan = 'marker' AND dir = 'rx')) "
            "LIMIT 1",
            (start_id, end_id),
        ).fetchone()
        return row is not None

    def delete_session(self, session_id: int) -> bool:
        """Forget a session label. The captured lines themselves are untouched."""
        assert self._conn is not None
        cur = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def export_session_db(
        self, dest_path: str, *, id_from: int, id_to: int | None, session: dict[str, Any],
        on_open: Callable[[sqlite3.Connection], None] | None = None, def_lookback: int = 0,
    ) -> int:
        """Copy one session's span into a standalone capture database. Returns line count.

        Blocking: call from a worker thread. The copy runs on its own connection with the
        live capture ATTACHed read-only, so it never touches the loop connection (which
        sqlite3 would refuse from another thread anyway), and it is a plain
        `INSERT ... SELECT` per table rather than a row-at-a-time transfer.

        `id_to` is None for a session that is still running; the span then ends at the
        last line captured when the copy starts.

        The result is a normal MCUscope capture file, not a bespoke archive format: name it
        as `storage.db_path` in a config file for `mcuscoped --config` (or open it with any
        SQLite tool) and every query works unchanged. The session row is carried across with
        its ids intact, so `--session` still scopes correctly inside the copy.

        The `!pd` rows in force as the span starts, at most `def_lookback` ids before it, come
        too: a definition is declared before the session as often as in it, and without it the
        copy decodes nothing until the next rebroadcast. They lie outside the session, so no
        read of it shows or counts them, and they are not in the count returned.

        `on_open` receives the copy's connection before any SQL, so a caller that abandons
        the export can stop it from another thread (the copy then raises). A progress
        handler does it; an `interrupt()` made between two statements is lost.
        """
        conn = sqlite3.connect(dest_path)
        try:
            if on_open is not None:
                on_open(conn)
            conn.executescript(SCHEMA)
            # Plain path, not a `file:...?mode=ro` URI: URI filenames in ATTACH depend on a
            # connection flag and on platform-specific path escaping, which is exactly the
            # kind of thing that works on Linux and breaks on Windows. The live capture is
            # only ever read here (every statement below writes to main), and WAL lets this
            # reader run without blocking the daemon's writer.
            self._check_path()
            conn.execute("ATTACH DATABASE ? AS src", (self._db_path,))
            try:
                # A running session has no end_id yet, so its upper bound is "everything
                # captured so far". Read that through `src` on this connection: max_id()
                # goes through the loop-thread connection, and this method runs on a
                # worker thread, so calling it here raised sqlite3.ProgrammingError and
                # every export of an *open* session - which includes the automatic one
                # the daemon always has running - answered 400. The existing tests all
                # stopped the session first, so the whole branch was uncovered.
                hi = id_to
                if hi is None:
                    hi = conn.execute("SELECT MAX(id) FROM src.lines").fetchone()[0] or 0
                cur = conn.execute(
                    "INSERT INTO lines SELECT id, ts, port, dir, chan, seq, raw FROM src.lines "
                    "WHERE id >= ? AND id <= ?",
                    (id_from, hi),
                )
                copied = cur.rowcount
                self._copy_plot_defs(conn, id_from, def_lookback)
                conn.execute(
                    "INSERT INTO can_frames(line_id, tick_ms, bus, can_id, ext, rtr, dlc, data) "
                    "SELECT line_id, tick_ms, bus, can_id, ext, rtr, dlc, data "
                    "FROM src.can_frames WHERE line_id >= ? AND line_id <= ?",
                    (id_from, hi),
                )
                conn.execute(
                    "INSERT INTO plot_points SELECT line_id, tick_ms, sid, name, value "
                    "FROM src.plot_points WHERE line_id >= ? AND line_id <= ?",
                    (id_from, hi),
                )
                conn.execute(
                    "INSERT INTO sessions"
                    "(id, name, note, started_ts, ended_ts, start_id, end_id, auto) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        session["id"], session["name"], session["note"], session["started_ts"],
                        session["ended_ts"], session["start_id"], session["end_id"],
                        int(bool(session.get("auto"))),
                    ),
                )
                conn.commit()
            finally:
                # DETACH inside an open transaction raises, which would mask whatever the
                # INSERT above failed with. Roll back first, suppressed: there is nothing
                # to roll back on the success path.
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
                conn.execute("DETACH DATABASE src")
            return max(0, copied)
        finally:
            conn.close()

    @staticmethod
    def _copy_plot_defs(conn: sqlite3.Connection, id_from: int, lookback: int) -> None:
        """export_session_db's definitions: the newest valid `!pd` per (port, sid) before the
        span, of the ports with a line in it (another would read as a board of the run)."""
        decs: dict[str, p.PlotDecoder] = {}
        rows = conn.execute(
            "SELECT l.id, l.port, l.raw FROM src.lines l WHERE l.id >= ? AND l.id < ? "
            "AND l.chan = 'event' AND l.raw GLOB '!pd *' "
            "AND EXISTS (SELECT 1 FROM main.lines m WHERE m.port = l.port AND m.id >= ?) "
            "ORDER BY l.id DESC", (id_from - lookback, id_from, id_from)).fetchall()
        in_force = [line_id for line_id, port, raw in rows
                    if decs.setdefault(port, p.PlotDecoder()).learn(raw, keep_existing=True)]
        conn.executemany(
            "INSERT INTO lines SELECT id, ts, port, dir, chan, seq, raw FROM src.lines "
            "WHERE id = ?", [(line_id,) for line_id in in_force])

    # -- reads ------------------------------------------------------------------------

    @property
    def capture_id(self) -> str:
        """Identity of this id space (SPEC 3.4). Changes only when ids can be reused."""
        return self._capture_id

    def _new_capture(self) -> None:
        assert self._conn is not None
        self._capture_id = _mint_capture_id()
        self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('capture', ?)",
                           (self._capture_id,))
        self._conn.commit()
        self._queue_capture_mark()
        log.warning("storage: the highest line id was deleted; capture identity is now %s",
                    self._capture_id)

    def _delete_lines(self, select_ids: str, params: tuple[Any, ...]) -> int:
        """Delete the lines `select_ids` selects (one chunk), commit, return the count.

        Every lines delete goes through here, because deleting the highest id changes what
        a client's ids mean: its dedup watermark then discards the new capture as
        duplicates. So that case, and only that case, mints a new capture identity, which
        every client reads as "drop what you hold and re-seed". Trimming the oldest end -
        retention, the size cap - leaves the maximum alone and is not a reset.

        The cascaded plot points are taken off the plot summary here, from an aggregate
        over the chunk's own points, so a delete costs O(chunk) rather than a rebuild.
        """
        assert self._conn is not None
        t0 = time.perf_counter()
        max_before = self._max_id_sql(self._conn)
        gone = self._plot_points_in(select_ids, params)
        cur = self._conn.execute(f"DELETE FROM lines WHERE id IN ({select_ids})", params)
        self._conn.commit()
        if cur.rowcount:
            self._forget_plot_points(gone)
            if self._max_id_sql(self._conn) < max_before:
                self._new_capture()
            # The newest rows may have gone (a purge after a clock step back); a stale
            # `_top_ts` would count every in-order row after it as late.
            self._top_ts = self._conn.execute("SELECT MAX(ts) FROM lines").fetchone()[0] or 0.0
        if cur.rowcount >= _RETENTION_CHUNK_MIN:   # a remnant says little about the cost a row
            took = max(time.perf_counter() - t0, 1e-6)
            self._chunk = int(cur.rowcount * _RETENTION_CHUNK_S / took)
        return cur.rowcount

    def _chunk_rows(self) -> int:
        """How many rows the next delete chunk takes (see _RETENTION_CHUNK_S)."""
        return min(max(self._chunk, _RETENTION_CHUNK_MIN), _RETENTION_CHUNK)

    def _plot_points_in(
        self, select_ids: str, params: tuple[Any, ...]
    ) -> list[tuple[str, str, int, int]] | None:
        """(port, name, count, newest line_id) of the plot points on the selected lines.

        None when the summary is being rebuilt or is due for one: the delete then only
        marks it dirty.
        """
        assert self._conn is not None
        if self._plot_dirty or self._plot_lock.locked():
            return None
        return self._conn.execute(
            "SELECT li.port, pp.name, COUNT(*), MAX(pp.line_id) "
            "FROM plot_points pp CROSS JOIN lines li ON li.id = pp.line_id "
            f"WHERE pp.line_id IN ({select_ids}) GROUP BY li.port, pp.name",
            params,
        ).fetchall()

    def _forget_plot_points(self, gone: list[tuple[str, str, int, int]] | None) -> None:
        """Take deleted plot points off the summary (see _plot_points_in)."""
        if gone is None:
            self._plot_dirty = True
            return
        for port, name, count, newest in gone:
            stat = self._plot_summary.get((port, name))
            if stat is None:
                continue
            stat.count -= count
            if stat.count <= 0:
                del self._plot_summary[(port, name)]
                self._plot_counts = None
            elif newest >= stat.last_line_id:
                # The channel's latest sample went and older ones remain (a purge of a
                # middle range): which is now latest takes a scan.
                self._plot_dirty = True

    def min_id(self) -> int | None:
        """The oldest stored line's id, None in an empty capture."""
        assert self._conn is not None
        return self._conn.execute("SELECT MIN(id) FROM lines").fetchone()[0]

    def max_id(self, conn: sqlite3.Connection | None = None) -> int:
        """The newest line id. Answered from the writer's own sequence while it runs.

        The writer allocates every id (see _insert_batch) and commits with no await in
        between, so at any point the loop can observe, `_next_id - 1` is the highest id
        committed. Deleting the top of the capture is the one case the two differ, and
        `_delete_lines` reads SQL for exactly that comparison.
        """
        if conn is None and self.writer_alive:
            return self._next_id - 1
        return self._max_id_sql(conn if conn is not None else self._conn)

    def max_queued_id(self) -> int:
        """The highest id a row already handed to the writer can be given."""
        queued = self._queue.qsize() if self._queue is not None else 0
        return self.max_id() + queued + self._in_hand

    @staticmethod
    def _max_id_sql(c: sqlite3.Connection | None) -> int:
        assert c is not None
        row = c.execute("SELECT MAX(id) AS m FROM lines").fetchone()
        return row["m"] or 0

    def session_span(
        self, session: Any, conn: sqlite3.Connection | None = None
    ) -> tuple[int, int]:
        """A session's inclusive id bounds. One still running ends at the newest line.

        `export_session_db` deliberately does not use this: it runs on a worker thread
        against an ATTACHed database, where this connection is unusable and the bound has
        to come from `src.lines` (see the comment there).
        """
        end_id = session["end_id"]
        return session["start_id"], self.max_id(conn) if end_id is None else end_id

    def _window_anchor(self, id_to: int | None, conn: sqlite3.Connection | None = None) -> float:
        """The `ts` a time-floored window ends at, and a `last_ms` one is measured back from:
        that of the newest line at or below `id_to`, else now.

        Normally now. But when an upper id bound is in force - a paused surface exporting
        what it shows, or a session that has ended - "the last 30 seconds" means the 30
        seconds ending at that bound, not the 30 ending at this request. Intersecting a
        frozen id range with a now-anchored window returns almost nothing: a chart paused
        40 s ago asked for rows [3,4,5,6] and got [6].

        One primary-key seek (`SEARCH lines USING INTEGER PRIMARY KEY (rowid<?)`), so it
        costs nothing on the hot path. A bound below every stored id leaves the window
        empty either way, since no row satisfies the id filter.

        `_window_terms` caps the window at this plus WINDOW_TS_SLACK_S, so rows stamped
        ahead of it (a clock stepped back since) are not "the last N ms".
        """
        anchor = None if id_to is None else self.newest_ts_at_or_below(id_to, conn)
        return time.time() if anchor is None else anchor

    def newest_ts_at_or_below(
        self, id_to: int, conn: sqlite3.Connection | None = None
    ) -> float | None:
        """The `ts` of the highest-id line at or below `id_to`, or None. One primary-key seek."""
        c = conn if conn is not None else self._conn
        assert c is not None
        row = c.execute(
            "SELECT ts FROM lines WHERE id <= ? ORDER BY id DESC LIMIT 1", (id_to,)
        ).fetchone()
        return row[0] if row else None

    def _window_terms(
        self,
        *,
        id_from: int | None = None,
        id_to: int | None = None,
        port: str | None = None,
        chans: list[str] | None = None,
        dir: str | None = None,
        last_ms: float | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
        conn: sqlite3.Connection | None = None,
        id_col: str = "id",
        port_col: str = "port",
        ts_col: str = "ts",
        own_rows: bool = False,
    ) -> tuple[list[str], list[Any]]:
        """The id/port/chan/time predicates every read over a capture window shares.

        Parameterised by column because the same window is expressed against `lines`
        (`id`, `port`, `ts`) and against a join (`cf.line_id`, `l.port`, `l.ts`). Five
        reads share it, and share with it that `last_ms` is anchored through `_window_anchor`
        rather than at `now`: forgetting that is silent, since the query still runs and just
        returns almost nothing whenever an upper id bound is in force.

        `floor_ts` is a `last_ms` window already resolved to its inclusive floor, for a
        caller whose `id_to` is its own freeze rather than a bound the request gave. Both
        forms also take a ceiling (see _window_anchor). `ceil_ts` is the anchor that floor
        was measured from: a freeze taken after it must not move the ceiling.

        With `id_to` given, `until_ts` adds no id ceiling: the caller folds the ceiling into
        `id_to` once per request (`id_ceiling_safe`), because it is an index walk the length
        of the window and a paged export would otherwise repeat it on every page.
        """
        clauses: list[str] = []
        params: list[Any] = []
        lows = [] if id_from is None else [id_from]
        if id_to is not None:
            clauses.append(f"{id_col} <= ?")
            params.append(id_to)
        if port is not None:
            # `is not None`: "" is the daemon's own port (SPEC 3.5), not "every port".
            # `own_rows` adds those rows to a board's (see _port_rows).
            if own_rows and port != "":
                clauses.append(f"{port_col} IN (?, '')")
            else:
                clauses.append(f"{port_col} = ?")
            params.append(port)
        if dir is not None:
            clauses.append("dir = ?")
            params.append(dir)
        if chans:
            # A single channel stays `= ?` rather than a one-element IN, so the plan for
            # the common case is exactly what it was.
            if len(chans) == 1:
                clauses.append("chan = ?")
                params.append(chans[0])
            else:
                clauses.append(f"chan IN ({','.join('?' * len(chans))})")
                params.extend(chans)
        if last_ms is not None or floor_ts is not None:
            # One anchor for the floor and the ceiling. The ceiling's `+` keeps it a filter:
            # a two-sided ts range would tempt the planner onto idx_lines_ts and a sort.
            if last_ms is not None:
                anchor = self._window_anchor(id_to, conn)
                floor_ts = anchor - last_ms / 1000.0
            elif ceil_ts is None:
                # A ceiling re-derived here would be a second anchor (REVIEW class 104).
                raise ValueError("floor_ts needs the ceil_ts it was measured from")
            else:
                anchor = ceil_ts
            assert floor_ts is not None
            clauses.append(f"{ts_col} >= ?")
            params.append(floor_ts)
            clauses.append(f"+{ts_col} <= ?")
            params.append(anchor + WINDOW_TS_SLACK_S)
            lows.append(self._window_id_floor(floor_ts, conn))
        if since_ts is not None:
            # Strict, as `since_ts` is on /lines: the same rows for the same value.
            clauses.append(f"{ts_col} > ?")
            params.append(since_ts)
            lows.append(self._window_id_floor(since_ts, conn))
        if until_ts is not None:
            # Paired id ceiling for the same reason `last_ms` gets an id floor: `ts <= ?`
            # under `ORDER BY id DESC` is not sargable, so a window ending in the past
            # reads the table btree back from the newest row before it finds one.
            clauses.append(f"{ts_col} <= ?")
            params.append(until_ts)
            if id_to is None:
                clauses.append(f"{id_col} <= ?")
                params.append(self._window_id_ceiling(until_ts, conn))
        if lows:
            # One lower bound: given two, SQLite seeks to the first and walks to the other.
            clauses.insert(0, f"{id_col} >= ?")
            params.insert(0, max(lows))
        return clauses, params

    def _window_id_ceiling(self, until_ts: float, conn: sqlite3.Connection | None = None) -> int:
        """The highest id an `until_ts` window can contain, as a bound an index can seek to.

        MAX(id), not the id of the newest `ts`: those differ the moment `ts` stops rising
        with `id`, and the difference is silent loss on the widest window a caller can ask
        for. One backwards clock step (NTP, a resumed laptop) put the newest-`ts` row at
        id 50 of 61, so an `until_ts` above every stored `ts` - which reads as "no upper
        bound" - dropped the last 11 rows.

        What being right costs, measured at 300k rows:

        - The newest row is inside the window - which is what an `until_ts` meaning "no
          upper bound" looks like - two primary-key lookups, 0.01 ms.
        - Nothing at or below the cutoff: the covering-index seek finds nothing, 0.01 ms.
        - A window ending inside the capture: a covering-index walk of that window's
          entries, 23 ms for half of 300k rows. Index-only, so no `raw` blob and no table
          btree, and it only runs when `until_ts` is given (no polling path passes one).
          The old form was a single seek, and could name an id below rows the window still
          holds. `INDEXED BY` is load-bearing: without it the planner takes MAX(id) as a
          backwards rowid walk, which reads the table btree from the newest row down and
          is 48 ms on an *empty* window.

        With nothing at or below the cutoff, 0: the window is empty, and saying so as a
        bound keeps the empty case off the table btree.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        newest = c.execute("SELECT id, ts FROM lines ORDER BY id DESC LIMIT 1").fetchone()
        if newest is None:
            return 0
        if newest[1] <= until_ts:
            return int(newest[0])
        row = c.execute(
            "SELECT MAX(id) FROM (SELECT id FROM lines INDEXED BY idx_lines_ts WHERE ts <= ?)",
            (until_ts,),
        ).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    def _window_id_floor(self, floor_ts: float, conn: sqlite3.Connection | None = None) -> int:
        """A lower id bound for a time-floored window, as a bound an index can seek to.

        `ts >= ?` alone is not enough: `/lines` orders by id, so the planner reads the
        table btree backwards and only stops early when the window actually holds
        `limit+1` rows. A *quiet* window therefore reads the whole table on the event
        loop - 46 ms at 300k rows, 0.6 ms once the window is busy, the same busy/quiet
        asymmetry that idx_lines_port_id was added for. One `idx_lines_ts` step resolves
        the cutoff to an id, and every window read then rides a primary-key range.

        `ts` is not monotonic in id (rows queue after they are stamped), so the bound is
        one past the newest row stamped `WINDOW_TS_SLACK_S` before the floor, and the
        caller keeps its exact `ts` term. While no row is stamped that much later than a
        higher-id row, every lower id was stamped before the floor, so the bound drops
        nothing the window holds. The price is reading up to the slack's worth of older
        rows when the window holds fewer than `limit`.

        With nothing that old, 1: no row can be excluded.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        row = c.execute(
            "SELECT id FROM lines WHERE ts < ? ORDER BY ts DESC LIMIT 1",
            (floor_ts - WINDOW_TS_SLACK_S,),
        ).fetchone()
        return int(row[0]) + 1 if row is not None else 1

    def query_lines(
        self,
        *,
        port: str | None = None,
        chans: list[str] | None = None,
        dir: str | None = None,
        match: str | None = None,
        since_id: int | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
        last_ms: int | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
        id_from: int | None = None,
        id_to: int | None = None,
        limit: int = 100,
        order: str = "desc",
        conn: sqlite3.Connection | None = None,
        own_rows: bool = True,
        data: bool = True,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Query stored lines. `id_from`/`id_to` are inclusive bounds (session scoping).
        `own_rows`: see _port_rows. `data` False leaves out plot and CAN data rows."""
        c = conn if conn is not None else self._conn
        assert c is not None
        limit = max(0, min(int(limit), 1000))
        # Without `data`, one arm per channel: each seeks its own (chan, id) index range, so
        # a page of text behind a million samples costs a page. Not with `match`: each arm
        # would run the pattern until it had a page of its own, so a channel that never
        # matches was searched to the end of the capture (6 ms against 5 s at 2M rows).
        per_chan = not data and not match
        if since_id is not None:
            above = min(since_id, _MAX_LINE_ID - 1) + 1
            id_from = above if id_from is None else max(id_from, above)
        clauses, params = self._window_terms(
            id_from=id_from, id_to=id_to, chans=None if per_chan else chans, dir=dir,
            last_ms=last_ms, since_ts=since_ts, until_ts=until_ts, floor_ts=floor_ts,
            ceil_ts=ceil_ts, conn=conn,
        )
        if match:
            if not data:   # ahead of the pattern, which then runs on no sample
                clauses.append(f"(chan <> 'event' OR ({NOT_DATA_SQL}))")
            clauses.append("raw REGEXP ?")
            params.append(match)
        order_sql = "DESC" if order == "desc" else "ASC"

        def select(port_value: str | None, chan: str | None = None) -> tuple[str, list[Any]]:
            terms, args = list(clauses), list(params)
            index = _lines_index(port_value, chans if chan is None else [chan])
            if chan == "event" and port_value == "":
                # The daemon writes no event rows, and the index below would be walked to the
                # end of the window to learn it, once per match in query_lines_context.
                terms[:0] = [NOT_DATA_SQL, "chan = 'event'"]
                index = _lines_index(port_value, [chan])
            elif chan == "event":   # only `per_chan`; the text that makes the index usable
                terms.insert(0, NOT_DATA_SQL)
                index = " INDEXED BY idx_lines_text_event"
            elif chan is not None:
                terms.insert(0, "chan = ?")
                args.insert(0, chan)
            if port_value is not None:
                terms.insert(0, "port = ?")
                args.insert(0, port_value)
            where = ("WHERE " + " AND ".join(terms)) if terms else ""
            return (
                f"SELECT id, ts, port, dir, chan, seq, raw FROM lines"
                f"{index} {where} ORDER BY id {order_sql} LIMIT ?",
                [*args, limit + 1],
            )

        ports = [port, ""] if _port_rows(port, own_rows) else [port]
        arms = [select(pt, ch) for pt in ports
                for ch in (dict.fromkeys(chans or CHANS) if per_chan else [None])]
        if len(arms) == 1:
            sql, args = arms[0]
        else:
            # Each arm seeks its own index range, already in id order; one `port IN` would
            # sort every row of the board before the LIMIT. A rowid IN list is walked in id
            # order, so merging the bounded arms needs no sort either.
            union = " UNION ALL ".join(f"SELECT id FROM ({arm})" for arm, _ in arms)
            sql = (f"SELECT id, ts, port, dir, chan, seq, raw FROM lines WHERE id IN "
                   f"({union}) ORDER BY id {order_sql} LIMIT ?")
            args = [*(v for _, arm_args in arms for v in arm_args), limit + 1]
        rows = c.execute(sql, args).fetchall()
        truncated = len(rows) > limit
        return [dict(r) for r in rows[:limit]], truncated

    def count_lines(
        self,
        *,
        port: str | None = None,
        chans: list[str] | None = None,
        dir: str | None = None,
        id_from: int | None = None,
        id_to: int | None = None,
        last_ms: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
        conn: sqlite3.Connection | None = None,
        own_rows: bool = True,
    ) -> int:
        """Count stored lines in a window. No `match` here: counting is match-free by design.

        Used to report how many lines an assertion looked at, and what a purge is about to
        remove. Deliberately excludes a regex filter so it stays a bounded index count
        rather than a full-table regex scan.

        Bounded is not the same as cheap: an id range spanning the whole capture forces the
        table btree and reads every raw blob, so a bound that constrains nothing is dropped
        here rather than left for each caller to remember.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        if last_ms is None and floor_ts is None:
            # `id >= 1` / `id <= max_id` select every row but force the count off the
            # covering index onto the table btree (3M rows: 230 ms against 26 ms). Only
            # safe to drop when no time window is in play, since `id_to` also anchors the
            # window's floor and ceiling - see `_window_anchor`.
            if id_from is not None and id_from <= 1:
                id_from = None
            if id_to is not None and id_to >= self.max_id(c):
                id_to = None
        clauses, params = self._window_terms(
            id_from=id_from, id_to=id_to, port=port, chans=chans,
            dir=None if dir == "rx" else dir, last_ms=last_ms, floor_ts=floor_ts,
            ceil_ts=ceil_ts, conn=conn,
            own_rows=_port_rows(port, own_rows),
        )
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT COUNT(*) FROM lines{_lines_index(port, chans)} {where}"
        if dir == "rx":
            # Every row less the host's (see idx_lines_host), in one statement so both
            # counts read one snapshot of a capture the writer is still appending to.
            host = " AND ".join([*clauses, "dir <> 'rx'"])
            sql = (f"SELECT ({sql}) - (SELECT COUNT(*) FROM lines INDEXED BY idx_lines_host "
                   f"WHERE {host})")
            params = params * 2
        return int(c.execute(sql, params).fetchone()[0])

    def rx_loss(
        self, *, port: str | None, ended: bool = False, skip_cut: bool = False,
        conn: sqlite3.Connection | None = None, **window: Any,
    ) -> tuple[dict[str, tuple[str, int]], int, float]:
        """What the sys rows say was lost of `port`'s received lines (every port when None)
        in a stored window: ({port: (its first loss row, how many)}, and the window as the
        inclusive range of "newest stored line" positions a loss inside it can have).

        A row is placed by the span it names, wherever it was written, and by its own id if it
        names none (a capture made before 0.6.0). `ended`: `id_to` is the end marker of a
        closed session, so a loss after it is outside. `skip_cut` leaves out the partial
        lines cut off by a disconnect.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        id_from, id_to, floor_ts = window["id_from"], window["id_to"], window["floor_ts"]
        lo, hi = id_from or 0, math.inf if id_to is None else id_to - ended
        if floor_ts is not None:
            # The line before the first one inside: a loss can precede every line of the
            # window, and counting one just before the floor errs towards incomplete.
            first = c.execute(
                "SELECT id FROM lines WHERE id >= ? AND ts >= ? ORDER BY id LIMIT 1",
                (max(lo, self._window_id_floor(floor_ts, conn)), floor_ts),
            ).fetchone()
            # The stored line, not the id below: a failed commit leaves its ids unused.
            before = first and c.execute(
                "SELECT id FROM lines WHERE id < ? ORDER BY id DESC LIMIT 1", first).fetchone()
            lo = max(lo, self.max_id(conn) if first is None else before[0] if before else 0)
        found: dict[str, tuple[str, int]] = {}
        for name in [port] if port is not None else self.stored_ports(conn=c):
            globs = [g.format(port=name) for g in _RX_LOSS_GLOBS]
            # To the end of the capture, not of the window: see rx_span.
            rows = c.execute(
                f"SELECT id, ts, raw FROM lines{_lines_index(name, ['sys'])} WHERE port = ? "
                f"AND chan = 'sys' AND id >= ? AND ({' OR '.join(['raw GLOB ?'] * len(globs))})"
                " ORDER BY id", [name, lo, *globs],
            )
            count, first_raw = 0, ""
            cut = RX_CUT.format(port=name)
            for line_id, ts, raw in rows:
                if skip_cut and raw.startswith(cut):
                    continue
                span = _RX_SPAN_RE.search(raw)
                if span is not None:
                    inside = int(span[1]) <= hi and int(span[2] or span[1]) >= lo
                else:
                    inside = id_to is None or line_id <= id_to
                if inside and (floor_ts is None or ts >= floor_ts):   # a row follows its loss
                    count += 1
                    first_raw = first_raw or raw
            if count:
                found[name] = (first_raw, count)
        return found, lo, hi

    def disconnects(
        self, *, port: str | None, id_from: int | None, id_to: int | None,
        floor_ts: float | None, ceil_ts: float | None,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[list[Disconnect], bool]:
        """When `port` (every port when None) was not open in a stored window, from the sys
        rows that say so, and whether any of them was open at some time in it.

        The window begins after line `id_from`. Before a port is first opened in a daemon run,
        and after a detach, it is not attached: that is no hole unless it began in the window.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        lo = max(id_from or 0, 0 if floor_ts is None else self._window_id_floor(floor_ts, conn) - 1)
        hi = math.inf if id_to is None else id_to
        # A start with no stop before it is a daemon that was killed.
        runs = [(r[0], r[1], None if r[2] == DAEMON_STOP_ROW else "start") for r in c.execute(
            "SELECT id, ts, raw FROM lines INDEXED BY idx_lines_port_chan_id WHERE port = '' "
            "AND chan = 'sys' AND raw IN (?, ?) ORDER BY id", (DAEMON_START_ROW, DAEMON_STOP_ROW))]
        oldest = c.execute("SELECT MIN(id) FROM lines").fetchone()[0]
        trimmed = oldest is not None and oldest > 1

        def heard(name: str, above: float, upto: float, since: float = 0.0) -> bool:
            """Whether a line the board sent is stored there: the port was open then."""
            return any(c.execute(
                f"SELECT 1 FROM lines{_lines_index(name, [chan])} WHERE port = ? AND chan = ? "
                "AND id > ? AND id <= ? AND ts >= ? LIMIT 1",
                (name, chan, above, min(upto, _MAX_LINE_ID), since),
            ).fetchone() for chan in ("debug", "resp", "event"))

        found: list[Disconnect] = []
        any_up = False
        for name in [port] if port is not None else self.stored_ports(conn=c):
            up_text, detached = LINK_UP.format(port=name), LINK_DETACHED.format(port=name)
            where = (f"SELECT id, ts, raw FROM lines{_lines_index(name, ['sys'])} WHERE port = ? "
                     "AND chan = 'sys' AND (raw GLOB ? OR raw GLOB ? OR raw = ?) AND id ")
            args = [name, up_text + "*", LINK_DOWN.format(port=name) + "*", detached]
            rows = [*c.execute(where + "<= ? ORDER BY id DESC LIMIT 1", [*args, lo]),
                    *c.execute(where + "> ? ORDER BY id", [*args, lo])]
            events = [(r[0], r[1], "up" if r[2].startswith(up_text)
                       else "gone" if r[2] == detached else "down") for r in rows]
            events = sorted(events + [(i, ts, kind or "stop") for i, ts, kind in runs])
            # None (no row yet), "" (not attached), "up", "down", or "off" (the daemon stopped)
            state: str | None = None
            down_row = None            # what put it down before the window
            now: Disconnect | None = None
            was_up = False
            before_id = this_id = 0    # the event before this one
            for line_id, ts, kind in events:
                if line_id > hi or (ceil_ts is not None and ts > ceil_ts):
                    continue
                inside = line_id > lo and (floor_ts is None or ts >= floor_ts)
                before_id, this_id = this_id, line_id
                if inside and not state and kind in ("start", "stop", "gone") and (
                        (state is None and trimmed) or heard(name, before_id, line_id)):
                    state = "up"       # the row that said so is trimmed
                if now is not None and not now.before and kind in ("start", "stop"):
                    now = replace(now, daemon=True)
                if inside and state in ("down", "off") and now is None:
                    now = Disconnect(name, None, before=True, daemon=state == "off",
                                     row_id=None if state == "off" else down_row)
                    state = "down"
                if kind == "up":
                    if inside:
                        if now is None and state == "up":
                            now = Disconnect(name, None)   # a row that said so is missing
                        if now is not None:
                            since = now.start_ts
                            secs = None if since is None or ts < since else ts - since
                            found.append(replace(now, end_ts=ts, seconds=secs))
                        was_up = True
                    now, state = None, "up"
                    continue
                if not inside:
                    # What a detach or a stopped daemon leaves is no hole of a later window.
                    if kind == "stop":
                        state = "off" if state in ("up", "down") else state
                    elif kind != "down":
                        state = ""
                    elif state != "down":
                        state, down_row = "down", line_id
                    continue
                # The oldest row kept, saying it went down, is of a port that was open.
                if state == "up" or (state is None and kind == "down"):
                    now = Disconnect(name, None if kind == "start" else ts,
                                     daemon=kind in ("start", "stop"), row_id=line_id,
                                     detached=kind == "gone")
                    was_up = True
                    state = "down"
            if state == "down" and now is None:
                now = Disconnect(name, None, before=True, row_id=down_row)
            if now is not None:
                found.append(now)
            any_up = any_up or was_up or state == "up" or heard(name, lo, hi, floor_ts or 0.0)
        return found, any_up

    async def disconnects_safe(self, **kwargs: Any) -> tuple[list[Disconnect], bool]:
        """disconnects, off the loop (see _offload)."""
        return await self._offload(self.disconnects, **kwargs)

    def tick_resets(
        self, *, port: str | None, conn: sqlite3.Connection | None = None, **window: Any,
    ) -> int:
        """How many times a tick of `port` (every port when None) went back in a stored
        window, from the sys rows that say so."""
        c = conn if conn is not None else self._conn
        assert c is not None
        clauses, params = self._window_terms(**window, conn=conn)
        total = 0
        for name in [port] if port is not None else self.stored_ports(conn=c):
            where = " AND ".join(["port = ?", "chan = 'sys'", "raw GLOB ?", *clauses])
            for (raw,) in c.execute(
                f"SELECT raw FROM lines{_lines_index(name, ['sys'])} WHERE {where}",
                [name, RESET_ROW.format(port=name) + "*", *params],
            ):
                more = _RESET_MORE_RE.search(raw)
                total += 1 + (int(more[1]) if more else 0)
        return total

    async def tick_resets_safe(self, **kwargs: Any) -> int:
        """tick_resets, off the loop (see _offload)."""
        return await self._offload(self.tick_resets, **kwargs)

    async def rx_loss_safe(
        self, **kwargs: Any
    ) -> tuple[dict[str, tuple[str, int]], int, float]:
        """rx_loss, off the loop (see _offload)."""
        return await self._offload(self.rx_loss, **kwargs)

    def has_port_rows(self, port: str, conn: sqlite3.Connection | None = None) -> bool:
        """Whether any stored line carries `port`. One idx_lines_port_id seek."""
        c = conn if conn is not None else self._conn
        assert c is not None
        return c.execute(
            "SELECT 1 FROM lines WHERE port = ? LIMIT 1", (port,)
        ).fetchone() is not None

    def stored_ports(
        self, conn: sqlite3.Connection | None = None, include_daemon: bool = False
    ) -> list[str]:
        """Every port with a stored line, sorted: one idx_lines_port_id seek per port. The
        daemon-level port "" (SPEC 3.5) is not a board, so it is left out unless
        `include_daemon` (the plot summary rebuild must account for every line)."""
        c = conn if conn is not None else self._conn
        assert c is not None
        floor = "" if include_daemon else "WHERE port > ''"
        return [r[0] for r in c.execute(
            f"WITH RECURSIVE p(port) AS (SELECT MIN(port) FROM lines {floor} UNION ALL "
            "SELECT (SELECT MIN(port) FROM lines WHERE port > p.port) FROM p "
            "WHERE p.port IS NOT NULL) SELECT port FROM p WHERE port IS NOT NULL"
        )]

    def _read_on_private_conn(
        self, reader: Callable[..., Any], *, call: _ReadCall | None = None, **kwargs: Any
    ) -> Any:
        """Run one read on this worker thread's cached read connection."""
        return self._on_read_conn(lambda conn: reader(conn=conn, **kwargs), call)

    def _on_read_conn(
        self, fn: Callable[[sqlite3.Connection], Any], call: _ReadCall | None = None
    ) -> Any:
        """Call `fn` with this thread's cached read connection. Every worker-side read goes
        through here, so the loop can cut it (`call`, _cut_reads): it then raises ReadStopped."""
        conn = self._take_read_conn(call)
        try:
            # Set for each read: query_can_ids puts its own handler in this one's place.
            conn.set_progress_handler(lambda: conn.cut, _READ_CHECK_STEPS)
            return fn(conn)
        except Exception:
            if conn.cut:
                raise ReadStopped(self._reads_over or "read stopped") from None
            raise
        finally:
            with self._read_conns_lock:
                if conn.cut:
                    # A statement clears the interrupt, which would otherwise refuse the
                    # checkpoint a close makes and leave the -wal behind.
                    conn.cut = False
                    conn.execute("SELECT 1").fetchone()
                conn.busy = False
                if call is not None:
                    call.conn = None
                if conn.retired:
                    self._read_conns.discard(conn)
            if conn.retired:
                conn.close()

    def _take_read_conn(self, call: _ReadCall | None) -> _ReadConn:
        """This thread's read connection, marked busy. Opened on first use and kept until
        stop(): one per worker, so a read does not pay a connect, the schema parse and a cold
        page cache per call."""
        conn = getattr(self._read_local, "conn", None)
        if conn is None or conn.retired:
            if self._reads_over is None:
                conn = self._read_local.conn = self._open_read_conn()
        with self._read_conns_lock:
            over = self._reads_over
            if over is None:
                self._read_conns.add(conn)
                if call is None or not call.stopped:
                    conn.busy, conn.cut = True, False
                    if call is not None:
                        call.conn = conn
                    return conn
            unlisted = conn is not None and conn not in self._read_conns and not conn.retired
        if unlisted:   # opened as the reads ended: _close_read_conns will not see it
            conn.retired = True
            conn.close()
        raise ReadStopped(over or "read stopped")

    async def _on_worker(
        self, pool: ThreadPoolExecutor, fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """Run `fn` (which passes its `call=` to _on_read_conn) on `pool`. Cancelling this
        stops the read too, rather than leaving a worker busy for nobody."""
        call = _ReadCall()
        try:
            return await asyncio.get_running_loop().run_in_executor(
                pool, functools.partial(fn, *args, call=call, **kwargs))
        except asyncio.CancelledError:
            with self._read_conns_lock:
                call.stopped = True   # one still queued has no connection yet
                if call.conn is not None:
                    self._cut_locked(call.conn)
            raise

    async def _offload(self, reader: Callable[..., Any], **kwargs: Any) -> Any:
        """Run an analytical read off the event loop, against its own read connection.

        Every heavy read shares one policy, so it is stated here rather than in five
        near-identical wrappers: the work goes to **read_executor, never the default
        pool**, where it would hold up unrelated thread work, and never match_executor,
        where it would queue behind regex scans. WAL lets these readers run concurrently
        with the writer.

        An in-memory database cannot be reopened from another thread, so it runs inline.
        `query_lines_safe` does not come through here: it offloads only some queries and has
        to translate the regex budget, which is its own contract.
        """
        if self._db_path in (":memory:", ""):
            return reader(**kwargs)
        return await self._on_worker(
            read_executor(), self._read_on_private_conn, reader, **kwargs)

    async def id_ceiling_safe(self, until_ts: float) -> int:
        """_window_id_ceiling, off the loop: an index walk the length of the window."""
        return await self._offload(self._window_id_ceiling, until_ts=until_ts)

    async def count_lines_safe(self, **kwargs: Any) -> int:
        """count_lines, off the loop (see _offload).

        The counts that report what a purge would remove and how many lines an assertion
        looked at are whole-capture reads: 44 ms at 1M rows, 230 ms at 3M for the dry run.
        """
        return await self._offload(self.count_lines, **kwargs)

    def _open_read_conn(self) -> _ReadConn:
        """Open a read connection to the same DB file (WAL allows concurrent readers).

        No `regexp` is registered, as on the loop connection (see start()): the connection
        is cached, and a closure armed here would spend its budget for good. Every match
        query registers its own (`_query_lines_on`).
        """
        self._check_path()
        # check_same_thread=False: the loop interrupts a read, and closes an idle connection.
        conn = sqlite3.connect(self._db_path, check_same_thread=False, factory=_ReadConn)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA cache_size=-8000")   # 8 MB of page cache per reader
        return conn

    def query_lines_context(
        self, rx: Callable[[str, str], bool], context: int, *, match: str, since_id: int | None,
        id_to: int | None, limit: int, order: str, **kwargs: Any,
    ) -> tuple[list[dict[str, Any]], bool]:
        """query_lines' matches with up to `context` rows each side of them (SPEC 3.4).

        The other filters choose the context rows too. Each row gains `match` and `group`:
        matches whose context touches share a group, and groups count up in time. `rx` is the
        armed REGEXP of the match query, so both draw on one budget.
        """
        if id_to is None:
            # Pinned: a match stored after the first query would come back as plain context.
            id_to = self.max_id(kwargs.get("conn"))
        hits, truncated = self.query_lines(
            match=match, since_id=since_id, id_to=id_to, limit=limit, order=order, **kwargs)
        rows: list[dict[str, Any]] = []
        group, last = -1, None   # last: the newest row taken so far
        for hit in hits if order == "asc" else reversed(hits):
            before, _ = self.query_lines(
                since_id=since_id, id_to=hit["id"] - 1, limit=context, order="desc", **kwargs)
            after, _ = self.query_lines(
                since_id=hit["id"], id_to=id_to, limit=context, order="asc", **kwargs)
            fresh = [r for r in [*reversed(before), hit, *after] if last is None or r["id"] > last]
            if last is None or self._row_between(last, fresh, kwargs):
                group += 1
            rows += [{**r, "group": group} for r in fresh]
            last = rows[-1]["id"]
        # A row past the last match counted can match too: it is one, not context.
        taken = {h["id"] for h in hits}
        for row in rows:
            row["match"] = row["id"] in taken or (truncated and rx(match, row["raw"]))
        return (rows if order == "asc" else rows[::-1]), truncated

    def _row_between(
        self, last: int, fresh: list[dict[str, Any]], kwargs: dict[str, Any]
    ) -> bool:
        """Whether a row the filters select lies between `last` and the first of `fresh`."""
        if not fresh:
            return False
        return bool(self.query_lines(
            since_id=last, id_to=fresh[0]["id"] - 1, limit=1, order="asc", **kwargs)[0])

    def _read_lines(
        self, rx: Callable[[str, str], bool], context: int = 0, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        if context:
            return self.query_lines_context(rx, context, **kwargs)
        return self.query_lines(**kwargs)

    def _query_lines_threadsafe(
        self, *, call: _ReadCall | None = None, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        return self._on_read_conn(lambda conn: self._query_lines_on(conn, **kwargs), call)

    def _query_lines_on(
        self, conn: sqlite3.Connection, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        # Arm a fresh budget for THIS query. The connection is cached across queries, and
        # the budget has to be per query, not per connection, or a long-lived connection
        # would carry an already-spent deadline into the next request.
        rx = _make_regexp(stopped=lambda: getattr(conn, "cut", False), turn=_scan_turn)
        conn.create_function("regexp", 2, rx, deterministic=True)
        try:
            return self._read_lines(rx, conn=conn, **kwargs)
        except (sqlite3.OperationalError, TimeoutError):
            # SQLite reports the closure's TimeoutError as a generic OperationalError, so
            # the closure's own flag is what distinguishes a budget stop from a real SQL
            # error. Never return partial rows here: the result is all-or-error.
            if rx.timed_out:
                raise _budget_error(rx) from None
            raise
        finally:
            rx.release()

    async def query_lines_safe(
        self, *, context: int = 0, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        """query_lines, but run a match-bearing query off the event loop.

        `context` (with `match`) adds the rows around each match: query_lines_context.

        Match queries execute on the dedicated match_executor against a private read
        connection, so a slow pattern ties up one of its workers while ingestion,
        detach/shutdown joins and other clients keep running. That separation only holds
        because the pattern runs on the `regex` engine, which releases the GIL and honours
        a timeout (see _make_regexp); with stdlib `re` the pool was decoration. Match-free
        queries are cheap and bounded (limit <= 1000), so they run inline on the loop,
        except with a time bound, which goes to read_executor: no `ts` term is sargable under
        `ORDER BY id`, so after a clock step the rows out of time order are read past one by
        one until `limit` are found.
        Falls back to inline for an in-memory DB, which cannot be reopened from another
        thread - that path still gets a budget, just on the loop connection.
        """
        if context:
            kwargs["context"] = context
        timed = any(
            kwargs.get(k) is not None for k in ("last_ms", "floor_ts", "since_ts", "until_ts"))
        offloadable = (
            bool(kwargs.get("match")) or timed
        ) and self._db_path not in (":memory:", "")
        if not offloadable:
            if kwargs.get("match") and self._conn is not None:
                rx = _make_regexp()   # re-arm: a per-connection deadline would be stale
                self._conn.create_function("regexp", 2, rx, deterministic=True)
                try:
                    return self._read_lines(rx, **kwargs)
                except (sqlite3.OperationalError, TimeoutError):
                    if rx.timed_out:
                        raise _budget_error(rx) from None
                    raise
            return self.query_lines(**kwargs)
        pool = match_executor() if kwargs.get("match") else read_executor()
        return await self._on_worker(pool, self._query_lines_threadsafe, **kwargs)

    async def query_can_frames_safe(self, **kwargs: Any) -> tuple[list[dict[str, Any]], bool]:
        """query_can_frames, off the loop (see _offload).

        A JOIN against `lines` with filters (`port`, `last_ms`) that no index fully covers,
        so on a large capture it is the heaviest read the API serves. Measured on a 3M-line
        capture it blocked the loop for ~0.3 s per call, which at high ingest rates backs up
        thousands of lines behind a UI that polls CAN.
        """
        return await self._offload(self.query_can_frames, **kwargs)

    async def can_frames_page_safe(self, **kwargs: Any) -> tuple[list[dict[str, Any]], bool, int]:
        """can_frames_page, off the loop (see _offload)."""
        return await self._offload(self.can_frames_page, **kwargs)

    def can_frames_page(
        self, *, conn: sqlite3.Connection | None = None, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool, int]:
        """query_can_frames (newest first) plus `next_since_id`: the highest line id the
        answer covers, for a follow to resume from (SPEC 3.4 /can/frames).

        A follow on a port that sends no frames never sees a frame id to advance on, and
        re-read every frame above its first watermark on each poll. The newest line id is
        read in the same snapshot as the frames, so no frame committed between the two
        reads can fall below the watermark unseen.
        """
        conn = conn if conn is not None else self._conn
        assert conn is not None
        assert kwargs.get("order", "desc") == "desc", "an ascending page covers less"
        own = not conn.in_transaction   # the loop connection may be mid-write: join that
        if own:
            conn.execute("BEGIN")
        try:
            rows, truncated = self.query_can_frames(conn=conn, **kwargs)
            top = conn.execute("SELECT MAX(id) FROM lines").fetchone()[0] or 0
        finally:
            if own:
                conn.execute("COMMIT")
        if kwargs.get("id_to") is not None:
            top = min(top, kwargs["id_to"])
        # Never backwards: ids past SQL's MAX(id) may already be in the client's hands
        # after a purge of the newest rows.
        return rows, truncated, max(top, kwargs.get("since_id") or 0)

    def query_can_frames(
        self,
        *,
        port: str | None = None,
        bus: int | None = None,
        can_id: int | None = None,
        can_ids: list[int] | None = None,
        can_ranges: list[tuple[int, int]] | None = None,
        last_ms: int | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
        since_id: int | None = None,
        id_from: int | None = None,
        id_to: int | None = None,
        limit: int = 100,
        order: str = "desc",
        conn: sqlite3.Connection | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        conn = conn if conn is not None else self._conn
        assert conn is not None
        limit = max(0, min(int(limit), 1000))
        clauses, params = self._window_terms(
            id_from=id_from, id_to=id_to, port=port, last_ms=last_ms, since_ts=since_ts,
            until_ts=until_ts, floor_ts=floor_ts, ceil_ts=ceil_ts, conn=conn,
            id_col="cf.line_id", port_col="l.port", ts_col="l.ts",
        )
        ids = list(can_ids) if can_ids else ([can_id] if can_id is not None else [])
        # A single id stays `= ?` rather than a one-element IN, so the plan for the common
        # case is exactly what it was (as `chans` does in _window_terms).
        if can_ranges:
            # `+` as below: a range, too, would pull the planner off the line_id order.
            terms = ["+cf.can_id BETWEEN ? AND ?"] * len(can_ranges)
            params.extend(end for ends in can_ranges for end in ends)
            if ids:
                terms.append(f"+cf.can_id IN ({','.join('?' * len(ids))})")
                params.extend(ids)
            clauses.append(f"({' OR '.join(terms)})")
        elif len(ids) == 1:
            clauses.append("cf.can_id = ?")
            params.append(ids[0])
        elif ids:
            # `+` de-optimises the term: without it the planner drives from idx_can_id_line
            # and throws away the ORDER BY cf.line_id index order, sorting every match
            # through a temp b-tree before LIMIT can apply. Measured at 300k frames, 133 ms
            # that way against 2.21 ms; the paged CSV export re-issues the statement per
            # page, so it was 47.0 s against 3.85 s at 1M lines. The single-id branch above
            # never regressed.
            clauses.append(f"+cf.can_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        if bus is not None:
            clauses.append("cf.bus = ?")
            params.append(bus)
        if since_id is not None:
            clauses.append("cf.line_id > ?")
            params.append(since_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # CROSS JOIN, which in SQLite means "do not reorder", not a cartesian product.
        # A filter that lands on `l` has an index (`port`, `ts`), so it looks selective to the
        # planner and it drives the loop from `lines` instead - which also throws away the
        # `ORDER BY cf.line_id DESC` index order, forcing every matching frame through a
        # temp b-tree before LIMIT can apply. Measured at 1M lines, `?port=`: 131 ms that
        # way against 0.4 ms driving from `can_frames`. Pinning the order costs nothing on
        # the other filters (identical plans) because `cf.line_id` is the primary key, so
        # the outer loop is a backwards key scan and LIMIT stops it early.
        sql = (
            "SELECT cf.line_id, l.ts, l.port, cf.tick_ms, cf.bus, cf.can_id, cf.ext, cf.rtr, "
            "cf.dlc, cf.data "
            "FROM can_frames cf CROSS JOIN lines l ON l.id = cf.line_id "
            f"{where} ORDER BY cf.line_id {'ASC' if order == 'asc' else 'DESC'} LIMIT ?"
        )
        rows = conn.execute(sql, (*params, limit + 1)).fetchall()
        truncated = len(rows) > limit
        rows = rows[:limit]
        out: list[dict[str, Any]] = []
        for r in rows:
            data = r["data"] or b""
            out.append(
                {
                    "line_id": r["line_id"],
                    "ts": r["ts"],
                    "port": r["port"],   # which board: a bus id is unique only per port
                    "tick_ms": r["tick_ms"],
                    "bus": r["bus"],
                    "can_id": r["can_id"],
                    "ext": bool(r["ext"]),
                    "rtr": bool(r["rtr"]),
                    "dlc": r["dlc"],
                    "data_hex": p.bytes_to_hex(data),
                }
            )
        return out, truncated

    async def query_can_ids_safe(self, **kwargs: Any) -> tuple[list[dict[str, Any]], bool]:
        """query_can_ids, off the loop (see _offload)."""
        return await self._offload(self.query_can_ids, **kwargs)

    def query_can_ids(
        self,
        *,
        port: str | None = None,
        bus: int | None = None,
        since_id: int | None = None,
        limit: int = CAN_IDS_MAX,
        gap_ms: int | None = None,
        conn: sqlite3.Connection | None = None,
        **window: Any,
    ) -> tuple[list[dict[str, Any]], bool]:
        """One row per (port, bus, id, standard/extended) in the window: its frame count, typical
        period and newest frame. The most recently seen `limit` ids, newest first.
        `gap_ms` adds each id's longest gap, and how many were longer than that.

        `window` is the scope `_window_terms` takes, as query_can_frames spells it.
        """
        conn = conn if conn is not None else self._conn
        assert conn is not None
        deadline = time.monotonic() + CAN_IDS_BUDGET_S
        conn.set_progress_handler(
            lambda: time.monotonic() > deadline or getattr(conn, "cut", False), 10_000)
        try:
            return self._can_ids_on(conn, port, bus, since_id, limit, gap_ms, window)
        except sqlite3.OperationalError as exc:
            if time.monotonic() <= deadline:
                raise
            raise ReadBudgetExceeded(
                f"counting the CAN ids took over {CAN_IDS_BUDGET_S:g} s; ask for a shorter window "
                "(last_ms, since_ts or session)"
            ) from exc
        finally:
            conn.set_progress_handler(None, 0)

    def _can_ids_on(
        self, conn: sqlite3.Connection, port: str | None, bus: int | None, since_id: int | None,
        limit: int, gap_ms: int | None, window: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], bool]:
        limit = max(0, min(int(limit), CAN_IDS_MAX))
        clauses, params = self._window_terms(
            port=port, conn=conn, id_col="cf.line_id", port_col="l.port", ts_col="l.ts", **window,
        )
        if bus is not None:
            clauses.append("cf.bus = ?")
            params.append(bus)
        if since_id is not None:
            clauses.append("cf.line_id > ?")
            params.append(since_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # With MAX() the one aggregate of its kind, SQLite takes every bare column from the row
        # that holds it, so each group's columns are its newest frame's. CROSS JOIN: see
        # query_can_frames.
        rows = conn.execute(
            "SELECT MAX(cf.line_id) AS last_id, COUNT(*) AS n, l.ts, l.port, cf.bus, cf.can_id, "
            "cf.ext, cf.rtr, cf.dlc, cf.data "
            "FROM can_frames cf CROSS JOIN lines l ON l.id = cf.line_id "
            f"{where} GROUP BY l.port, cf.bus, cf.can_id, cf.ext ORDER BY last_id DESC LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        # The same window narrowed to one id, newest first, for its period.
        tick_sql = (
            "SELECT cf.tick_ms FROM can_frames cf CROSS JOIN lines l ON l.id = cf.line_id "
            f"{where} {'AND' if clauses else 'WHERE'} cf.can_id = ? AND cf.ext = ? AND cf.bus = ? "
            "AND l.port = ? AND cf.line_id <= ? ORDER BY cf.line_id DESC LIMIT ?"
        )
        gaps: dict[tuple, sqlite3.Row] = {}
        if gap_ms is not None:
            # Up to the newest frame counted above, so the two reads cover the same frames. The
            # bare `ts` is the row MAX() picked, as above; a backwards tick is a restart, no gap.
            gaps = {(g["port"], g["bus"], g["can_id"], g["ext"]): g for g in conn.execute(
                "SELECT MAX(gap) AS gap, ts, port, bus, can_id, ext, SUM(gap > ?) AS over FROM ("
                "SELECT l.ts, l.port, cf.bus, cf.can_id, cf.ext, cf.tick_ms - LAG(cf.tick_ms) "
                "OVER (PARTITION BY l.port, cf.bus, cf.can_id, cf.ext ORDER BY cf.line_id) AS gap "
                "FROM can_frames cf CROSS JOIN lines l ON l.id = cf.line_id "
                f"{where} {'AND' if clauses else 'WHERE'} cf.line_id <= ?) "
                "WHERE gap >= 0 GROUP BY port, bus, can_id, ext",
                (gap_ms, *params, max((r["last_id"] for r in rows), default=0)),
            )}
        out = []
        for r in rows[:limit]:
            ticks = [] if r["n"] < 2 else [t[0] for t in conn.execute(tick_sql, (
                *params, r["can_id"], r["ext"], r["bus"], r["port"], r["last_id"],
                min(r["n"], CAN_PERIOD_GAPS + 1),
            ))]
            out.append({
                "port": r["port"],
                "bus": r["bus"],
                "can_id": r["can_id"],
                "ext": bool(r["ext"]),
                "count": r["n"],
                "period_ms": _tick_period(ticks),
                "last_id": r["last_id"],
                "last_ts": r["ts"],
                "rtr": bool(r["rtr"]),
                "dlc": r["dlc"],
                "data_hex": p.bytes_to_hex(r["data"] or b""),
            })
            if gap_ms is not None:
                g = gaps.get((r["port"], r["bus"], r["can_id"], r["ext"]))
                out[-1].update(max_gap_ms=g and g["gap"], max_gap_ts=g and g["ts"],
                               gaps_over=g["over"] if g else 0)
        return out, len(rows) > limit

    # -- plot reads (SPEC 9.2) --------------------------------------------------------

    async def query_plot_channels_safe(self, port: str | None = None) -> list[dict[str, Any]]:
        """One row per channel name, served from the writer's summary: sid, point count,
        and the newest sample with the port it came from; `port=` narrows to one board,
        since a name is unique only within a port (SPEC 2.5, 9.2).

        A GROUP BY over plot_points would scan the whole table on every request. A delete is
        subtracted from the summary; one that cannot be (see _forget_plot_points) has it
        rebuilt from SQL off the loop, once, on the next read. The plain GROUP BY form lives
        on as the tests' oracle (tests/test_store_plot_summary.py).
        """
        await self._settled_plot_summary()
        return self._plot_channels_from_summary(port)

    async def plot_ports_safe(self) -> list[str]:
        """Every port holding stored plot points, sorted; from the same summary."""
        await self._settled_plot_summary()
        return sorted({row_port for row_port, _name in self._plot_summary})

    async def _settled_plot_summary(self) -> None:
        """Rebuild if dirty, and wait out a rebuild already in flight: until its scan lands
        the summary holds only the rows written since it began (a false "no such channel")."""
        if self._plot_dirty or self._plot_lock.locked():
            await self._rebuild_plot_summary()

    def _note_plot(self, row: dict[str, Any], plot: list[p.PlotPoint]) -> None:
        """Fold one committed line's plot points into the summary (writer task only)."""
        line_id, ts, port = row["id"], row["ts"], row["port"]
        summary = self._plot_summary
        for tick_ms, sid, name, value in plot:
            stat = summary.get((port, name))
            if stat is None:
                summary[(port, name)] = _PlotStat(sid, value, tick_ms, ts, line_id, 1)
                if self._plot_lock.locked():
                    continue   # a rebuild's scan adds the older points and applies the cap
                if (port, name) in self._plot_evicted:
                    self._plot_dirty = True   # its older points are uncounted
                if self._plot_counts is None:
                    self._plot_counts = collections.Counter(k[0] for k in summary)
                else:
                    self._plot_counts[port] += 1
                if self._plot_counts[port] > p.ADHOC_NAMES_MAX:
                    self._plot_evicted.update(_keep_recent_names(summary, port))
                    self._plot_counts = None
            else:
                stat.count += 1
                if line_id >= stat.last_line_id:
                    stat.sid, stat.last_value, stat.last_tick = sid, value, tick_ms
                    stat.last_ts, stat.last_line_id = ts, line_id

    def _plot_channels_from_summary(self, port: str | None) -> list[dict[str, Any]]:
        """The endpoint's rows, merged across ports unless `port` narrows to one."""
        merged: dict[str, dict[str, Any]] = {}
        for (row_port, name), stat in self._plot_summary.items():
            if port is not None and row_port != port:
                continue
            cur = merged.get(name)
            if cur is None:
                merged[name] = {
                    "name": name, "sid": stat.sid, "last_value": stat.last_value,
                    "last_tick": stat.last_tick, "last_ts": stat.last_ts, "port": row_port,
                    "last_line_id": stat.last_line_id, "count": stat.count,
                }
                continue
            cur["count"] += stat.count
            if stat.last_line_id > cur["last_line_id"]:
                cur.update(
                    sid=stat.sid, last_value=stat.last_value, last_tick=stat.last_tick,
                    last_ts=stat.last_ts, port=row_port, last_line_id=stat.last_line_id,
                )
        return [merged[name] for name in sorted(merged)]

    def _scan_plot_summary(
        self, conn: sqlite3.Connection | None = None, high: int = 0
    ) -> dict[tuple[str, str], _PlotStat]:
        """The summary rebuilt from SQL, over lines with id <= `high` (the rebuild path).

        Joining every point to its line for the port was the whole cost (15 s at 4.4M
        points), so only the ports with the fewest lines are joined, driven from their own
        lines; the busiest port's counts are the per-name totals, which the covering
        (name, line_id) index gives without touching `lines`, minus theirs. 2.4 s there.

        The statements share one read transaction: a delete committed between two of them
        mixed snapshots, giving wrong counts or a vanished newest point (a TypeError).
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        c.execute("BEGIN")   # no caller holds a transaction open (the writer commits in-step)
        try:
            return self._scan_plot_rows(c, high)
        finally:
            c.rollback()

    def _scan_plot_rows(
        self, c: sqlite3.Connection, high: int
    ) -> dict[tuple[str, str], _PlotStat]:
        """_scan_plot_summary's statements, on a connection already in a read snapshot."""
        totals = {
            name: count for name, count in c.execute(
                "SELECT name, COUNT(*) FROM plot_points INDEXED BY idx_plot_name_line "
                "WHERE line_id <= ? GROUP BY name", (high,)
            )
        }
        if not totals:
            return {}
        ports = self.stored_ports(c, include_daemon=True)
        sizes = {
            port: c.execute(
                "SELECT COUNT(*) FROM lines WHERE port = ? AND id <= ?", (port, high)
            ).fetchone()[0]
            for port in ports
        }
        busiest = max(sizes, key=sizes.__getitem__)
        newest: dict[tuple[str, str], tuple[int, int]] = {}   # key -> (line_id, count)
        for port in ports:
            if port == busiest:
                continue
            for name, line_id, count in c.execute(
                "SELECT pp.name, MAX(pp.line_id), COUNT(*) "
                "FROM lines li INDEXED BY idx_lines_port_id "
                "CROSS JOIN plot_points pp ON pp.line_id = li.id "
                "WHERE li.port = ? AND li.id <= ? GROUP BY pp.name", (port, high)
            ):
                newest[(port, name)] = (line_id, count)
                totals[name] -= count
        for name, count in totals.items():
            if count <= 0:
                continue
            # Its newest point on the busiest port: normally the name's newest point.
            row = c.execute(
                "SELECT pp.line_id FROM plot_points pp INDEXED BY idx_plot_name_line "
                "CROSS JOIN lines l ON l.id = pp.line_id "
                "WHERE pp.name = ? AND pp.line_id <= ? AND l.port = ? "
                "ORDER BY pp.line_id DESC LIMIT 1", (name, high, busiest)
            ).fetchone()
            newest[(busiest, name)] = (row[0], count)
        out: dict[tuple[str, str], _PlotStat] = {}
        for (port, name), (line_id, count) in newest.items():
            sid, value, tick, ts = c.execute(
                "SELECT pp.sid, pp.value, pp.tick_ms, l.ts FROM plot_points pp "
                "INDEXED BY idx_plot_name_line CROSS JOIN lines l ON l.id = pp.line_id "
                # The line's last point of that name, as _note_plot keeps.
                "WHERE pp.name = ? AND pp.line_id = ? ORDER BY pp.rowid DESC LIMIT 1",
                (name, line_id),
            ).fetchone()
            out[(port, name)] = _PlotStat(sid, value, tick, ts, line_id, count)
        return out

    async def _rebuild_plot_summary(self) -> None:
        """Rebuild the summary from SQL without stopping the writer.

        Everything with id <= `high` is committed when the scan is launched, and the writer
        keeps folding newer lines into a fresh dict meanwhile; the two are disjoint by id,
        so the merge is exact. A delete during the scan re-dirties the summary, and the
        next read scans again: at most one chunk stale, never rebuilt in a loop. A new name
        does not, evicted before or not: the merge gives it its older points.
        """
        async with self._plot_lock:
            if not self._plot_dirty:
                return
            self._plot_dirty = False
            high = self._next_id - 1
            self._plot_summary = live = {}
            self._plot_counts = None
            try:
                scanned = await self._offload(self._scan_plot_summary, high=high)
            except BaseException:
                self._plot_dirty = True   # or the half-built summary stands until a delete
                raise
            for key, stat in live.items():
                base = scanned.get(key)
                if base is not None:
                    stat.count += base.count
                scanned[key] = stat
            # Every key left is counted in full, so only what this drops is evicted now.
            self._plot_evicted = set(_keep_recent_names(scanned))
            self._plot_summary = scanned
            self._plot_counts = None

    def query_plot_series(
        self,
        *,
        name: str,
        port: str | None = None,
        last_ms: int | None = None,
        since_id: int | None = None,
        id_from: int | None = None,
        id_to: int | None = None,
        limit: int = 10000,
        decimate: int = 1,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """History for one channel, chronological (ascending line_id).

        `decimate` > 1 reduces a long window with **min/max** decimation: the matched
        points are cut into buckets of N (counting back from the newest) and each bucket
        contributes its lowest and highest sample. Keeping every Nth point instead is
        cheaper to write but aliases - a spike that falls between two kept samples vanishes
        entirely, which is exactly the event someone opens a plot to find. Min/max keeps the
        envelope, so a transient still shows up as a spike, just with less detail around it.
        A bucket therefore yields up to 2 points, so the reduction is about N/2, not N.

        `limit` caps the points considered (newest kept) before decimation.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        limit = max(0, min(int(limit), 100000))
        decimate = max(1, int(decimate))
        # plot_points carries no port column, but every row joins to its line, which does
        # - the same route query_can_frames already takes. Without the port term, two
        # boards declaring the same channel name interleaved into one series, with
        # non-monotonic ticks and one board's samples reported in the other's unit.
        window, wparams = self._window_terms(
            id_from=id_from, id_to=id_to, port=port, last_ms=last_ms, conn=conn,
            id_col="pp.line_id", port_col="l.port", ts_col="l.ts",
        )
        clauses = ["pp.name = ?", *window]
        params: list[Any] = [name, *wparams]
        if since_id is not None:
            clauses.append("pp.line_id > ?")
            params.append(since_id)
        where = " AND ".join(clauses)
        # The newest `limit` points first, walking idx_plot_name_line back from the top:
        # numbering the whole matching set before applying the cap cost 8.8 s against
        # 17 ms for a channel with 1.2M points. CROSS JOIN keeps plot_points outermost.
        newest = (
            "SELECT pp.line_id, l.ts, pp.tick_ms, pp.value "
            "FROM plot_points pp CROSS JOIN lines l ON l.id = pp.line_id "
            f"WHERE {where} ORDER BY pp.line_id DESC LIMIT ?"
        )
        if decimate == 1:
            rows = c.execute(newest, (*params, limit)).fetchall()
            return [dict(r) for r in reversed(rows)]
        # Rank each bucket's points by value in both directions; rank 1 in either is the
        # bucket's min or max. The rn tie-break makes the choice deterministic when several
        # samples share the extreme value, and collapses to one row when min and max are
        # the same sample. rn counts from the newest, so the buckets keep recent data whole.
        sql = (
            "SELECT line_id, ts, tick_ms, value FROM ("
            "  SELECT line_id, ts, tick_ms, value, rn,"
            "         ROW_NUMBER() OVER (PARTITION BY (rn - 1) / ? ORDER BY value, rn) AS lo,"
            "         ROW_NUMBER() OVER (PARTITION BY (rn - 1) / ? ORDER BY value DESC, rn) AS hi"
            "  FROM (SELECT line_id, ts, tick_ms, value,"
            "               ROW_NUMBER() OVER (ORDER BY line_id DESC) AS rn"
            f"        FROM ({newest}))"
            ") WHERE lo = 1 OR hi = 1 ORDER BY line_id"
        )
        rows = c.execute(sql, (decimate, decimate, *params, limit)).fetchall()
        return [dict(r) for r in rows]

    async def query_plot_series_safe(self, **kwargs: Any) -> list[dict[str, Any]]:
        """query_plot_series, off the loop (see _offload).

        The window-function scan can touch up to 100k rows of the matching set.
        """
        return await self._offload(self.query_plot_series, **kwargs)

    def query_plot_history(
        self,
        *,
        names: list[str],
        port: str,
        id_from: int | None = None,
        id_to: int | None = None,
        from_ts: float | None = None,
        bucket_ms: int = 0,
        budget_s: float = PLOT_HISTORY_BUDGET_S,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """A long window of one port's channels, as whole samples on one set of lines.

        `query_plot_series` reduces each channel alone, so two channels of a stream come back
        on different lines, which one x axis draws as gaps, and an enum or 0/1 lane loses its
        edges. Here the window is cut into buckets of `bucket_ms`; every channel names its
        first, last, lowest and highest sample of each, and every line named comes back with
        the value of every channel on it. A bucket of 0 keeps every sample.

        Newest bucket first, until the window is read, `budget_s` is spent or the page is full:
        a session can hold more points than one request should scan. `more` says the read
        stopped short, and `from_id` is the lowest line it covers, so the next page is
        `id_to = from_id - 1`.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        floor = max(1, id_from or 1)
        if from_ts is not None:
            floor = max(floor, self._capture_floor(c, from_ts))
        hi = self._next_id - 1 if id_to is None else id_to
        width = bucket_ms / 1000.0
        # CROSS JOIN as in query_plot_series: plot_points outermost, its port off the line.
        src = (
            "FROM plot_points pp CROSS JOIN lines l ON l.id = pp.line_id "
            "WHERE pp.name = ? AND pp.line_id >= ? AND pp.line_id <= ? AND l.port = ?"
        )
        deadline = time.monotonic() + budget_s
        picked: set[int] = set()
        more = True
        sought = False
        while True:
            # `src` walks every port's points of a name, so the port's own newest line bounds it
            # first, and then the search goes in steps: another board can hold most of them.
            line = c.execute(
                "SELECT MAX(id) FROM lines WHERE port = ? AND id <= ?", (port, hi),
            ).fetchone()[0]
            if line is None or line < floor:
                more, hi = False, floor - 1
                break
            if sought and (time.monotonic() >= deadline or len(picked) >= PLOT_HISTORY_ROWS):
                break
            sought = True
            hi = int(line)
            low = max(floor, hi - PLOT_HISTORY_SEEK_LINES + 1)
            newest = None
            for name in names:
                row = c.execute(
                    f"SELECT pp.line_id, l.ts {src} ORDER BY pp.line_id DESC LIMIT 1",
                    (name, low if newest is None else newest[0] + 1, hi, port),
                ).fetchone()
                newest = newest if row is None else row
            if newest is None:
                hi = low - 1
                continue
            top = int(newest[0])
            lo = max(floor, self._bucket_start(c, port, top, newest[1], width))
            for name in names:
                args = (name, lo, top, port)
                for pick in (
                    f"SELECT MIN(pp.line_id), 0 {src}", f"SELECT MAX(pp.line_id), 0 {src}",
                    f"SELECT pp.line_id, MIN(pp.value) {src}",
                    f"SELECT pp.line_id, MAX(pp.value) {src}",
                ):
                    got = c.execute(pick, args).fetchone()[0]
                    if got is None:
                        break   # none of this channel here
                    picked.add(got)
            hi = lo - 1
        rows: dict[int, list[Any]] = {}
        column = {name: i for i, name in enumerate(names)}
        ids = sorted(picked)
        for at in range(0, len(ids), 500):
            part = ids[at:at + 500]
            for line_id, ts, tick, name, value in c.execute(
                "SELECT pp.line_id, l.ts, pp.tick_ms, pp.name, pp.value "
                "FROM plot_points pp JOIN lines l ON l.id = pp.line_id "
                f"WHERE pp.line_id IN ({','.join('?' * len(part))}) ORDER BY pp.line_id",
                part,
            ):
                if name not in column:
                    continue
                row = rows.setdefault(line_id, [line_id, ts, tick, [None] * len(names)])
                row[3][column[name]] = value
        return {"rows": list(rows.values()), "from_id": hi + 1, "more": more}

    def _capture_floor(self, c: sqlite3.Connection, from_ts: float) -> int:
        """The first line of a window from `from_ts`, in capture order.

        `_window_id_floor` takes the newest row stamped before the window. Where the clock
        stepped back over `from_ts`, that can be a row from after the step, and the rows from
        before the step are in the window too: they are the lower ids stamped just past
        `from_ts`, so the floor belongs below them.
        """
        floor = self._window_id_floor(from_ts, c)
        while floor > 1:
            earlier = c.execute(
                "SELECT id FROM lines WHERE ts >= ? AND ts < ? AND id < ? ORDER BY ts LIMIT 1",
                (from_ts, from_ts + PLOT_HISTORY_STEP_S, floor - 1),
            ).fetchone()
            if earlier is None:
                break
            row = c.execute(
                "SELECT id FROM lines WHERE ts < ? AND id < ? ORDER BY ts DESC LIMIT 1",
                (from_ts - WINDOW_TS_SLACK_S, earlier[0]),
            ).fetchone()
            floor = 1 if row is None else int(row[0]) + 1
        return floor

    @staticmethod
    def _bucket_start(
        c: sqlite3.Connection, port: str, top: int, ts: float, width: float,
    ) -> int:
        """The first line of the `width`-second bucket the sample at line `top` is in.

        A bucket is a run of ids, so a row stamped a little out of order stays with its
        neighbours. It is searched for down from `top` and not through the `ts` index: where the
        clock stepped back, the index also finds lines of the same times from the other side of
        the step, and one bucket would take in everything between. Only `port`'s lines are
        looked at: another port's can be stamped behind them.
        """
        if width <= 0:
            return top
        start = math.floor(ts / width) * width
        end = start + width + WINDOW_TS_SLACK_S

        def inside(line_id: int) -> bool:
            at = c.execute(
                "SELECT ts FROM lines WHERE port = ? AND id >= ? ORDER BY id LIMIT 1",
                (port, line_id),
            ).fetchone()
            return start <= at[0] <= end

        hi, stride = top, 1   # inside(hi)
        while True:
            if hi == 1:
                return 1
            lo = max(1, top - stride)
            if not inside(lo):
                break
            hi, stride = lo, stride * 2
        while hi - lo > 1:
            mid = (lo + hi) // 2
            lo, hi = (lo, mid) if inside(mid) else (mid, hi)
        return hi

    async def query_plot_history_safe(self, **kwargs: Any) -> dict[str, Any]:
        """query_plot_history, off the loop (see _offload)."""
        return await self._offload(self.query_plot_history, **kwargs)

    def plot_streams(
        self, *, id_from: int, id_to: int, conn: sqlite3.Connection | None = None,
    ) -> list[tuple[str, str | None, list[str]]]:
        """Each (port, stream) in an id window with its channel names, in definition order.

        Per port, since a sid is unique only within one (SPEC 2.5). Insertion order (rowid)
        is declaration order: a sample is flattened into points in the order its `!pd`
        names them, bit lanes included. A port's ad-hoc `!p` points have no sid and come
        after its streams as one group.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        rows = c.execute(
            "SELECT l.port AS port, pp.sid AS sid, pp.name AS name, MIN(pp.rowid) AS first_row "
            "FROM plot_points pp JOIN lines l ON l.id = pp.line_id "
            "WHERE pp.line_id BETWEEN ? AND ? GROUP BY l.port, pp.sid, pp.name "
            "ORDER BY l.port, pp.sid IS NULL, pp.sid, first_row",
            (id_from, id_to),
        ).fetchall()
        out: dict[tuple[str, str | None], list[str]] = {}
        for r in rows:
            out.setdefault((r["port"], r["sid"]), []).append(r["name"])
        return [(port, sid, names) for (port, sid), names in out.items()]

    async def plot_streams_safe(
        self, **kwargs: Any
    ) -> list[tuple[str, str | None, list[str]]]:
        """plot_streams, off the loop (see _offload). The GROUP BY scans the window."""
        return await self._offload(self.plot_streams, **kwargs)

    def _export_where(
        self, names: list[str] | None, last_ms: int | None,
        id_from: int | None = None, id_to: int | None = None,
        conn: sqlite3.Connection | None = None, port: str | None = None,
        until_ts: float | None = None, since_ts: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
    ) -> tuple[str, list[Any]]:
        # `conn` is threaded through rather than defaulted to self._conn: iter_plot_export
        # streams on a private connection off the loop, and a sqlite3 connection may not be
        # used from another thread.
        window, wparams = self._window_terms(
            id_from=id_from, id_to=id_to, last_ms=last_ms, since_ts=since_ts,
            until_ts=until_ts, floor_ts=floor_ts, ceil_ts=ceil_ts, conn=conn,
            id_col="pp.line_id", ts_col="l.ts", port=port, port_col="l.port",
        )
        if names is None:   # every channel
            return " AND ".join(window) or "1", wparams
        clauses = [f"pp.name IN ({','.join('?' * len(names))})", *window]
        return " AND ".join(clauses), [*names, *wparams]

    def export_sids(
        self, *, names: list[str] | None, last_ms: int | None = None,
        id_from: int | None = None, id_to: int | None = None,
        conn: sqlite3.Connection | None = None, port: str | None = None,
        until_ts: float | None = None, since_ts: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
    ) -> list[Any]:
        """Distinct sids among the export rows (to reject a multi-stream wide export).

        The result is tiny, but the DISTINCT still scans every matching row, so callers
        on the event loop should prefer `export_sids_safe`.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        if names == []:
            return []
        where, params = self._export_where(
            names, last_ms, id_from, id_to, conn, port, until_ts, since_ts, floor_ts, ceil_ts
        )
        # CROSS JOIN: driven from idx_plot_name_line whatever the planner guesses of a
        # `port` filter, which otherwise walks every line of the port (REVIEW class 20).
        sql = (
            "SELECT DISTINCT pp.sid FROM plot_points pp CROSS JOIN lines l ON l.id = pp.line_id "
            f"WHERE {where}"
        )
        return [r["sid"] for r in c.execute(sql, params).fetchall()]

    async def export_sids_safe(self, **kwargs: Any) -> list[Any]:
        """export_sids, off the loop (see _offload). A DISTINCT scan over plot_points."""
        return await self._offload(self.export_sids, **kwargs)

    def export_names(
        self, *, sid: str | None, conn: sqlite3.Connection | None = None,
        **window: Any,
    ) -> list[str]:
        """Every name stream `sid` has in a window, sorted."""
        c = conn if conn is not None else self._conn
        assert c is not None
        where, params = self._export_where(None, None, conn=conn, **window)
        sql = (
            "SELECT DISTINCT pp.name FROM plot_points pp CROSS JOIN lines l ON l.id = pp.line_id "
            f"WHERE {where} AND pp.sid IS ? ORDER BY pp.name"
        )
        return [r["name"] for r in c.execute(sql, [*params, sid]).fetchall()]

    async def export_names_safe(self, **kwargs: Any) -> list[str]:
        """export_names, off the loop (see _offload)."""
        return await self._offload(self.export_names, **kwargs)

    def stored_plot_names(self) -> list[str]:
        """Every channel name with a stored point, sorted: one idx_plot_name_line seek each.
        The plot summary holds only the most recent ones (_keep_recent_names)."""
        assert self._conn is not None
        return [r[0] for r in self._conn.execute(
            "WITH RECURSIVE n(name) AS (SELECT MIN(name) FROM plot_points UNION ALL "
            "SELECT (SELECT MIN(name) FROM plot_points WHERE name > n.name) FROM n "
            "WHERE n.name IS NOT NULL) SELECT name FROM n WHERE name IS NOT NULL"
        )]

    def plot_defs(
        self, *, port: str | None, since_id: int, id_to: int | None, limit: int = 1000,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """A page of `!pd` rows after `since_id`, ascending, and whether more follow.

        Not a `match` query: a definition is rebroadcast every few seconds at most, so a
        window is nearly all other events, and a Python call for each one took 3.1 s at 3M
        lines against 0.5 s here, with an export's first byte waiting on it.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        ports = "" if port is None else "port = ? AND "
        rows = c.execute(
            f"SELECT id, port, raw FROM lines{_lines_index(port, ['event'])} WHERE {ports}"
            "chan = 'event' AND id > ? AND id <= ? AND raw GLOB '!pd *' ORDER BY id LIMIT ?",
            [*([] if port is None else [port]), since_id,
             _MAX_LINE_ID if id_to is None else id_to, limit + 1],
        ).fetchall()
        return [dict(r) for r in rows[:limit]], len(rows) > limit

    async def plot_defs_safe(self, **kwargs: Any) -> tuple[list[dict[str, Any]], bool]:
        """plot_defs, off the loop (see _offload)."""
        return await self._offload(self.plot_defs, **kwargs)

    def first_export_line_id(
        self,
        *,
        names: list[str] | None,
        last_ms: int | None = None,
        id_from: int | None = None,
        id_to: int | None = None,
        conn: sqlite3.Connection | None = None,
        port: str | None = None,
        until_ts: float | None = None,
        since_ts: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
    ) -> int | None:
        """The line_id of the first row `iter_plot_export` would yield, or None if none.

        The line that anchors `decode` to the `!pd` definitions in force at the window's
        start.
        """
        if names == []:
            return None
        conn = conn if conn is not None else self._conn
        assert conn is not None
        window, wparams = self._window_terms(
            id_from=id_from, id_to=id_to, last_ms=last_ms, since_ts=since_ts,
            until_ts=until_ts, floor_ts=floor_ts, ceil_ts=ceil_ts, conn=conn,
            id_col="pp.line_id", ts_col="l.ts", port=port, port_col="l.port",
        )
        if names is None:
            first = conn.execute(
                "SELECT pp.line_id FROM plot_points pp INDEXED BY idx_plot_line "
                "CROSS JOIN lines l ON l.id = pp.line_id "
                f"WHERE {' AND '.join(window) or '1'} ORDER BY pp.line_id LIMIT 1", wparams,
            ).fetchone()
            return None if first is None else int(first[0])
        # One LIMIT 1 seek per name along idx_plot_name_line, then the least: `name IN (..)
        # ORDER BY line_id LIMIT 1` sorted every match of two or more names first.
        wanted = list(dict.fromkeys(names))
        where = " AND ".join(["pp.name = n.name", *window])
        sql = (
            f"WITH n(name) AS (VALUES {','.join(['(?)'] * len(wanted))}) "
            "SELECT MIN((SELECT pp.line_id FROM plot_points pp "
            f"CROSS JOIN lines l ON l.id = pp.line_id WHERE {where} "
            "ORDER BY pp.line_id LIMIT 1)) FROM n"
        )
        first = conn.execute(sql, (*wanted, *wparams)).fetchone()[0]
        return None if first is None else int(first)

    async def first_export_line_id_safe(self, **kwargs: Any) -> int | None:
        """first_export_line_id, off the loop (see _offload): it seeks over plot_points."""
        return await self._offload(self.first_export_line_id, **kwargs)

    def iter_plot_export(
        self,
        *,
        names: list[str] | None,
        last_ms: int | None = None,
        id_from: int | None = None,
        id_to: int | None = None,
        port: str | None = None,
        until_ts: float | None = None,
        since_ts: float | None = None,
        floor_ts: float | None = None,
        ceil_ts: float | None = None,
    ):
        """Yield long-format export rows, ordered by (line_id, name), a page at a time.

        Opens its own read connection (WAL allows concurrent readers), so a million-row
        export never materializes in one list nor blocks the event loop - StreamingResponse
        consumes this generator in a worker thread. The connection allows cross-thread use
        because that pool calls `next()` serially. There is no row cap: a cap can only
        truncate a response whose headers have already gone out, which is
        byte-indistinguishable from a complete CSV.

        Each page is fetched whole before any row is yielded, so no statement (and no read
        snapshot) stays open while the client is slow or gone: a cursor held across yields
        pinned the WAL, which then grew until restart. Pages walk idx_plot_line, already in
        line order, and sort names within a line here: `ORDER BY line_id, name` sorted the
        whole selection before the first byte, spilling to the system temp dir. The window
        is resolved once, and its top frozen at the newest point, so a page does not
        re-evaluate a relative bound (class 44) nor run past the export's start.

        An in-memory DB cannot be reopened, so it falls back to the loop connection, which
        sqlite3 refuses to use from another thread: that generator must therefore be drained
        on the event loop. `open_plot_export` is what a request handler calls, and it is
        what applies that rule.
        """
        if names == []:
            return
        private = self._db_path not in (":memory:", "")
        conn = self._open_export_conn() if private else self._conn
        assert conn is not None
        try:
            with self._export_read(conn):
                where, params = self._export_where(
                    names, last_ms, id_from, id_to, conn, port, until_ts, since_ts, floor_ts,
                    ceil_ts,
                )
                top = conn.execute("SELECT MAX(line_id) FROM plot_points").fetchone()[0] or 0
            sql = (
                "SELECT pp.line_id, l.ts, l.port, pp.tick_ms, pp.sid, pp.name, pp.value "
                "FROM plot_points pp INDEXED BY idx_plot_line "
                "CROSS JOIN lines l ON l.id = pp.line_id "
                f"WHERE {where} AND pp.line_id > ? AND pp.line_id <= ? "
                "ORDER BY pp.line_id LIMIT ?"
            )
            after, limit = 0, _EXPORT_CHUNK
            while True:
                with self._export_read(conn):
                    rows = conn.execute(sql, (*params, after, top, limit)).fetchall()
                if not rows:
                    return
                if len(rows) == limit:
                    # The last line may go on past the page: it is fetched whole next time.
                    last = rows[-1]["line_id"]
                    rows = [r for r in rows if r["line_id"] != last]
                    if not rows:
                        limit *= 2   # one line filled the page
                        continue
                rows.sort(key=lambda r: (r["line_id"], r["name"]))
                for r in rows:
                    yield dict(r)
                after = rows[-1]["line_id"]
        finally:
            if private:
                conn.close()

    async def open_plot_export(self, **kwargs: Any):
        """The export rows for a streaming response: the generator, or a list in memory.

        An in-memory capture has no private connection to stream from, so `iter_plot_export`
        falls back to the loop connection - and StreamingResponse advances the generator on
        a worker thread, where sqlite3 raises ProgrammingError before a single row is
        yielded. The rows are materialized here on the loop instead; an in-memory capture is
        a test/demo configuration, so holding the selection in memory is acceptable. The
        file-backed path streams exactly as before.
        """
        if self._db_path in (":memory:", ""):
            return list(self.iter_plot_export(**kwargs))
        return self.iter_plot_export(**kwargs)

    def _iter_export_pages(
        self, page: Callable[[sqlite3.Connection, int | None], list[dict[str, Any]]],
        key: str, start_id: int | None = None,
    ):
        """Yield every row of a windowed read, ascending, a page at a time.

        The connection rule is `iter_plot_export`'s: a private read connection for a
        file-backed capture, the loop connection for an in-memory one (which cannot be
        reopened, so that generator must be drained on the loop - see `open_lines_export`).
        Paging on the id cursor rather than one unbounded cursor keeps each statement
        inside the 1000-row clamp the underlying reads apply anyway.
        """
        private = self._db_path not in (":memory:", "")
        conn = self._open_export_conn() if private else self._conn
        assert conn is not None
        try:
            since_id = start_id
            while True:
                with self._export_read(conn):
                    rows = page(conn, since_id)
                if not rows:
                    return
                yield from rows
                since_id = rows[-1][key]
        finally:
            if private:
                conn.close()

    def iter_lines_export(self, **filters: Any):
        """Every matching line, ascending by id, for a streaming export (no limit)."""
        start_id = filters.pop("since_id", None)
        # _query_lines_on, not query_lines: it re-arms the match budget per page, so a long
        # export is not stopped by a deadline armed when the connection was opened.
        return self._iter_export_pages(
            lambda conn, since_id: self._query_lines_on(
                conn, since_id=since_id, limit=_EXPORT_PAGE, order="asc", **filters
            )[0],
            "id", start_id,
        )

    def iter_can_export(self, **filters: Any):
        """Every matching CAN frame, ascending by line id, for a streaming export."""
        start_id = filters.pop("since_id", None)
        return self._iter_export_pages(
            lambda conn, since_id: self.query_can_frames(
                conn=conn, since_id=since_id, limit=_EXPORT_PAGE, order="asc", **filters
            )[0],
            "line_id", start_id,
        )

    async def open_lines_export(self, **kwargs: Any):
        """The lines for a streaming response; see `open_plot_export` for the memory rule."""
        if self._db_path in (":memory:", ""):
            return list(self.iter_lines_export(**kwargs))
        return self.iter_lines_export(**kwargs)

    async def open_can_export(self, **kwargs: Any):
        """The CAN frames for a streaming response; see `open_plot_export`."""
        if self._db_path in (":memory:", ""):
            return list(self.iter_can_export(**kwargs))
        return self.iter_can_export(**kwargs)

    def _open_export_conn(self) -> _ReadConn:
        """A private read connection for one streaming export, not one of `_read_conns`
        except while a page is read (see _export_read).

        Its use across threads is safe: StreamingResponse's threadpool advances the generator
        one `next()` at a time, so the connection is never touched concurrently.
        """
        if self._reads_over is not None:
            raise ReadStopped(self._reads_over)
        return self._open_read_conn()

    @contextlib.contextmanager
    def _export_read(self, conn: sqlite3.Connection) -> Iterator[None]:
        """One page of a streaming export, which the loop can cut like any read on a worker
        (_cut_reads): it then raises ReadStopped, as does a page asked for afterwards.

        Listed only for the page: between two, the generator is suspended for as long as the
        client takes, and the stop must not wait for it.
        """
        if not isinstance(conn, _ReadConn):   # in memory: the loop connection, on the loop
            yield
            return
        with self._read_conns_lock:
            if self._reads_over is not None:
                raise ReadStopped(self._reads_over)
            conn.busy = True
            self._read_conns.add(conn)
        try:
            conn.set_progress_handler(lambda: conn.cut, _READ_CHECK_STEPS)
            yield
        except Exception:
            if conn.cut:
                raise ReadStopped(self._reads_over or "read stopped") from None
            raise
        finally:
            with self._read_conns_lock:
                if conn.cut:   # as in _on_read_conn: the close to come needs it cleared
                    conn.cut = False
                    conn.execute("SELECT 1").fetchone()
                conn.busy = False
                self._read_conns.discard(conn)

    # -- retention --------------------------------------------------------------------

    def set_max_db_bytes(self, limit: int) -> None:
        """Live-apply a size cap (SPEC 3.3.1); 0 disables it. Picked up on the next check."""
        self._max_db_bytes = max(0, int(limit))

    def max_db_bytes(self) -> int:
        """The size cap in force. /status reports this, not the configured value: they are
        set together today, but a health surface must show what is applied."""
        return self._max_db_bytes

    def set_min_sessions(self, count: int) -> None:
        """Live-apply the session retention floor (SPEC 3.3.1); 0 disables it."""
        self._min_sessions = max(0, int(count))

    def retention_span(self) -> tuple[int, int] | None:
        """Inclusive (lowest, highest) line ids protected from expiry, or None.

        From the oldest of the newest `min_sessions` ended sessions to the end of the newest
        ended one: the running session and anything after the last ended one age out.

        Age alone is a poor measure of what is worth keeping: a board captured over a quiet
        fortnight would otherwise lose its only recorded run to the calendar. The newest
        `min_sessions` sessions are therefore kept whatever their age, so old data survives
        while there is little of it and only expires once newer runs have accumulated.

        With fewer than `min_sessions` sessions recorded, every session is protected. Lines
        captured while no session was running are not protected, unless they lie inside the
        span.

        Only ended sessions count: a daemon left running is one automatic session, and
        protecting it would bound the capture by nothing.
        """
        assert self._conn is not None
        if self._min_sessions <= 0:
            return None
        row = self._conn.execute(
            "SELECT MIN(start_id), MAX(end_id) FROM (SELECT start_id, end_id FROM sessions "
            "WHERE ended_ts IS NOT NULL ORDER BY id DESC LIMIT ?)",
            (self._min_sessions,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0]), int(row[1])

    def _delete_oldest_chunk(self, limit: int, id_to: int = _MAX_LINE_ID) -> int:
        """Delete up to `limit` of the oldest lines by id, none above `id_to`, and commit (FK
        cascades children)."""
        return self._delete_lines(
            "SELECT id FROM lines WHERE id <= ? ORDER BY id LIMIT ?", (id_to, limit))

    def _delete_range_chunk(self, id_from: int, id_to: int, limit: int) -> int:
        return self._delete_lines(
            "SELECT id FROM lines WHERE id >= ? AND id <= ? ORDER BY id LIMIT ?",
            (id_from, id_to, limit),
        )

    async def delete_range(self, id_from: int, id_to: int) -> int:
        """Delete an explicit id range, in loop-yielding chunks. Returns lines removed.

        This is the deliberate counterpart to retention: retention only ever truncates the
        oldest end of the capture, whereas a purge removes exactly the span asked for, hole
        in the middle and all. Children cascade via the foreign keys, and freed pages are
        handed back where the database was created with incremental auto-vacuum.

        Held under `_sweep_lock` for the whole chunk loop, exactly as the sweeps are: a
        size sweep computes its `want` from the content size up front and then trims all of
        it, even though the purge yielding between chunks had already freed that space -
        measured at ~5000 rows removed beyond the cap's target. Serialising every bulk
        delete lets each one compute against a capture that is not moving under it.
        """
        if id_to < id_from:
            return 0
        return await self._delete_chunks(
            lambda: self._delete_range_chunk(id_from, id_to, self._chunk_rows())
        )

    async def delete_before_ts(self, before_ts: float, *, max_id: int | None = None) -> int:
        """Delete every line stamped before `before_ts` (`purge before_ts`), in chunks.

        By `ts`, not as an id range: `ts` is not monotonic in id (rows queue after they
        are stamped, and the wall clock can step), so the id of the newest row before the
        cutoff also covered newer rows below it and missed older ones above it.

        `max_id` (the span's highest id) keeps rows committed after the span was read out
        of the delete: `before_ts` may lie ahead of now, so they can be stamped before it.
        """
        keep = None if max_id is None else (max_id + 1, _MAX_LINE_ID)
        return await self._delete_chunks(
            lambda: self._delete_expired_chunk(before_ts, self._chunk_rows(), keep)
        )

    def before_ts_span(
        self, before_ts: float, conn: sqlite3.Connection | None = None
    ) -> tuple[int, int | None, int | None]:
        """(count, lowest id, highest id) of the lines `delete_before_ts` would delete.

        A covering walk of idx_lines_ts over those rows: use `before_ts_span_safe` from
        the loop.
        """
        c = conn if conn is not None else self._conn
        assert c is not None
        row = c.execute(
            "SELECT COUNT(*), MIN(id), MAX(id) FROM lines INDEXED BY idx_lines_ts "
            "WHERE ts < ?",
            (before_ts,),
        ).fetchone()
        return int(row[0]), row[1], row[2]

    async def before_ts_span_safe(self, before_ts: float) -> tuple[int, int | None, int | None]:
        """before_ts_span, off the loop (see _offload)."""
        return await self._offload(self.before_ts_span, before_ts=before_ts)

    async def _delete_chunks(self, chunk: Callable[[], int]) -> int:
        """Run `chunk` until it deletes nothing, yielding between chunks, then reclaim."""
        async with self._sweep_lock:
            total = 0
            try:
                while True:
                    n = chunk()
                    if n == 0:
                        break
                    total += n
                    await asyncio.sleep(_CHUNK_YIELD_S)   # let the writer drain between chunks
            except BaseException as exc:
                # The chunks before the failure are committed: say how many.
                assert self._conn is not None
                if self._sweep_refused(exc):   # rolls back and opens the lock episode
                    log.warning("storage: purge stopped after deleting %d lines: the capture "
                                "is locked by another process", total)
                    raise CaptureLocked(
                        f"purge stopped after deleting {total} lines: the capture is locked "
                        "by another process") from None
                with contextlib.suppress(Exception):
                    self._conn.rollback()
                why = _stop_reason(exc) + disk_full_advice(exc, self._db_path)
                log.warning("storage: purge stopped after deleting %d lines: %s", total, why)
                if isinstance(exc, Exception):
                    raise StoreError(
                        f"purge stopped after deleting {total} lines: {why}") from exc
                raise
            if total:
                assert self._conn is not None
                with contextlib.suppress(Exception):
                    _reclaim_pages(self._conn)
            return total

    def _estimated_rows(self) -> int:
        """The number of rows in `lines`.

        This was once MAX(id) - MIN(id) + 1, on the reasoning that ids are dense because
        only the oldest are ever deleted. `delete_range` breaks that assumption by design
        ("a hole in the middle and all"), and the error is not benign: an inflated count
        deflates bytes_per_row, which inflates `want`, which is then clamped against the
        same inflated count. Measured after one mid-capture purge, a 4 MiB cap deleted all
        100k remaining rows instead of the ~37k needed. A COUNT(*) rides idx_lines_ts and
        only runs while the daemon is already over its cap, so the scan is worth its cost.
        """
        assert self._conn is not None
        return int(self._conn.execute("SELECT COUNT(*) FROM lines").fetchone()[0])

    def content_bytes(self) -> int:
        """Bytes of live content: allocated pages minus the freelist.

        This, not the file size, is what the size cap is measured against. SQLite does not
        hand space back to the filesystem on DELETE; it keeps the pages on a freelist and
        reuses them. A cap applied to the file size would therefore still read "too big"
        after a trim and keep deleting until the capture was empty. Free pages are exactly
        the space the next lines will occupy, so excluding them makes the cap converge and
        the file plateau. The WAL is left out deliberately: the auto-checkpoint bounds it
        while no reader pins an old snapshot (streamed exports release theirs between
        pages), and `journal_size_limit` truncates it after, so it is overhead, not growth.
        """
        assert self._conn is not None
        if self.capture_error is not None:
            return 0   # the connection is closed; /status says why
        page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = self._conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
        return max(0, (page_count - freelist)) * page_size

    async def _trim_oldest(self, want: int, id_to: int = _MAX_LINE_ID) -> int:
        """Delete up to `want` of the oldest lines, none above `id_to`, in loop-yielding
        chunks."""
        dropped = 0
        while dropped < want:
            n = self._delete_oldest_chunk(min(self._chunk_rows(), want - dropped), id_to)
            if n == 0:
                break
            dropped += n
            # Counted per committed chunk, so a sweep cut short still counts what went.
            self.lines_trimmed += n
            self._trim_unannounced += n
            await asyncio.sleep(_CHUNK_YIELD_S)   # let the writer drain between chunks
        return dropped

    async def _sweep_size_async(self) -> int:
        """Trim the oldest lines until live content fits under the size cap.

        The target is 90% of the cap: without that headroom the next check would trim
        again immediately and the daemon would spend its life deleting a few rows at a
        time. Only ever removes the oldest lines, so a capture is truncated at its start,
        never sampled or holed in the middle.

        The session floor does not hold here: strictly oldest first, so a protected run goes
        only once nothing older is left, and before anything newer than it. Sparing it would
        either turn the cap into no cap at all or spend the run being captured now. Trimming
        into it is logged.
        """
        async with self._sweep_lock:
            return await self._sweep_size_locked()

    async def _sweep_size_reported(self) -> int:
        """The size sweep plus its sys row: every trim, startup's included, is recorded in
        the capture itself (SPEC 3.2), not only in the daemon's log. A sweep cut short
        records what it had deleted; one whose row could not be queued is folded into the
        next sweep's."""
        try:
            trimmed = await self._sweep_size_async()
        except BaseException as exc:
            self._sweep_row("_trim_unannounced", self._trim_row, exc)
            raise
        fut = self._sweep_row("_trim_unannounced", self._trim_row)
        if fut is not None:
            await fut
        return trimmed

    def _trim_row(self, n: int) -> str:
        caps = " and ".join(str(c) for c in self._trim_caps)
        plural = "s" if len(self._trim_caps) > 1 else ""
        return f"storage: trimmed {n} oldest lines to stay under the {caps} byte cap{plural}"

    def _sweep_row(
        self, pending: str, text: Callable[[int], str], exc: BaseException | None = None,
    ) -> asyncio.Future | None:
        """Queue the sys row for the lines counted in attribute `pending`, without
        suspending (a cancelled sweep reaches here too), and zero it. With `exc` the row
        says the sweep stopped early. None when there is nothing to record or no room: the
        count then stays pending for the next sweep, and the log has it meanwhile, since
        at stop there is no next sweep."""
        n = getattr(self, pending)
        if not n:
            return None
        raw = text(n)
        if exc is not None:
            raw += f"; the sweep stopped early: {_stop_reason(exc)}"
        try:
            fut = self.submit_line_nowait(ts=time.time(), port="", dir="-", chan="sys",
                                          seq=None, raw=raw)
        except (asyncio.QueueFull, StoreError) as qexc:
            why = "write queue full" if isinstance(qexc, asyncio.QueueFull) else str(qexc)
            log.warning("%s; not recorded in the capture: %s", raw, why)
            return None
        setattr(self, pending, 0)
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        log.warning("%s", raw)
        return fut

    async def _sweep_size_locked(self) -> int:
        cap = self._max_db_bytes
        if not cap:
            return 0
        used = self.content_bytes()
        if used <= cap:
            return 0
        rows = self._estimated_rows()
        if rows <= 0:
            return 0
        bytes_per_row = max(1.0, used / rows)
        if not self._trim_unannounced:
            self._trim_caps = [cap]
        elif cap not in self._trim_caps:
            self._trim_caps.append(cap)   # a carried count trimmed under another cap
        excess = used - int(cap * 0.9)
        want = min(rows, max(1, int(excess / bytes_per_row)))
        span = self.retention_span()
        dropped = 0
        if span is not None:
            dropped = await self._trim_oldest(want, span[0] - 1)
            protected = await self._trim_oldest(want - dropped, span[1])
            if protected:
                dropped += protected
                log.warning(
                    "storage: the protected sessions (min_sessions %d) and what came after "
                    "them exceed the %d byte cap; trimmed %d of their oldest lines to keep "
                    "the cap a real bound", self._min_sessions, cap, protected,
                )
        dropped += await self._trim_oldest(want - dropped)
        if dropped:
            # Return the freed pages to the filesystem where the database was created with
            # incremental auto-vacuum (see start()); a no-op on one that was not, where the
            # file simply plateaus at its high-water mark instead.
            with contextlib.suppress(Exception):
                _reclaim_pages(self._conn)
        return dropped

    def _delete_expired_chunk(
        self, cutoff: float, limit: int, keep: tuple[int, int] | None,
        since: float | None = None,
    ) -> int:
        """Delete up to `limit` expired lines and commit. `DELETE ... LIMIT` needs a compile

        option the stdlib build lacks, so the bounded delete is expressed as a subselect.
        The FK cascade drops each line's can_frames/plot_points rows. `keep` is an inclusive
        id range left alone: the protected sessions however old they are (retention_span),
        or the rows a purge committed after its span (delete_before_ts).

        `ORDER BY ts`, not `ORDER BY id`: ordering by id made the planner prefer the table
        btree over idx_lines_ts and read every `raw` blob, and the LIMIT only cuts that
        short when rows really are expired. Nothing expired is the steady state of a
        capture inside its retention window, and that case scanned the whole table on the
        event loop every sweep (45 ms at 300k rows, linear from there). On the ts index the
        expired range is simply empty. Age is `ts`, so this selects by `ts` alone: `ts` is
        not monotonic in id, and an id bound would keep old rows and take new ones.

        `since` bounds the walk below (see _sweep_retention_locked): with a floor, every
        protected expired row would otherwise be read and rejected on each sweep.
        """
        terms, params = ["ts < ?"], [cutoff]
        if since is not None:
            terms.append("ts >= ?")
            params.append(since)
        if keep is not None:
            terms.append("(id < ? OR id > ?)")
            params.extend(keep)
        return self._delete_lines(
            f"SELECT id FROM lines WHERE {' AND '.join(terms)} ORDER BY ts LIMIT ?",
            (*params, limit),
        )

    async def _sweep_retention_async(self) -> int:
        """Chunked retention that yields the loop between chunks so ingestion keeps draining.

        A large one-shot DELETE would hold the write lock and stall the writer task; each
        chunk commits and then a short sleep lets the writer run its own batch.
        The session floor is absolute here: age expiry never touches a protected run, so a
        quiet fortnight cannot cost you the only capture you have.
        """
        async with self._sweep_lock:
            return await self._sweep_retention_locked()

    async def _sweep_retention_locked(self) -> int:
        cutoff = time.time() - self._retention_days * 86400
        self._expiry_cutoff = cutoff
        span = self.retention_span()
        # The last full sweep deleted everything older than its cutoff outside its protected
        # span, so while the span still covers the last one (None, nothing protected, is
        # covered by anything) the walk starts at that cutoff: rows the span protects are
        # otherwise read and rejected hourly, on the loop. A span that shrank unprotects
        # rows of any age, so it walks everything, as does a row the writer committed below
        # that cutoff since (_check_stamp_order).
        since, start = None, self._last_age_sweep
        if start is not None:
            last_cutoff, last_span = start
            if last_span is None or (
                span is not None and span[0] <= last_span[0] and span[1] >= last_span[1]
            ):
                since = last_cutoff
        total = 0
        while True:
            limit = self._chunk_rows()
            n = self._delete_expired_chunk(cutoff, limit, span, since)
            total += n
            self.lines_expired += n   # per committed chunk, as _trim_oldest
            self._expire_unannounced += n
            if n < limit:
                if self._last_age_sweep is start:   # else an old row landed mid-sweep
                    self._last_age_sweep = (cutoff, span)
                return total
            await asyncio.sleep(_CHUNK_YIELD_S)

    async def _sweep_retention_reported(self) -> int:
        """The age sweep plus its sys row and log line: every expiry is recorded in the
        capture itself, since a clock stepped forward can expire a whole capture. Cut
        short, as _sweep_size_reported."""
        try:
            expired = await self._sweep_retention_async()
        except BaseException as exc:
            self._sweep_row("_expire_unannounced", self._expiry_row, exc)
            raise
        fut = self._sweep_row("_expire_unannounced", self._expiry_row)
        if fut is not None:
            await fut
        return expired

    def _expiry_row(self, n: int) -> str:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._expiry_cutoff))
        return f"storage: expired {n} lines older than {when}"

    async def _retention_loop(self) -> None:
        """Periodic maintenance: the size cap on a short tick, the age sweep hourly.

        The two run on different clocks because they answer to different things. Age
        retention only changes as the wall clock advances, so hourly is plenty. The size
        cap has to react to the capture rate, which can be four orders of magnitude apart
        between a quiet board and a saturated link, so it is checked every minute - three
        pragma reads, cheap enough to run when nothing is close to the cap.
        """
        ticks = 0
        while True:
            await asyncio.sleep(_SIZE_CHECK_S)
            ticks += 1
            await self.sweep_tick(ticks)

    def _reclaim_backlog(self) -> None:
        """Hand back one bounded slice of the freelist when there is a backlog worth it."""
        assert self._conn is not None
        freelist = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
        if freelist >= _RECLAIM_MIN_PAGES:
            _reclaim_pages(self._conn)

    async def sweep_tick(self, tick: int = _RETENTION_TICKS) -> int:
        """One maintenance tick: the size cap, its sys row, and the age sweep when due.

        Separated from the sleeping so it is drivable. The sweeps themselves were already
        testable, but everything wrapped around them - the hourly cadence, the guard that
        keeps a failed sweep from killing the daemon, and the sys row a user actually sees
        - could only be reached by leaving a daemon running for a minute, so nothing
        covered them. `tick` counts size checks; the age sweep runs when it divides.

        Returns the number of lines trimmed by the size cap.
        """
        trimmed = 0
        if not await self._run_tick_checks():
            return 0
        age_due = self._age_sweep_due or tick % _RETENTION_TICKS == 0
        self._age_sweep_due = False
        try:
            self._mark_ids()
            self._close_lock_episode()
            trimmed = await self._sweep_size_reported()
            if age_due:
                await self._sweep_retention_reported()
            # Every delete path leaves pages on the freelist, and only `_VACUUM_PAGES` of
            # them are handed back per call, so the drain has to be driven by the tick
            # rather than by whether this tick happened to trim anything.
            self._reclaim_backlog()
            await self._check_wal()
        except Exception as exc:  # a sweep failure must not kill the daemon
            # Another process's write lock joins its lock episode (db_locked_since and
            # the clearing sys row) and retries a due age sweep next tick; not an error.
            if self._sweep_refused(exc):
                self._age_sweep_due = age_due
            else:
                log.error("retention sweep failed: %s", exc)
        # Apart, so a refused sweep neither skips a sample nor leaves an old answer standing.
        next_sweep = 1 if self._age_sweep_due else _RETENTION_TICKS - tick % _RETENTION_TICKS
        try:
            await self._check_disk(next_sweep * _SIZE_CHECK_S)
        except ReadStopped:
            pass   # the daemon is stopping
        except Exception as exc:
            log.error("disk space check failed: %s", exc)
        return trimmed

    async def _check_wal(self) -> None:
        """Checkpoint passively, and announce once when another connection's read keeps the
        WAL past `_JOURNAL_SIZE_LIMIT`: that growth is outside the size cap.

        A passive checkpoint never waits for a lock, and it is the work the writer's
        autocheckpoint would do at its next commit anyway.
        """
        if self._db_path in (":memory:", ""):
            return
        assert self._conn is not None
        _busy, frames, done = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        try:
            wal = os.path.getsize(self._db_path + "-wal")
        except OSError:
            wal = 0
        if not (done < frames and wal > _JOURNAL_SIZE_LIMIT):
            self._wal_stuck_ticks, self._wal_announced = 0, False
            return
        self._wal_stuck_ticks += 1
        if self._wal_stuck_ticks < _WAL_STUCK_TICKS or self._wal_announced:
            return
        self._wal_announced = True
        raw = (f"storage: another process is holding a read open on the capture; the WAL is "
               f"{wal / 1048576:.1f} MB and cannot be checkpointed until that read ends")
        log.warning("capture %s: %s", self._db_path, raw[len("storage: "):])
        await self.add_line(ts=time.time(), port="", dir="-", chan="sys", seq=None, raw=raw)

    def disk_free_bytes(self) -> int | None:
        """Free space on the disk holding the capture, None when there is none to read."""
        if self._db_path in (":memory:", ""):
            return None
        try:
            return _disk_free(self._db_path)
        except OSError:
            return None

    def _expiry_ahead(
        self, conn: sqlite3.Connection, cutoff: float, protected: tuple[int, int], content: int
    ) -> list[float]:
        """Bytes of today's content the coming age sweeps will have deleted, after each: the
        next deletes what is older than `cutoff`, each later one an hour more. At the average
        size of a line; rows are counted, since ids have gaps wherever lines were deleted."""
        total = conn.execute("SELECT COUNT(*) FROM lines").fetchone()[0]
        out = [0.0] * diskfull.SWEEPS
        for k, n in conn.execute(
            "SELECT CASE WHEN ts < :cut THEN 0 "
            "ELSE CAST((ts - :cut) / :hour AS INTEGER) + 1 END AS k, "
            "COUNT(*) FROM lines INDEXED BY idx_lines_ts "
            "WHERE ts < :cut + :hour * :later AND id NOT BETWEEN :lo AND :hi GROUP BY k",
            {"cut": cutoff, "hour": diskfull.SWEEP_S, "later": diskfull.SWEEPS - 1,
             "lo": protected[0], "hi": protected[1]},
        ):
            out[min(k, len(out) - 1)] += n * content / total
        return list(itertools.accumulate(out))

    async def _disk_forecast_s(self, next_sweep_s: float, free: int) -> float | None:
        """Sample the capture's size and forecast when it fills its disk, `free` bytes being
        left there."""
        assert self._conn is not None
        page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
        freelist = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
        content = self.content_bytes()
        deleted, self._expired_seen = self.lines_expired != self._expired_seen, self.lines_expired
        self._disk_forecast.sample(time.monotonic(), content, deleted=deleted)
        retention_s = self._retention_days * 86400
        # Freed pages are room too: new lines fill them before the file grows.
        full_in = functools.partial(
            self._disk_forecast.full_in, free + freelist * page_size, cap=self._max_db_bytes,
            next_sweep_s=next_sweep_s, retention_s=retention_s)
        if full_in() is None:
            return None
        # Only now is it worth counting what will expire first.
        return full_in(freed=await self._offload(
            self._expiry_ahead, cutoff=time.time() + next_sweep_s - retention_s,
            protected=self.retention_span() or (0, -1), content=content))

    async def _check_disk(self, next_sweep_s: float) -> None:
        """Forecast when the capture fills its disk, with a sys row a day while that is in
        sight. Nothing is deleted for it: the size cap is opt-in."""
        free, left = self.disk_free_bytes(), None
        try:
            if free is not None and self.capture_error is None:
                left = await self._disk_forecast_s(next_sweep_s, free)
        finally:
            self.disk_full_in_s = left   # None after a failed read, not the old answer
        now = time.monotonic()
        if free is None or left is None or self.db_locked_since is not None \
                or now - self._disk_row_at < _DISK_ROW_S:
            return
        raw = (f"storage: the disk holding the capture will be full in about {fmt_age(left)} "
               f"at the rate the capture is growing ({free / 1048576:.0f} MB free)")
        log.warning("capture %s: %s", self._db_path, raw[len("storage: "):])
        await self.add_line(ts=time.time(), port="", dir="-", chan="sys", seq=None, raw=raw)
        self._disk_row_at = now   # only once stored: a failed row is tried again

    def db_size_bytes(self) -> int:
        """Bytes the capture occupies on disk: the database plus its write-ahead log.

        Under WAL the `-wal` sidecar holds committed data that has not been checkpointed
        back yet, and it can be a large share of the total during a fast capture. Counting
        only the main file would under-report what the capture is actually using.

        This is disk usage, and it is NOT what the size cap is measured against: that is
        content_bytes(), which excludes the freelist. `/status` reports both, because
        reporting this one alone beside db_max_bytes made a cap that was working correctly
        read as broken (24 MB against a 2 MiB cap while the enforced number sat at 2.0 MB).
        """
        total = 0
        for path in (self._db_path, self._db_path + "-wal"):
            try:
                total += os.path.getsize(path)
            except OSError:
                pass   # main file not created yet, or no WAL right now
        return total
