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
            store_mod.RX_CUT, store_mod.RX_MORE) == (
        "port {port}: dropped ", "port {port}: rx queue overflow",
        " could not be stored between ", "port {port} disconnected (dropped ",
        " more received line")


LOSSES = [
    "port board: dropped 1 received line longer than the 4096 byte cap",
    "port board: dropped an unterminated line after 4097 bytes, over the 4096 byte cap; "
    "discarding to its end",
    "port board: dropped 3 received lines not yet stored at detach",
    "port board: dropped 2 more received lines between 10:00:00 and 10:00:01",
    "port board: rx queue overflow, dropping oldest lines",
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
            assert store.rx_loss(port=port, **_window()) == ({"board": (raw, 1)}, ["board"])
            assert store.rx_loss(port=port, **_window(at, at))[0] == {"board": (raw, 1)}
            assert store.rx_loss(port=port, **_window(last, last)) == ({}, ["board"])
        # The row after the window: only a closing one speaks for the window before it.
        found, open_ended = store.rx_loss(port="board", **_window(first, first))
        assert found == ({"board": (raw, 1)} if "more" in raw else {}) and open_ended == []
        assert store.rx_loss(port="other", **_window()) == ({}, ["other"])
    finally:
        await store.stop()


async def test_other_rows_are_not_losses(tmp_path) -> None:
    store = await started_store(tmp_path / "n.db")
    try:
        for raw in NOT_LOSSES:
            await _sys(store, raw)
        await add_row(store, time.time(), LOSSES[0])     # the board printing the same words
        assert store.rx_loss(port="board", **_window()) == ({}, ["board"])
    finally:
        await store.stop()


async def test_the_first_row_and_the_count_are_kept_per_port(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    try:
        await _sys(store, LOSSES[4])
        await _sys(store, LOSSES[0])
        other = LOSSES[0].replace("board", "b.2")
        await _sys(store, other, port="b.2")
        found, _ = await store.rx_loss_safe(port=None, **_window())
        assert found == {"board": (LOSSES[4], 2), "b.2": (other, 1)}
    finally:
        await store.stop()
