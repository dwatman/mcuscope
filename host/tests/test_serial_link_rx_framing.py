"""SerialPort's receive framing and its drop accounting: the cap, CR stripping, and the
lines shed at disconnect and detach (SPEC 2.1, SPEC 3.2 rx_dropped)."""

from __future__ import annotations

import asyncio
import contextlib
import re
import sqlite3
import threading
import time

import pytest

from mcuscope import serial_link
from mcuscope.link import SourceLink
from mcuscope.serial_link import RX_QUEUE_MAX, RX_SAFETY_CAP, SerialPort
from mcuscope.store import Store


def _sys_rows(store: Store) -> list[str]:
    rows, _more = store.query_lines(chans=["sys"], limit=1000, order="asc")
    return [r["raw"] for r in rows]


async def _settle(port: SerialPort) -> None:
    """Store what is queued, as the consumer task of a started port does, and its sys rows."""
    while port._rx_lines:
        await port._consume_burst()
    await asyncio.gather(*list(port._bg_tasks))


def _queued(port: SerialPort) -> list[str]:
    return [line for _ts, line in port._rx_lines]


def _feed_chunked(port: SerialPort, data: bytes, size: int = 512) -> None:
    for i in range(0, len(data), size):
        port._on_bytes(time.time(), data[i:i + size])


async def _port(tmp_path, name: str = "rx.db") -> tuple[Store, SerialPort]:
    store = Store(str(tmp_path / name))
    await store.start()
    return store, SerialPort(store, asyncio.get_running_loop(), "board", identify=False)


async def test_an_oversized_line_in_many_reads_stores_no_tail_and_counts_once(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        # The LF of the long line lands mid-read, with a good line behind it in that read.
        _feed_chunked(port, b"x" * 20000 + b"\nafter\n")
        assert _queued(port) == ["after"]
        assert port.rx_dropped == 1
        await _settle(port)
        assert [r for r in _sys_rows(store) if "discarding to its end" in r] == [
            # The cap trips on the first 512-byte read past it: 9 reads, 4608 bytes.
            f"port board: dropped an unterminated line after 4608 bytes, "
            f"over the {RX_SAFETY_CAP} byte cap; discarding to its end (after line 0)"
        ]
    finally:
        await store.stop()


async def test_the_discarded_lines_lf_as_the_first_byte_of_a_read(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        port._on_bytes(time.time(), b"y" * (RX_SAFETY_CAP + 1))
        port._on_bytes(time.time(), b"y" * 100)
        port._on_bytes(time.time(), b"\n<1 OK\n")
        assert _queued(port) == ["<1 OK"]
        assert port.rx_dropped == 1
    finally:
        await store.stop()


async def test_back_to_back_oversized_lines_report_once_until_a_clean_line(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        long_line = b"z" * (RX_SAFETY_CAP + 600) + b"\n"
        _feed_chunked(port, long_line * 3)
        assert _queued(port) == []
        assert port.rx_dropped == 3
        await _settle(port)
        assert sum("discarding to its end" in r for r in _sys_rows(store)) == 1
        _feed_chunked(port, b"clean\n" + long_line)
        assert _queued(port) == ["clean"]
        await _settle(port)
        assert sum("discarding to its end" in r for r in _sys_rows(store)) == 2
    finally:
        await store.stop()


async def test_a_disconnect_ends_the_discard(tmp_path) -> None:
    """The rest of the long line died with the link: the first line after reconnect is
    a fresh line, not the tail being discarded."""
    store, port = await _port(tmp_path)
    try:
        port._on_connect("/dev/x")
        port._on_bytes(time.time(), b"w" * (RX_SAFETY_CAP + 1))
        port._on_disconnect()
        port._on_connect("/dev/x")
        port._on_bytes(time.time(), b"fresh\n")
        assert _queued(port) == ["fresh"]
        assert port.rx_dropped == 1
    finally:
        await store.stop()


async def test_only_one_trailing_cr_is_stripped(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        port._on_bytes(time.time(), b"a\r\r\nb\r\nc\n\r\n")
        assert _queued(port) == ["a\r", "b", "c", ""]
    finally:
        await store.stop()


async def test_a_partial_line_at_disconnect_is_counted_and_named(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        port._on_connect("/dev/x")
        port._on_bytes(time.time(), b"whole\nPARTIAL-0-")
        port._on_disconnect()
        assert port.rx_dropped == 1
        assert _queued(port) == ["whole"]
        await _settle(port)
        # Positive control: a clean disconnect keeps the plain row and counts nothing.
        port._on_connect("/dev/x")
        port._on_bytes(time.time(), b"NEW\n")
        port._on_disconnect()
        assert port.rx_dropped == 1
        assert _queued(port) == ["NEW"]
        await _settle(port)
        rows = [r for r in _sys_rows(store) if "disconnected" in r]
        assert rows == [
            # To 2: the connect row committed behind "whole" before the loss was placed.
            "port board disconnected (dropped a 10-byte partial line) (after lines 0 to 2)",
            "port board disconnected",
        ]
    finally:
        await store.stop()


class _Once:
    """A source that emits `data` once, then nothing."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def feed(self, data: bytes) -> bytes:
        return b""

    def poll(self) -> bytes:
        data, self.data = self.data, b""
        return data


async def test_a_partial_line_at_detach_is_counted_and_named(tmp_path) -> None:
    """The reader's disconnect callback runs during stop(), when its row is withheld, so
    the partial must reach stop()'s own row."""
    store = Store(str(tmp_path / "detach.db"))
    await store.start()
    try:
        port = SerialPort(store, asyncio.get_running_loop(), "board", device="sim://x",
                          identify=False,
                          open_link_fn=lambda dev, baud: SourceLink(_Once(b"whole\nPART")))
        port.start()
        deadline = time.monotonic() + 5.0
        while port.lines_rx < 1 or not port._rx_bytes:
            assert time.monotonic() < deadline, "the burst never arrived"
            await asyncio.sleep(0.01)
        await port.stop()
        assert port.rx_dropped == 1
        row = "port board: dropped a 4-byte partial line at detach (after line 2)"
        assert row in _sys_rows(store)
    finally:
        await store.stop()


class _StalledStore:
    """A store that takes the first `take` lines, then its write queue is full and never
    drains; sys rows are recorded."""

    def __init__(self, take: int) -> None:
        self.take = take
        self.taken = 0
        self.sys: list[str] = []

    def submit_line_nowait(self, **kw):
        if self.taken >= self.take:
            raise asyncio.QueueFull
        self.taken += 1
        fut = asyncio.get_running_loop().create_future()
        fut.set_result({"id": self.taken, **kw})
        return fut

    async def submit_line(self, **kw):
        await asyncio.Event().wait()

    writer_alive = False
    no_hold = staticmethod(contextlib.nullcontext)

    def max_queued_id(self) -> int:
        return self.take

    async def add_line(self, **kw):
        self.sys.append(kw["raw"])
        return {"id": 0, **kw}


async def test_lines_in_a_consumer_batch_cancelled_by_detach_are_counted() -> None:
    """Cancelled mid-batch: only the lines the store never took count as dropped."""
    n, k = 500, 10
    store = _StalledStore(take=k)
    data = b"".join(b"line %d\n" % i for i in range(n))
    port = SerialPort(store, asyncio.get_running_loop(), "board", device="sim://x",
                      identify=False, open_link_fn=lambda dev, baud: SourceLink(_Once(data)))
    port.start()
    deadline = time.monotonic() + 5.0
    while port.lines_rx < k + 1 or port._rx_lines:
        assert time.monotonic() < deadline, "the consumer never took the batch"
        await asyncio.sleep(0.01)
    await port.stop()
    assert store.taken == k
    assert port.rx_dropped == n - k
    assert (f"port board: dropped {n - k} received lines not yet stored at detach "
            f"(after lines 0 to {k})" in store.sys)


async def test_a_second_oversized_episode_is_reported_again(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        huge = b"x" * (serial_link.RX_SAFETY_CAP + 1)
        port._on_bytes(time.time(), huge + b"\n")
        port._on_bytes(time.time(), b"clean\n")          # ends the episode
        port._on_bytes(time.time(), huge + b"\n")
        await _settle(port)
        assert sum("received line longer than" in r for r in _sys_rows(store)) == 2
    finally:
        await store.stop()


def test_rx_queue_overflow_drops_oldest(tmp_path) -> None:
    async def run() -> None:
        store = Store(str(tmp_path / "q.db"))
        await store.start()
        try:
            port = SerialPort(store, asyncio.get_running_loop(), "board")
            # No consumer running: flood the loop-side queue past its bound.
            payload = b"".join(b"line %d\n" % i for i in range(RX_QUEUE_MAX + 50))
            port._on_bytes(time.time(), payload)
            assert len(port._rx_lines) == RX_QUEUE_MAX
            assert port.rx_dropped == 50
            # Newest line survived; the oldest 50 were shed.
            newest = f"line {RX_QUEUE_MAX + 49}"
            drained = [line for _ts, line in port._rx_lines]
            assert drained[-1] == newest
            assert "line 0" not in drained
        finally:
            await store.stop()

    asyncio.run(run())


def _numbered(first: int, count: int) -> bytes:
    return b"".join(b"line %d\n" % i for i in range(first, first + count))


async def test_what_arrived_while_the_loop_was_stalled_is_kept(tmp_path, monkeypatch) -> None:
    """A stuck commit blocks the loop while the reader goes on, so seconds of lines reach the
    queue at once. Late lines raise its bound by their number, up to RX_STALL_MAX, on a full
    queue too; lines on time do not."""
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 10)
    monkeypatch.setattr(serial_link, "RX_STALL_MAX", 100)
    store = Store(str(tmp_path / "stall.db"))
    await store.start()
    try:
        port = SerialPort(store, asyncio.get_running_loop(), "board")
        late = time.time() - 60.0
        port._on_bytes(late, _numbered(0, 50))
        port._on_bytes(time.time(), _numbered(50, 10))      # the usual room, behind the backlog
        assert (len(port._rx_lines), port.rx_dropped) == (60, 0)
        port._on_bytes(time.time(), _numbered(60, 30))
        assert (len(port._rx_lines), port.rx_dropped) == (60, 30)
        port._on_bytes(late, _numbered(90, 20))             # a second stall: its own lines only
        port._on_bytes(time.time(), _numbered(110, 20))
        assert (len(port._rx_lines), port.rx_dropped) == (80, 50)
        port._on_bytes(late, _numbered(130, 70))            # RX_STALL_MAX, late or not
        assert (len(port._rx_lines), port.rx_dropped) == (100, 100)
    finally:
        await store.stop()


@pytest.mark.parametrize(("arriving", "shed"), [(14, False), (40, True)])
async def test_the_bound_a_stall_raised_comes_down(
    tmp_path, monkeypatch, arriving: int, shed: bool
) -> None:
    """Slower than the queue of a port that catches up (14 lines in for 20 out), which loses
    nothing, but under a flood (40 for 20) back to RX_QUEUE_MAX."""
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 20)
    monkeypatch.setattr(serial_link, "RX_BATCH_MAX", 20)
    store = Store(str(tmp_path / "decay.db"))
    await store.start()
    try:
        port = SerialPort(store, asyncio.get_running_loop(), "board")
        port._on_bytes(time.time() - 60.0, _numbered(0, 200))
        for i in range(50):
            await port._consume_burst()
            port._on_bytes(time.time(), _numbered(200 + arriving * i, arriving))
        assert (port.rx_dropped > 0) is shed
        assert len(port._rx_lines) <= 20
    finally:
        await store.stop()


async def test_a_disk_always_slow_does_not_raise_the_bound_again(tmp_path, monkeypatch) -> None:
    """Every commit holding the loop up makes every line late. Each one raising the bound let the
    queue climb to RX_STALL_MAX, and every line and answer came tens of seconds behind."""
    monkeypatch.setattr(serial_link, "RX_STALL_BEHIND_S", 0.5)
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 20)
    monkeypatch.setattr(serial_link, "RX_BATCH_MAX", 20)
    store = Store(str(tmp_path / "slow.db"))
    await store.start()
    try:
        port = SerialPort(store, asyncio.get_running_loop(), "board")
        longest = 0
        for i in range(50):
            port._on_bytes(time.time() - 1.0, _numbered(40 * i, 40))   # 40 in for 20 out
            longest = max(longest, len(port._rx_lines))
            await port._consume_burst()
        assert longest <= 20 + 2 * 40
        while port._rx_lines:                       # caught up: the next stall is kept again
            await port._consume_burst()
        lost = port.rx_dropped
        port._on_bytes(time.time() - 1.0, _numbered(5000, 200))
        assert port.rx_dropped == lost
    finally:
        await store.stop()


async def test_a_second_stall_behind_the_first_is_kept_too(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 20)
    monkeypatch.setattr(serial_link, "RX_BATCH_MAX", 20)
    store = Store(str(tmp_path / "twice.db"))
    await store.start()
    try:
        port = SerialPort(store, asyncio.get_running_loop(), "board")
        for i in range(3):
            port._on_bytes(time.time() - 2.0, _numbered(200 * i, 200))
            await port._consume_burst()     # its commit is the next stall
        assert (port.rx_dropped, len(port._rx_lines)) == (0, 540)
    finally:
        await store.stop()


async def test_a_stalled_commit_loses_no_lines(tmp_path, monkeypatch) -> None:
    """End to end: a reader thread posting through a commit that blocks the loop."""
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 100)
    stalled, released = threading.Event(), threading.Event()

    class SlowDisk(sqlite3.Connection):
        def commit(self) -> None:
            if armed and not stalled.is_set():
                stalled.set()
                released.wait(10.0)
            super().commit()

    armed: list[bool] = []
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **kw: connect(*a, **{"factory": SlowDisk, **kw}))
    store = Store(str(tmp_path / "slow.db"))
    await store.start()
    port = SerialPort(store, asyncio.get_running_loop(), "board")
    port._consumer_task = asyncio.get_running_loop().create_task(port._consume())

    def reader() -> None:
        assert stalled.wait(10.0)
        for i in range(10):
            port._post(port._on_bytes, time.time(), _numbered(1 + 90 * i, 90))
        time.sleep(serial_link.RX_STALL_LAG_S + 0.2)
        released.set()

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        armed.append(True)
        port._on_bytes(time.time(), _numbered(0, 1))
        deadline = time.monotonic() + 20.0
        while port._rx_out < 901 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert stalled.is_set()
        assert port.rx_dropped == 0
        rows, _more = store.query_lines(limit=1000, order="asc")
        assert sorted(int(r["raw"][5:]) for r in rows if r["raw"].startswith("line ")) \
            == list(range(901))
    finally:
        released.set()
        thread.join()
        await port.stop()
        await store.stop()


LONG = b"x" * (RX_SAFETY_CAP + 1)


async def test_a_loss_episode_closes_with_what_its_opening_row_did_not_count(tmp_path) -> None:
    """The sys rows are a stored verdict's only record of a loss (SPEC 3.4): an episode used
    to leave its opening row alone, whatever it lost after it."""
    store, port = await _port(tmp_path)
    try:
        port._on_bytes(time.time(), LONG + b"\n" + LONG + b"\n")
        assert port.ledger.lost is None                     # the opening row counts both
        port._on_bytes(time.time(), LONG + b"\n")
        port._on_bytes(time.time(), LONG + b"\n")
        assert port.ledger.lost.n == 2
        port._on_bytes(time.time(), b"ok\n")
        assert port.rx_dropped == 4 and port.unrecorded_loss()   # rows on their way
        await _settle(port)
        assert port.unrecorded_loss() == []
        rows = _sys_rows(store)
        assert len(rows) == 2, rows
        assert rows[0].startswith("port board: dropped 2 received lines longer than")
        assert re.fullmatch(r"port board: dropped 2 more received lines between "
                            r"\d\d:\d\d:\d\d and \d\d:\d\d:\d\d "
                            r"\(after lines? \d+( to \d+)?\)", rows[1]), rows
        # One loss is one row: nothing is left to close.
        port._on_bytes(time.time(), LONG + b"\n")
        port._on_bytes(time.time(), b"ok\n")
        await _settle(port)
        assert len(_sys_rows(store)) == 3
    finally:
        await store.stop()


async def test_an_open_loss_episode_is_closed_at_stop(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        port._on_bytes(time.time(), LONG + b"\n")
        port._on_bytes(time.time(), LONG + b"\n")
        await port.stop()
        rows = _sys_rows(store)
        assert rows[1].startswith("port board: dropped 1 more received line between "), rows
        assert rows[-1] == "port board detached", rows
    finally:
        await store.stop()
