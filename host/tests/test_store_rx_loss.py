"""Store.rx_loss: what the sys rows say a stored window lost (SPEC 3.4)."""

from __future__ import annotations

import time

import pytest

from mcuscope import store as store_mod
from tests.support import add_row, started_store


async def _sys(store, raw: str, port: str = "board") -> int:
    row = await store.add_line(ts=time.time(), port=port, dir="-", chan="sys", seq=None, raw=raw)
    return row["id"]


def _window(lo: int | None = None, hi: int | None = None) -> dict:
    return {"id_from": lo, "id_to": hi, "floor_ts": None, "ceil_ts": None}


def test_the_row_texts_are_an_interface() -> None:
    """A capture made by one version is judged by the next: these words may not drift."""
    assert (store_mod.RX_DROPPED, store_mod.RX_OVERFLOW, store_mod.RX_UNSTORABLE,
            store_mod.RX_CUT, store_mod.RX_MORE,
            store_mod.rx_span(3, 3), store_mod.rx_span(3, 5)) == (
        "port {port}: dropped ", "port {port}: rx queue overflow",
        " could not be stored between ", "port {port} disconnected (dropped ",
        " more received line", " (after line 3)", " (after lines 3 to 5)")


LOSSES = [
    "port board: dropped 1 received line longer than the 4096 byte cap",
    "port board: dropped an unterminated line after 4097 bytes, over the 4096 byte cap; "
    "discarding to its end",
    "port board: dropped 3 received lines not yet stored at detach",
    "port board: dropped 2 more received lines between 10:00:00 and 10:00:01",
    "port board: rx queue overflow, dropping the oldest 3 lines",
    "port board: 3 rx lines could not be stored between 10:00:00 and 10:00:01: disk is full",
    "port board disconnected (dropped a 10-byte partial line)",
]
NOT_LOSSES = [
    "port board disconnected", "port board detached", "port board connected: /dev/x",
    "port board: !p not plotted: bad tick \"dropped\"",
    "port board: received bytes above 0x7F, stored as U+FFFD and counted in rx_replaced",
]


@pytest.mark.parametrize("raw", LOSSES)
async def test_every_loss_row_is_found_in_its_window_only(tmp_path, raw) -> None:
    store = await started_store(tmp_path / "l.db")
    try:
        first = (await add_row(store, time.time(), "a"))["id"]
        at = await _sys(store, raw)
        last = (await add_row(store, time.time(), "b"))["id"]
        for port in ("board", None):
            assert store.rx_loss(port=port, **_window())[0] == {"board": (raw, 1)}
            assert store.rx_loss(port=port, **_window(at, at))[0] == {"board": (raw, 1)}
            assert store.rx_loss(port=port, **_window(last, last))[0] == {}
            assert store.rx_loss(port=port, **_window(first, first))[0] == {}
        assert store.rx_loss(port="other", **_window())[0] == {}
    finally:
        await store.stop()


async def test_other_rows_are_not_losses(tmp_path) -> None:
    store = await started_store(tmp_path / "n.db")
    try:
        for raw in NOT_LOSSES:
            await _sys(store, raw)
        await add_row(store, time.time(), LOSSES[0])     # the board printing the same words
        assert store.rx_loss(port="board", **_window())[0] == {}
    finally:
        await store.stop()


async def test_the_first_row_and_the_count_are_kept_per_port(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    try:
        await _sys(store, LOSSES[4])
        await _sys(store, LOSSES[0])
        other = LOSSES[0].replace("board", "b.2")
        await _sys(store, other, port="b.2")
        found, *_ = await store.rx_loss_safe(port=None, **_window())
        assert found == {"board": (LOSSES[4], 2), "b.2": (other, 1)}
    finally:
        await store.stop()


@pytest.mark.parametrize("text", [
    "port board: dropped 2 more received lines between 10:00:00 and 10:00:01"
    " (after lines {} to {})",
    "port board: 3 rx lines could not be stored between 10:00:00 and 10:00:01"
    " (after lines {} to {}): disk is full",
])
@pytest.mark.parametrize(("first", "last", "inside"), [
    (1, 9, False), (1, 10, True), (12, 14, True), (1, 99, True), (19, 25, True),
    (20, 25, False),            # `ended`: line 20 is the session's end marker
])
async def test_a_row_naming_its_span_is_placed_by_it(tmp_path, text, first, last, inside) -> None:
    """Written long after the loss, behind another loss row: neither hides it."""
    store = await started_store(tmp_path / "s.db")
    try:
        for i in range(30):
            await add_row(store, time.time(), str(i))
        await _sys(store, "port board disconnected (dropped a 4-byte partial line)")
        raw = text.format(first, last)
        await _sys(store, raw)
        found, *_ = store.rx_loss(port="board", ended=True, **_window(10, 20))
        assert found == ({"board": (raw, 1)} if inside else {})
        if first == 20:
            assert store.rx_loss(port="board", **_window(10, 20))[0], "a running window"
    finally:
        await store.stop()


async def test_a_row_of_one_place_and_a_time_floor(tmp_path) -> None:
    store = await started_store(tmp_path / "o.db")
    now = time.time()
    try:
        await add_row(store, now - 100, "old")                        # line 1
        await store.add_line(ts=now - 90, port="board", dir="-", chan="sys", seq=None,
                             raw=LOSSES[0] + " (after line 1)")
        # As a capture made before rows named their span has it: placed by its own id.
        await store.add_line(ts=now - 90, port="board", dir="-", chan="sys", seq=None,
                             raw=LOSSES[0])
        window = {**_window(), "floor_ts": now - 50}
        assert store.rx_loss(port="board", **window)[0] == {}, "a loss older than the floor"
        await add_row(store, now - 20, "new")                         # line 4
        assert store.rx_loss(port="board", **window)[0] == {}
        for after, inside in ((2, False), (3, True), (4, True)):
            raw = LOSSES[3] + f" (after line {after})"
            await _sys(store, raw)
            found = store.rx_loss(port="board", **window)[0]
            assert bool(found) is inside, after
    finally:
        await store.stop()


async def test_a_time_floor_after_ids_a_failed_commit_used_up(tmp_path) -> None:
    """The id below the window's first line can be one no line ever got."""
    store = await started_store(tmp_path / "u.db")
    try:
        old = (await add_row(store, time.time() - 100, "old"))["id"]
        store._next_id += 5
        first = (await add_row(store, time.time(), "new"))["id"]
        assert first == old + 6
        await _sys(store, LOSSES[3] + f" (after line {old})")
        window = {**_window(), "floor_ts": time.time() - 50}
        assert store.rx_loss(port="board", **window)[0], "lost between the two lines"
    finally:
        await store.stop()
