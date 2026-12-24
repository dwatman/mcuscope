"""Stored-line scans take turns at their rows (store._ScanTurn): each row is a call into
Python and a `regex` search that releases the GIL, so scans running side by side spent their
time handing the GIL over. Two took 13 times as long as one."""

from __future__ import annotations

import asyncio
import itertools
import threading
import time

import pytest

from mcuscope import store as store_mod
from mcuscope.store import MatchBudgetExceeded, _make_regexp, _ScanTurn
from tests.support import add_row, started_store, until


def _scan(rx, rows: int, log: list, me: int) -> None:
    try:
        for _ in range(rows):
            rx("zzz+q", "hello aaaaaaaaaaaaaaaaaaaab 1234")
            log.append(me)
    finally:
        rx.release()


def test_scans_side_by_side_run_a_slice_each(monkeypatch) -> None:
    """Not row by row: the order of their rows changes hands a few times, not thousands."""
    monkeypatch.setattr(store_mod, "SCAN_SLICE_S", 0.01)
    turn, log = _ScanTurn(), []
    threads = [threading.Thread(target=_scan, args=(_make_regexp(turn=turn), 20_000, log, i))
               for i in range(3)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    slices = (time.monotonic() - t0) / 0.01
    changes = sum(1 for a, b in itertools.pairwise(log) if a != b)
    assert len(log) == 60_000 and turn.owner is None
    assert 2 <= changes <= 2 * slices + 3, (changes, slices)


def test_the_turn_goes_to_the_one_waiting_longest(monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "SCAN_SLICE_S", 0.01)
    turn, order = _ScanTurn(), []
    assert turn.take("a", lambda: False) == 0.0 and turn.owner == "a"
    turn.until = time.monotonic() + 60        # "a" is inside its slice: nobody takes it

    def wait(me: str) -> None:
        turn.take(me, lambda: False)
        order.append(me)
        turn.release(me)

    threads = []
    for me in "bcd":
        threads.append(threading.Thread(target=wait, args=(me,)))
        threads[-1].start()
        while me not in turn._waiting:
            time.sleep(0.001)
    time.sleep(0.03)
    assert order == []
    turn.release("a")
    for t in threads:
        t.join(10)
    assert order == ["b", "c", "d"] and turn.owner is None and not turn._waiting


def test_a_holder_that_stops_asking_loses_the_turn(monkeypatch) -> None:
    """Rows no pattern runs on are no calls, and an exit could forget to release."""
    monkeypatch.setattr(store_mod, "SCAN_SLICE_S", 0.01)
    turn = _ScanTurn()
    turn.take("gone", lambda: False)
    waited = turn.take("next", lambda: False)
    assert turn.owner == "next" and 0.01 <= waited < 5
    assert turn.take("gone", lambda: False) >= 0 and turn.owner == "gone", "it queues again"


def test_a_scan_waiting_for_its_turn_is_cut_and_leaves_the_line(monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "SCAN_SLICE_S", 0.01)
    turn, cut = _ScanTurn(), threading.Event()
    turn.take("busy", lambda: False)
    turn.until = time.monotonic() + 60
    rx = _make_regexp(stopped=cut.is_set, turn=turn)
    threading.Timer(0.05, cut.set).start()
    with pytest.raises(InterruptedError):
        rx("a", "a")
    assert turn.owner == "busy" and not turn._waiting


def test_waiting_for_a_turn_is_not_charged_to_the_budget(monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "SCAN_SLICE_S", 0.01)
    turn = _ScanTurn()
    rx = _make_regexp(budget_s=0.2, turn=turn)
    assert rx("a", "a") is True                 # the budget runs from here
    turn.release(turn.owner)
    turn.take("busy", lambda: False)
    turn.until = time.monotonic() + 60
    threading.Timer(0.4, turn.release, args=("busy",)).start()
    assert rx("a", "a") is True, "0.4 s in line, none of it the scan's"
    time.sleep(0.25)
    with pytest.raises(TimeoutError):
        rx("a", "a")
    assert rx.window_spent


@pytest.mark.parametrize("ending", ["rows", "limit", "budget", "cut", "bad pattern"])
async def test_a_query_gives_the_turn_back_however_it_ends(tmp_path, monkeypatch, ending) -> None:
    store = await started_store(tmp_path / "t.db")
    turn = store_mod._scan_turn
    conn = store._open_read_conn()
    try:
        for i in range(5):
            await add_row(store, time.time(), f"hello {i}")
        if ending == "rows":
            assert len(store._query_lines_on(conn, match="hello")[0]) == 5
        elif ending == "limit":
            assert len(store._query_lines_on(conn, match="hello", limit=1)[0]) == 1
        elif ending == "budget":
            monkeypatch.setattr(store_mod, "MATCH_BUDGET_S", 0.0)
            real = store_mod._make_regexp
            monkeypatch.setattr(store_mod, "_make_regexp", lambda **kw: real(0.0, **kw))
            with pytest.raises(MatchBudgetExceeded):
                store._query_lines_on(conn, match="hello")
        elif ending == "cut":
            seen = []

            def stopped() -> bool:
                seen.append(1)
                return len(seen) > 2
            real = store_mod._make_regexp
            monkeypatch.setattr(
                store_mod, "_make_regexp", lambda **kw: real(**{**kw, "stopped": stopped}))
            with pytest.raises(Exception, match="(?i)interrupt|user-defined function"):
                store._query_lines_on(conn, match="hello")
            assert seen
        else:
            with pytest.raises(Exception):  # noqa: B017 - whatever sqlite makes of it
                store._query_lines_on(conn, match="hel(lo")
        assert turn.owner is None and not turn._waiting
    finally:
        conn.close()
        await store.stop()


async def test_two_stored_scans_take_turns(tmp_path, monkeypatch) -> None:
    """Through the store: both run on match_executor and neither holds the other up for
    longer than a slice at a time."""
    monkeypatch.setattr(store_mod, "SCAN_SLICE_S", 0.005)
    store = await started_store(tmp_path / "two.db")
    turn, owners = store_mod._scan_turn, []
    real = turn.take

    def take(me, stopped) -> float:
        waited = real(me, stopped)
        owners.append(me)
        return waited

    monkeypatch.setattr(turn, "take", take)
    try:
        store._conn.executemany(
            "INSERT INTO lines(id, ts, port, dir, chan, seq, raw) VALUES(?,?,?,?,?,?,?)",
            [(store._next_id + i, time.time(), "b", "rx", "debug", None, f"hello {i}")
             for i in range(60_000)])
        store._conn.commit()
        store._next_id += 60_000
        got = await asyncio.gather(*(
            store.query_lines_safe(match="zzz+q", limit=10, order="asc") for _ in range(2)))
        assert [rows for rows, _more in got] == [[], []]
        assert len(set(owners)) == 2
        assert sum(1 for a, b in itertools.pairwise(owners) if a is not b) >= 2, "each had several"
        await until(lambda: turn.owner is None)
    finally:
        await store.stop()
