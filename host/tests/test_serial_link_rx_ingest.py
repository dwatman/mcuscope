"""SerialPort ingest: decode what is stored (SPEC 2.1), the U+FFFD replacement, the unstorable
episode and the ad-hoc name cap (SPEC 2.2, 2.5)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
import sqlite3
import time

import pytest

from mcuscope import protocol as p
from mcuscope import serial_link
from mcuscope import store as store_mod
from mcuscope.serial_link import RX_SAFETY_CAP, SerialPort
from mcuscope.store import Store
from tests.support import until

CASES = json.loads(
    (pathlib.Path(__file__).parent / "plot_grammar_cases.json").read_text(encoding="utf-8")
)


async def _port(tmp_path, name: str = "ing.db") -> tuple[Store, SerialPort]:
    store = Store(str(tmp_path / name))
    await store.start()
    return store, SerialPort(store, asyncio.get_running_loop(), "board", identify=False)


async def _ingest(port: SerialPort, data: bytes) -> None:
    """Wire bytes through the reader's framing, then the consumer's store path."""
    port._on_bytes(time.time(), data)
    batch = list(port._rx_lines)
    port._rx_lines.clear()
    await port._store_rx_batch(batch)
    port._rx_out += len(batch)
    port._record_losses()
    await asyncio.gather(*list(port._bg_tasks))


def _rows(store: Store, chan: str) -> list[str]:
    rows, _more = store.query_lines(chans=[chan], limit=1000, order="asc")
    return [r["raw"] for r in rows]


@pytest.mark.parametrize("case", CASES["ingest"], ids=lambda c: repr(c["wire"]))
async def test_ingest_decodes_the_text_that_is_stored(tmp_path, case) -> None:
    store, port = await _port(tmp_path)
    try:
        if case["kind"] == "plot":
            await _ingest(port, case["wire"].encode())
            names = [c["name"] for c in await store.query_plot_channels_safe()]
            assert names == case["points"], case["why"]
        elif case["kind"] == "def":
            await _ingest(port, case["wire"].encode())
            assert port.plot_decoder.definition("0") is not None, case["why"]
        else:
            await _ingest(port, case["wire"].encode())
            frames, _more = store.query_can_frames()
            assert [f["can_id"] for f in frames] == [case["can_id"]], case["why"]
        # The stored row holds no CR or LF: one row is one line.
        assert all("\r" not in r and "\n" not in r for r in _rows(store, "event"))
    finally:
        await store.stop()


def test_the_ingest_section_covers_every_kind() -> None:
    assert {c["kind"] for c in CASES["ingest"]} == {"plot", "def", "can"}


async def test_a_replaced_byte_is_counted_and_announced_once_per_episode(
    tmp_path, monkeypatch
) -> None:
    store, port = await _port(tmp_path)
    try:
        await _ingest(port, b"t=25\xb0C\nx\xff\n")
        assert port.rx_replaced == 2
        assert port.status()["rx_replaced"] == 2
        assert _rows(store, "debug") == ["t=25�C", "x�"]
        notice = [r for r in _rows(store, "sys") if "U+FFFD" in r]
        assert notice == ["port board: received bytes above 0x7F, stored as U+FFFD and counted "
                          "in rx_replaced; a baud mismatch looks like this"]
        await _ingest(port, b"more\xb0\n")
        assert sum("U+FFFD" in r for r in _rows(store, "sys")) == 1   # same episode
        # A clean line does not end the episode: `25.3\xb0C` once a second was a row a second.
        await _ingest(port, b"clean\n")
        await _ingest(port, b"again\xb0\n")
        assert sum("U+FFFD" in r for r in _rows(store, "sys")) == 1
        monkeypatch.setattr(serial_link, "PLOT_BAD_QUIET_S", 0.0)    # the quiet spell passed
        await _ingest(port, b"later\xb0\n")
        assert sum("U+FFFD" in r for r in _rows(store, "sys")) == 2   # a new episode
        assert port.rx_replaced == 5
    finally:
        await store.stop()


async def test_a_clean_ascii_line_is_not_counted_as_replaced(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        await _ingest(port, b"plain\n")
        assert port.rx_replaced == 0
        assert not [r for r in _rows(store, "sys") if "U+FFFD" in r]
    finally:
        await store.stop()


async def test_an_unstorable_episode_is_written_when_a_line_stores_again(tmp_path) -> None:
    store, port = await _port(tmp_path)
    real = store.submit_line_nowait
    failing = [True]

    def flaky(**kw):
        if failing[0]:
            raise RuntimeError("disk is full")
        return real(**kw)

    store.submit_line_nowait = flaky
    try:
        await _ingest(port, b"a\nb\nc\n")
        assert port.rx_dropped == 3
        # Nothing was recorded while the store refused: the notice would have gone the same way.
        assert not [r for r in _rows(store, "sys") if "could not be stored" in r]
        failing[0] = False
        await _ingest(port, b"back\n")
        (notice,) = [r for r in _rows(store, "sys") if "could not be stored" in r]
        assert notice.startswith("port board: 3 rx lines could not be stored between ")
        assert notice.endswith(": disk is full")
        assert _rows(store, "debug") == ["back"]
        # A second episode is its own row, and a single line reads as singular.
        failing[0] = True
        await _ingest(port, b"d\n")
        failing[0] = False
        await _ingest(port, b"back2\n")
        notices = [r for r in _rows(store, "sys") if "could not be stored" in r]
        assert len(notices) == 2
        assert notices[1].startswith("port board: 1 rx line could not be stored between ")
    finally:
        store.submit_line_nowait = real
        await store.stop()


async def test_a_settle_failure_also_counts_in_the_episode(tmp_path) -> None:
    store, port = await _port(tmp_path)
    real = store.submit_line_nowait

    def fut_fails(**kw):
        fut = asyncio.get_running_loop().create_future()
        fut.set_exception(RuntimeError("write failed"))
        return fut

    store.submit_line_nowait = fut_fails
    try:
        await _ingest(port, b"x\n")
        store.submit_line_nowait = real
        await _ingest(port, b"y\n")
        (notice,) = [r for r in _rows(store, "sys") if "could not be stored" in r]
        assert "1 rx line could not be stored" in notice
        assert notice.endswith(": write failed")
    finally:
        store.submit_line_nowait = real
        await store.stop()


def _names(n: int) -> bytes:
    return b"".join(f"!p 1 n{i}=1\n".encode() for i in range(n))


def _plotted(store: Store) -> set[str]:
    return {r[0] for r in store._conn.execute("SELECT DISTINCT name FROM plot_points")}


async def test_the_port_admits_a_bounded_number_of_names(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        await _ingest(port, _names(p.ADHOC_NAMES_MAX))
        assert port.plot_name_refused == 0 and len(port.plot_names) == p.ADHOC_NAMES_MAX
        await _ingest(port, b"!p 2 n0=1 n1=2\n")              # known names still plot
        # All or nothing: one new name refuses the line, known names with it, none admitted.
        await _ingest(port, b"!p 3 n0=7 fresh=2\n!p 4 fresh=2\n")
        assert port.plot_name_refused == 2
        assert "fresh" not in port.plot_names and "fresh" not in _plotted(store)
        n0 = store._conn.execute(
            "SELECT tick_ms FROM plot_points WHERE name = 'n0' ORDER BY line_id").fetchall()
        assert [t for (t,) in n0] == [1, 2]   # line 3's known name was not plotted either
        # A malformed `!p` is no name; a typed sample with a new channel is one, and refused.
        await _ingest(port, b"!p 5 bad\n!pd 0 v:u1\n!ps 0 6 05\n")
        assert port.plot_name_refused == 3
        assert "v" not in _plotted(store)
    finally:
        await store.stop()


async def test_the_name_cap_notice_is_written_once_however_lines_interleave(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        await _ingest(port, _names(p.ADHOC_NAMES_MAX))
        await _ingest(port, b"!p 2 over1=1\n!p 3 over2=1\n")
        assert port.plot_name_refused == 2
        assert port.status()["plot_name_refused"] == 2
        # Stored as text on chan debug, so the web UI (plots chan event only) skips them.
        debug, events = _rows(store, "debug"), _rows(store, "event")
        assert "!p 2 over1=1" in debug and "!p 3 over2=1" in debug
        assert "!p 2 over1=1" not in events and "!p 1 n0=1" in events   # admitted: chan event
        assert len(await store.query_plot_channels_safe()) == p.ADHOC_NAMES_MAX
        # A steady channel between new names does not reopen the notice: no slot ever frees.
        for i in range(5):
            await _ingest(port, f"!p {10 + i} n0=1\n!pd 1 w:u1\n!ps 1 1 01\n".encode())
            await _ingest(port, f"!p {20 + i} run{i}=1\n".encode())
        assert port.plot_name_refused == 12   # 2 + 5 new names + 5 typed samples (new name `w`)
        (notice,) = [r for r in _rows(store, "sys") if "distinct plot names" in r]
        assert notice.endswith(
            "stored on chan debug, not plotted (counted in plot_name_refused)")
    finally:
        await store.stop()


async def test_a_line_the_store_refuses_spends_no_name_slot(tmp_path) -> None:
    store, port = await _port(tmp_path)
    real = store.submit_line_nowait

    def refuse(**kw):
        raise RuntimeError("disk is full")

    def fut_fails(**kw):
        fut = asyncio.get_running_loop().create_future()
        fut.set_exception(RuntimeError("write failed"))
        return fut

    try:
        store.submit_line_nowait = refuse
        await _ingest(port, b"!p 1 ghost=1\n")
        store.submit_line_nowait = fut_fails
        await _ingest(port, b"!p 2 ghost2=1\n")
        assert port.rx_dropped == 2 and not port.plot_names
        # Positive control: the same line, stored, does take its slot.
        store.submit_line_nowait = real
        await _ingest(port, b"!p 3 ghost=1\n")
        assert port.plot_names == {"ghost"}
    finally:
        store.submit_line_nowait = real
        await store.stop()


async def test_an_unstorable_episode_names_its_first_and_last_drop(
    tmp_path, monkeypatch
) -> None:
    from mcuscope import serial_link

    store, port = await _port(tmp_path)
    real = store.submit_line_nowait
    # A value set per batch, not an iterator: `time` is the shared module, so every other
    # caller in the process (the store's background tasks) reads this clock too.
    now = [0.0]
    monkeypatch.setattr(serial_link.time, "time", lambda: now[0])

    class Silent(Exception):
        pass

    def refuse(**kw):
        raise Silent()

    def stamp(t: float) -> str:
        return time.strftime("%H:%M:%S", time.localtime(t))

    try:
        store.submit_line_nowait = refuse
        for t, line in ((1_000_000.0, "a"), (1_000_100.0, "b"), (1_000_200.0, "c")):
            now[0] = t
            await port._store_rx_batch([(0.0, line)])
        store.submit_line_nowait = real
        now[0] = 1_000_500.0
        await port._store_rx_batch([(0.0, "back")])
        await asyncio.gather(*list(port._bg_tasks))
        (notice,) = [r for r in _rows(store, "sys") if "could not be stored" in r]
        assert notice == (f"port board: 3 rx lines could not be stored between "
                          f"{stamp(1_000_000.0)} and {stamp(1_000_200.0)} "
                          "(after line 0): Silent")
    finally:
        store.submit_line_nowait = real
        await store.stop()


async def test_an_episode_open_at_stop_with_the_store_still_failing_is_logged_whole(
    tmp_path, monkeypatch, caplog
) -> None:
    """The row is refused by the same store, so the log line must carry its window and cause."""
    from mcuscope import serial_link
    from mcuscope.store import StoreError

    store, port = await _port(tmp_path)
    real_submit, real_add = store.submit_line_nowait, store.add_line
    now = [0.0]
    monkeypatch.setattr(serial_link.time, "time", lambda: now[0])

    def refuse(**kw):
        raise StoreError("disk is full")

    async def refuse_add(**kw):
        raise StoreError("disk is full")

    def stamp(t: float) -> str:
        return time.strftime("%H:%M:%S", time.localtime(t))

    try:
        store.submit_line_nowait, store.add_line = refuse, refuse_add
        for t, line in ((1_000_000.0, "a"), (1_000_100.0, "b")):
            now[0] = t
            await port._store_rx_batch([(0.0, line)])
        with caplog.at_level("WARNING"):
            await port.stop("detach")
        assert (f"port board: 2 rx lines could not be stored between {stamp(1_000_000.0)} "
                f"and {stamp(1_000_100.0)} "
                "(after line 0): disk is full") in caplog.text
        store.submit_line_nowait, store.add_line = real_submit, real_add
        assert not [r for r in _rows(store, "sys") if "could not be stored" in r]
    finally:
        store.submit_line_nowait, store.add_line = real_submit, real_add
        await store.stop()


async def test_send_raw_returns_the_tx_echo_row(tmp_path) -> None:
    store, port = await _port(tmp_path)

    class Wire:
        def write(self, data: bytes) -> None:
            pass

    port._link = Wire()
    try:
        row = await port.send_raw("hello")
        assert row is not None and row["raw"] == "hello" and row["dir"] == "tx"
        stored, _more = store.query_lines(chans=["cmd"], limit=10, order="asc")
        assert [r["id"] for r in stored] == [row["id"]]
        assert await port.send_raw("quiet", log=False) is None
    finally:
        await store.stop()


@pytest.mark.parametrize(("data", "pending"), [
    (b"done\r\n", None),
    (b"done\r\n\x1b[1;32muart:~$ \x1b[m", {"bytes": 18, "text": "uart:~$"}),
    (b"\x81\x02\xfe" * 100, {"bytes": 300, "text": None}),
    (b"ok " * 50, {"bytes": 150, "text": ("ok " * 50)[-80:].strip()}),
    (b"Progress 10%\rProgress 20%\r", {"bytes": 26, "text": "Progress 20%"}),
    (b"name:\tok> hel\x08\x1b[J\x07", {"bytes": 18, "text": "name: ok> hel"}),
    (b"a" * (RX_SAFETY_CAP + 1), {"bytes": RX_SAFETY_CAP + 1, "text": None}),
])
async def test_what_has_no_line_ending_yet_is_reported(tmp_path, data, pending) -> None:
    store, port = await _port(tmp_path)
    try:
        assert port.status()["rx_idle_s"] is None and port.status()["rx_pending"] is None
        await _ingest(port, data)
        port._last_rx_at -= 5
        st = port.status()
        assert st["rx_pending"] == pending
        assert st["rx_bytes"] == len(data) and 5 <= st["rx_idle_s"] < 60 and st["last_rx_ts"]
        await _ingest(port, b"\n")
        assert port.status()["rx_pending"] is None
    finally:
        await store.stop()


async def test_a_line_in_flight_is_not_pending_until_it_is_too_long(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        await _ingest(port, b"x" * p.MAX_LINE_BYTES)
        assert port.status()["rx_pending"] is None
        await _ingest(port, b"x")
        assert port.status()["rx_pending"]["bytes"] == p.MAX_LINE_BYTES + 1
        port._on_disconnect()
        assert port.status()["rx_pending"] is None, "the link's end ended it"
    finally:
        await store.stop()


async def test_the_counters_and_the_name_set_survive_a_re_attach() -> None:
    from mcuscope.serial_link import PortManager
    from tests.support import UNOPENABLE

    store = Store(":memory:")
    await store.start()
    mgr = PortManager(store, asyncio.get_running_loop())
    try:
        port = await mgr.attach("t", device=UNOPENABLE)
        port.rx_replaced, port.plot_name_refused, port.rx_bytes = 7, 3, 99
        port.plot_names.update(f"n{i}" for i in range(p.ADHOC_NAMES_MAX))
        await mgr.detach("t")
        again = await mgr.attach("t", device=UNOPENABLE)
        assert (again.rx_replaced, again.plot_name_refused, again.rx_bytes) == (7, 3, 99)
        assert again.status()["last_rx_ts"] is None, "this attachment has read nothing"
        assert len(again.plot_names) == p.ADHOC_NAMES_MAX
        # A replacing attach (a baud change) carries them the same way.
        third = await mgr.attach("t", device=UNOPENABLE, baud=9600)
        assert third is not again and len(third.plot_names) == p.ADHOC_NAMES_MAX
        await mgr.detach("t")
    finally:
        await store.stop()


async def test_typed_names_count_against_the_same_cap(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        # One sid redefined with fresh channel names each time, as a hostile device would.
        for i in range(p.ADHOC_NAMES_MAX + 5):
            await _ingest(port, f"!pd 0 t{i}:u1\n!ps 0 {i} 01\n".encode())
        assert len(port.plot_names) == p.ADHOC_NAMES_MAX
        assert port.plot_name_refused == 5
        assert len(_plotted(store)) == p.ADHOC_NAMES_MAX
        (notice,) = [r for r in _rows(store, "sys") if "distinct plot names" in r]
        assert "!pd" in notice
    finally:
        await store.stop()


async def test_an_open_unstorable_episode_is_recorded_at_stop(tmp_path, caplog) -> None:
    store, port = await _port(tmp_path)
    real = store.submit_line_nowait

    def broken(**kw):
        raise RuntimeError("disk is full")

    store.submit_line_nowait = broken
    try:
        await _ingest(port, b"a\nb\n")
        store.submit_line_nowait = real
        with caplog.at_level("WARNING"):
            await port.stop("detach")
        (notice,) = [r for r in _rows(store, "sys") if "could not be stored" in r]
        assert notice.startswith("port board: 2 rx lines could not be stored between ")
        assert "port board: 2 rx lines could not be stored between " in caplog.text
        assert port._unstorable is None
    finally:
        store.submit_line_nowait = real
        await store.stop()


async def test_stranded_lines_are_logged_not_only_recorded(tmp_path, caplog) -> None:
    store, port = await _port(tmp_path)
    try:
        port._on_bytes(time.time(), b"x\ny\n")
        with caplog.at_level("WARNING"):
            await port.stop("detach")
        assert "port board: dropped 2 received lines not yet stored at detach" in caplog.text
    finally:
        await store.stop()


# -- commit holds (store._commit_hold) ---------------------------------------------------


@contextlib.asynccontextmanager
async def _consuming(tmp_path):
    """A port whose consumer runs, with no reader thread: the test is the reader."""
    store, port = await _port(tmp_path)
    port._consumer_task = asyncio.get_running_loop().create_task(port._consume())
    try:
        yield store, port
    finally:
        port._consumer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await port._consumer_task
        await store.stop()


async def test_no_commit_is_held_while_lines_wait_behind_the_batch(tmp_path, monkeypatch) -> None:
    # The writer sees its own queue only. Holding a batch for more rows while the port's
    # next ones waited behind it capped two busy ports at one batch per hold, for good.
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    monkeypatch.setattr(serial_link, "RX_BATCH_MAX", 10)
    async with _consuming(tmp_path) as (store, port):
        port._on_bytes(time.time(), b"first\n")      # after a quiet spell: commits at once
        await until(lambda: store.count_lines() == 1)
        port._on_bytes(time.time(), b"".join(b"line %d\n" % i for i in range(25)))
        await until(lambda: store.count_lines() == 21)
        await asyncio.sleep(0.05)
        assert store.count_lines() == 21, "the last 5 have nothing behind them: held"


async def test_a_stop_does_not_wait_out_a_hold_or_drop_what_queued_behind_it(
    tmp_path, monkeypatch
) -> None:
    # The burst in hand can be waiting for its commit when the port stops. Finishing only that
    # one dropped the lines received meanwhile, on every detach of a board that prints.
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    async with _consuming(tmp_path) as (store, port):
        port._on_bytes(time.time(), b"first\n")      # after a quiet spell: commits at once
        await until(lambda: store.count_lines() == 1)
        port._on_bytes(time.time(), b"held\n")
        await until(lambda: not port._rx_lines)
        port._on_bytes(time.time(), b"behind\n")
        await port.stop()
        assert _rows(store, "debug") == ["first", "held", "behind"]
        assert port.rx_dropped == 0


async def test_link_rows_are_stored_after_the_lines_received_before_them(
    tmp_path, monkeypatch
) -> None:
    # Those lines can wait behind a held batch. A crash message then read as printed after
    # the disconnect it caused.
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    async with _consuming(tmp_path) as (store, port):
        port._on_connect("/dev/x")
        await until(lambda: store.count_lines() == 1)
        port._on_bytes(time.time(), b"held\n")
        await until(lambda: not port._rx_lines)
        port._on_bytes(time.time(), b"PANIC\n")
        port._on_error("read error: gone")
        port._on_disconnect()
        down = port.ledger.downs[-1]
        port._on_connect("/dev/x")
        port._on_bytes(time.time(), b"boot\n")
        await store.drain_writes()
        await until(lambda: store.count_lines() == 7)
        rows, _ = store.query_lines(limit=100, order="asc")
        assert [r["raw"] for r in rows] == [
            "port board connected: /dev/x", "held", "PANIC", "port board: read error: gone",
            "port board disconnected", "port board connected: /dev/x", "boot"]
        assert down.row_id == rows[4]["id"]


async def test_two_drops_behind_held_lines_are_stored_in_order(tmp_path, monkeypatch) -> None:
    # Each drop cut a line. Such a row, or the error before it, could overtake the others,
    # and a stored window then read the port as down when it was up.
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    async with _consuming(tmp_path) as (store, port):
        port._on_connect("/dev/x")
        await until(lambda: store.count_lines() == 1)
        port._on_bytes(time.time(), b"held\n")
        await until(lambda: not port._rx_lines)
        for text in (b"one\npart", b"two\npart"):
            port._on_bytes(time.time(), text)
            port._on_error("read error: gone")
            port._on_disconnect()
            port._on_connect("/dev/x")
        await until(lambda: store.count_lines() == 10)
        rows, _ = store.query_lines(limit=100, order="asc")
        up, gone = "port board connected: /dev/x", "port board: read error: gone"
        cut = "port board disconnected (dropped a 4-byte partial line)"
        assert [r["raw"].split(" (after")[0] for r in rows] == [
            up, "held", "one", gone, cut, up, "two", gone, cut, up]
        assert [d.row_id for d in port.ledger.downs] == [rows[4]["id"], rows[8]["id"]]


async def test_link_rows_keep_their_place_while_the_port_stops(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    async with _consuming(tmp_path) as (store, port):
        port._on_connect("/dev/x")
        await until(lambda: store.count_lines() == 1)
        port._on_bytes(time.time(), b"held\n")
        await until(lambda: not port._rx_lines)
        port._on_disconnect()
        port._on_connect("/dev/y")
        port._on_bytes(time.time(), b"last\n")
        await port.hold()
        await port.hold()           # a second release adds no row
        rows, _ = store.query_lines(limit=100, order="asc")
        assert [r["raw"] for r in rows] == [
            "port board connected: /dev/x", "held", "port board disconnected",
            "port board connected: /dev/y", "last",
            "port board disconnected on request; reconnect to resume"]


async def test_a_cut_line_is_recorded_once_when_a_stop_gives_up_on_its_rows(
    tmp_path, monkeypatch
) -> None:
    async with _consuming(tmp_path) as (store, port):
        port._on_connect("/dev/x")
        await until(lambda: store.count_lines() == 1)
        gate, real = asyncio.Event(), store._insert_when_unlocked

        async def insert(batch) -> None:
            await gate.wait()
            await real(batch)

        monkeypatch.setattr(store, "_insert_when_unlocked", insert)
        port._on_bytes(time.time(), b"part")
        port._on_disconnect()
        await port.stop()           # gives up on the detach row after 2 s, not on the cut's
        gate.set()
        await until(lambda: not port.ledger.rows)
        assert port.ledger.pending() == []
        assert port.ledger.downs[-1].row_id == 2


async def test_a_release_row_follows_the_lines_received_before_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "_COMMIT_INTERVAL_S", 30.0)
    async with _consuming(tmp_path) as (store, port):
        port._on_bytes(time.time(), b"first\n")
        await until(lambda: store.count_lines() == 1)
        port._on_bytes(time.time(), b"held\n")
        await until(lambda: not port._rx_lines)
        port._on_bytes(time.time(), b"last\n")
        await port.hold()
        rows, _ = store.query_lines(limit=100, order="asc")
        assert [r["raw"] for r in rows] == ["first", "held", "last", (
            "port board disconnected on request; reconnect to resume")]


async def test_a_line_at_a_time_stream_is_still_coalesced(tmp_path) -> None:
    # What a hold collects from a port sits in the port's queue until the batch before it
    # commits. A hold that found the store's queue empty used to switch the holds off.
    async with _consuming(tmp_path) as (store, port):
        commits: list[str] = []
        store._conn.set_trace_callback(
            lambda s: commits.append(s) if s.strip().upper() == "COMMIT" else None)
        t0 = time.monotonic()
        for i in range(300):
            port._on_bytes(time.time(), b"line %d\n" % i)
            await asyncio.sleep(0.002)
        await until(lambda: store.count_lines() == 300)
        elapsed = time.monotonic() - t0
        store._conn.set_trace_callback(None)
        assert len(commits) <= elapsed / store_mod._COMMIT_INTERVAL_S * 1.5 + 4, (commits, elapsed)


async def test_a_pass_hands_over_a_bounded_number_of_plot_points(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "RX_BATCH_POINTS", 20)
    async with _consuming(tmp_path) as (store, port):
        taken: list[int] = []
        real = port._store_rx_batch

        async def spy(batch) -> None:
            await real(batch)
            taken.append(len(batch))

        port._store_rx_batch = spy
        port._on_bytes(time.time(), b"".join(
            b"!p %d a=1 b=2 c=3 d=4\n" % i for i in range(12)))
        await until(lambda: store.count_lines() == 12 and port._rx_out == 12)
        assert taken == [5, 5, 2], taken
        assert port._rx_out == port._rx_in == 12
        rows, _ = store.query_lines(chans=["event"], limit=100, order="asc")
        assert [r["raw"].split()[1] for r in rows] == [str(i) for i in range(12)], "in order"



# -- lines still with the store when stop() gave up ----------------------------------------


class _FailingCommits:
    """Connection proxy whose commits raise while `failing` is set."""

    def __init__(self, conn) -> None:
        self._conn, self.failing = conn, False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def commit(self) -> None:
        if self.failing:
            raise sqlite3.OperationalError("disk I/O error")
        self._conn.commit()


async def test_lines_refused_after_stop_gave_up_on_them_are_counted(tmp_path, monkeypatch) -> None:
    """A store held past STOP_BURST_S (another process's write lock) keeps the batch the
    consumer handed it. stop() cancels the consumer, and what the store then refuses was in
    no counter of the port and no loss row: only `write_errors` moved."""
    from mcuscope.serial_link import PortManager
    from tests.support import UNOPENABLE

    monkeypatch.setattr(serial_link, "STOP_BURST_S", 0.05)
    store = Store(str(tmp_path / "late.db"))
    await store.start()
    conn = store._conn = _FailingCommits(store._conn)
    gate, real = asyncio.Event(), store._insert_when_unlocked

    async def held(batch) -> None:      # the write lock: the batch waits in the writer
        await gate.wait()
        await real(batch)

    mgr = PortManager(store, asyncio.get_running_loop())
    try:
        port = await mgr.attach("t", device=UNOPENABLE, identify=False)
        await until(lambda: _rows(store, "sys"))    # that it did not open, or it is held below
        await store.drain_writes()
        store._insert_when_unlocked = held
        port._on_bytes(time.time(), b"".join(b"line %d\n" % i for i in range(5)))
        await until(lambda: store._in_hand == 5)
        await mgr.hold("t")                 # gives the burst STOP_BURST_S, then cancels
        assert mgr.rx_dropped("t") == {"t": 0}
        conn.failing = True
        gate.set()
        await until(lambda: store.write_errors >= 5)
        conn.failing = False
        store._insert_when_unlocked = real
        await asyncio.sleep(0)              # the futures' callbacks
        assert mgr.rx_dropped("t") == {"t": 5}
        assert port.status()["rx_dropped"] == 5
        assert sum(loss.n for loss in mgr.unrecorded_loss("t")["t"]) == 5
        # The alias's next attachment carries the count and writes the row.
        again = await mgr.attach("t", device=UNOPENABLE, identify=False)
        assert again.status()["rx_dropped"] == 5
        await _ingest(again, b"next\n")
        assert [r for r in _rows(store, "sys") if "dropped 5 more received lines" in r]
        assert mgr.unrecorded_loss("t")["t"] == []
        await mgr.detach("t")
        assert mgr.rx_dropped("t") == {"t": 5}
    finally:
        await store.stop()


async def test_a_mark_inside_a_burst_ends_at_the_line_before_it(tmp_path) -> None:
    store, port = await _port(tmp_path)
    try:
        assert port.mark_rx().cut == store.max_id()       # nothing on its way
        port._on_bytes(time.time(), b"one\ntwo\n")
        mark = port.mark_rx()
        port._on_bytes(time.time(), b"three\n")
        assert (mark.cut, mark.left) == (None, 2)
        await port._consume_burst()
        rows, _ = store.query_lines(chans=["debug"], limit=10, order="asc")
        assert [r["raw"] for r in rows if r["id"] <= mark.cut] == ["one", "two"]
        assert mark.left == 0 and mark.dropped == 0
    finally:
        await store.stop()


async def test_a_mark_counts_the_loss_of_the_lines_before_it_only(tmp_path, monkeypatch) -> None:
    store, port = await _port(tmp_path)
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 2)
    try:
        port._on_bytes(time.time(), b"one\n")
        mark = port.mark_rx()
        port._on_bytes(time.time(), b"two\nthree\nfour\n")        # sheds "one" and "two"
        port._on_bytes(time.time(), b"x" * (RX_SAFETY_CAP + 1) + b"\n")
        assert (port.rx_dropped, mark.dropped) == (3, 1)
        await port._consume_burst()
        assert mark.cut is not None and mark.dropped == 1
    finally:
        await store.stop()


async def _held_writer(tmp_path, monkeypatch):
    """A store with room for two queued rows, whose writer waits at `gate` with its batch."""
    monkeypatch.setattr(store_mod, "_WRITE_QUEUE_MAX", 2)
    store = Store(str(tmp_path / "full.db"))
    await store.start()
    gate, real = asyncio.Event(), store._insert_when_unlocked

    async def held(batch) -> None:
        await gate.wait()
        await real(batch)

    return store, gate, held


async def test_lines_queued_when_stop_cancels_a_full_queue_are_followed(
    tmp_path, monkeypatch
) -> None:
    """stop() can cancel the consumer while it waits for room in the write queue. The lines
    it had already queued are still the store's to refuse, and are counted if it does."""
    from mcuscope.serial_link import PortManager
    from tests.support import UNOPENABLE

    monkeypatch.setattr(serial_link, "STOP_BURST_S", 0.05)
    store, gate, held = await _held_writer(tmp_path, monkeypatch)
    conn = store._conn = _FailingCommits(store._conn)
    mgr = PortManager(store, asyncio.get_running_loop())
    try:
        port = await mgr.attach("t", device=UNOPENABLE, identify=False)
        await until(lambda: _rows(store, "sys"))    # that it did not open, or it is held below
        await store.drain_writes()
        store._insert_when_unlocked = held
        port._on_bytes(time.time(), b"".join(b"line %d\n" % i for i in range(6)))
        await until(lambda: len(port._burst) == 4 and store._queue.full())
        await mgr.hold("t")                 # cancelled waiting to queue the fifth
        assert mgr.rx_dropped("t") == {"t": 2}, "the two it never queued"
        conn.failing = True
        gate.set()
        await until(lambda: store.write_errors >= 4)
        conn.failing = False
        await asyncio.sleep(0)              # the futures' callbacks
        assert mgr.rx_dropped("t") == {"t": 6}
    finally:
        gate.set()
        await store.stop()


async def test_no_line_is_put_back_behind_ones_the_queue_shed(tmp_path, monkeypatch) -> None:
    """The point cap puts the rest of a pass back on the queue. Once the queue has shed
    lines received after them, that would leave older lines queued behind a count that has
    passed them: a mark then settled with lines received before it still to be stored."""
    monkeypatch.setattr(serial_link, "RX_BATCH_POINTS", 28)
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 10)
    store, gate, held = await _held_writer(tmp_path, monkeypatch)
    port = SerialPort(store, asyncio.get_running_loop(), "board", identify=False)
    port._consumer_task = asyncio.get_running_loop().create_task(port._consume())
    try:
        store._insert_when_unlocked = held
        port._on_bytes(time.time(), b"".join(b"!p %d a=1 b=2 c=3 d=4\n" % i for i in range(8)))
        await until(lambda: len(port._burst) == 4 and store._queue.full())
        mark = port.mark_rx()               # with the pass waiting for room in the store
        port._on_bytes(time.time(), b"".join(b"later %d\n" % i for i in range(12)))
        assert port.rx_dropped == 2, "precondition: the queue shed behind the pass in hand"
        gate.set()
        await until(lambda: port._rx_out == port._rx_in and not port._rx_lines)
        await store.drain_writes()
        rows, _ = store.query_lines(limit=100, order="asc")
        early = [r["id"] for r in rows if r["raw"].startswith("!p")]
        assert len(early) == 8 and mark.cut is not None
        assert max(early) <= mark.cut < min(r["id"] for r in rows if r["raw"].startswith("later"))
        assert mark.dropped == 0
    finally:
        gate.set()
        port._consumer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await port._consumer_task
        await store.stop()



async def test_a_long_episode_records_its_losses_while_it_goes_on(tmp_path, monkeypatch) -> None:
    """The count of what a flood lost was held in memory until the flood ended, so a daemon
    killed in it left a capture that read as whole but for the opening row's few lines."""
    monkeypatch.setattr(serial_link, "RX_QUEUE_MAX", 2)
    store, port = await _port(tmp_path)
    flood = b"".join(b"line %d\n" % i for i in range(5))   # 3 over the queue's bound
    try:
        await _ingest(port, flood)
        await _ingest(port, flood)
        dropped = [r for r in _rows(store, "sys") if "dropp" in r]
        assert len(dropped) == 1 and "dropping the oldest 3 lines" in dropped[0], dropped
        port._loss_row_at -= serial_link.LOSS_ROW_EVERY_S
        await _ingest(port, flood)                 # its own loss is placed after this row
        assert port._queue_overflow.triggered      # the episode is still open
        dropped = [r for r in _rows(store, "sys") if "dropp" in r]
        assert len(dropped) == 2 and "dropped 3 more received lines" in dropped[1], dropped
        await _ingest(port, flood)                 # the next one is due 5 s after that row
        assert len([r for r in _rows(store, "sys") if "dropp" in r]) == 2
        assert sum(x.n for x in port.unrecorded_loss()) == 6 and port.rx_dropped == 12
    finally:
        await store.stop()


async def test_a_board_silent_in_mid_episode_has_its_losses_recorded(tmp_path, monkeypatch) -> None:
    """Only a later line brought the port back to its count, so a board that sent garbage and
    then nothing left it in memory for as long as it stayed silent."""
    monkeypatch.setattr(serial_link, "LOSS_ROW_EVERY_S", 0.2)
    store, port = await _port(tmp_path)
    too_long = b"x" * (serial_link.RX_SAFETY_CAP + 1) + b"\n"
    try:
        for _ in range(4):
            await _ingest(port, too_long)
        await until(lambda: any("dropped 3 more" in r for r in _rows(store, "sys")))
        # The row can be read a moment before the port hears that it is stored.
        await until(lambda: not port.unrecorded_loss())
        assert port._oversized.triggered
    finally:
        await store.stop()


async def test_a_refused_loss_row_is_tried_again_while_the_board_is_silent(
        tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(serial_link, "LOSS_ROW_EVERY_S", 0.2)
    store, port = await _port(tmp_path)
    conn = store._conn = _FailingCommits(store._conn)
    too_long = b"x" * (serial_link.RX_SAFETY_CAP + 1) + b"\n"
    try:
        for _ in range(4):
            await _ingest(port, too_long)
        conn.failing = True
        await until(lambda: store.write_errors > 0)
        conn.failing = False
        await until(lambda: any("dropped 3 more" in r for r in _rows(store, "sys")))
        # The row can be read a moment before the port hears that it is stored.
        await until(lambda: not port.unrecorded_loss())
    finally:
        await store.stop()
