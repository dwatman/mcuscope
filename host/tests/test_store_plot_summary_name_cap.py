"""The plot summary keeps the `ADHOC_NAMES_MAX` most recent names per port, typed (`!ps`)
names included (REVIEW class 95), live and across a rebuild."""

from __future__ import annotations

import asyncio
import threading
import time

from mcuscope import protocol as p
from mcuscope.store import Store
from tests.test_store_plot_summary import _fields, _rescanned


async def test_typed_plot_names_are_bounded_per_port_like_ad_hoc_ones(tmp_path) -> None:
    store = Store(str(tmp_path / "plot.db"))
    await store.start()
    try:
        n = p.ADHOC_NAMES_MAX + 40
        futs = [store.submit_line_nowait(
            ts=time.time(), port="A", dir="rx", chan="event", seq=None, raw=f"!ps 1 {i} 1",
            plot=[(i, "1", f"ch{i}", 1.0)]) for i in range(n)]
        futs.append(store.submit_line_nowait(
            ts=time.time(), port="B", dir="rx", chan="event", seq=None, raw="!ps 1 0 1",
            plot=[(0, "1", "other", 1.0)]))
        for f in futs:
            await f
        newest = {f"ch{i}" for i in range(40, n)}
        assert {k[1] for k in store._plot_summary if k[0] == "A"} == newest
        assert {k[1] for k in store._plot_summary if k[0] == "B"} == {"other"}
        store._plot_dirty = True
        names = {c["name"] for c in await store.query_plot_channels_safe("A")}
        assert names == newest
    finally:
        await store.stop()


async def test_a_new_name_under_the_cap_scans_no_other_port(tmp_path, monkeypatch) -> None:
    """Pruning runs only for a port past the cap, so its cost does not grow with the
    number of ports (a scan of every port's names per new name was 8 s of writer CPU at
    64 ports)."""
    from mcuscope import store as store_mod

    calls: list[str | None] = []
    real = store_mod._keep_recent_names
    monkeypatch.setattr(store_mod, "_keep_recent_names",
                        lambda summary, port=None: calls.append(port) or real(summary, port))
    store = Store(str(tmp_path / "plot.db"))
    await store.start()
    try:
        def point(port: str, name: str):
            return store.submit_line_nowait(
                ts=time.time(), port=port, dir="rx", chan="event", seq=None,
                raw=f"!p {name}=1", plot=[(None, "", name, 1.0)])

        futs = [point(f"P{i}", f"n{j}") for i in range(64) for j in range(4)]
        futs += [point("A", f"ch{i}") for i in range(p.ADHOC_NAMES_MAX)]
        for f in futs:
            await f
        assert calls == [], "a name under the cap pruned"
        await point("A", "one-more")
        assert calls == ["A"]
        assert sum(1 for k in store._plot_summary if k[0] == "A") == p.ADHOC_NAMES_MAX
    finally:
        await store.stop()


async def test_an_evicted_name_that_stays_live_is_rebuilt_for_once(tmp_path) -> None:
    # Its first point calls for a rebuild; a point landing during that rebuild called for the
    # next, so every poll of /plot/channels scanned the capture while the name stayed live.
    store = Store(str(tmp_path / "plot.db"))
    await store.start()

    def point(name: str):
        return store.submit_line_nowait(ts=time.time(), port="A", dir="rx", chan="event",
                                        seq=None, raw="!p", plot=[(None, None, name, 1.0)])

    try:
        for name in ["back", *(f"ch{i}" for i in range(p.ADHOC_NAMES_MAX))]:
            fut = point(name)
        await fut
        store._plot_dirty = False
        assert store._plot_evicted == {("A", "back")}, "control: the name was evicted"
        await point("back")
        assert store._plot_dirty, "control: its older point is uncounted"

        scanned, release = threading.Event(), threading.Event()
        real = store._scan_plot_summary

        def parked(**kw):
            out = real(**kw)
            scanned.set()
            release.wait(10)
            return out

        store._scan_plot_summary = parked
        reading = asyncio.create_task(store.query_plot_channels_safe())
        assert await asyncio.to_thread(scanned.wait, 10)
        # More new names than the cap during the scan too: none may lose a point.
        for name in ["back", *(f"new{i}" for i in range(p.ADHOC_NAMES_MAX)), "back"]:
            fut = point(name)
        await fut
        release.set()
        await reading
        assert not store._plot_dirty, "the next read scans the whole capture again"
        assert store._plot_summary[("A", "back")].count == 4
        want = _rescanned(store)
        assert _fields(store._plot_summary) == {
            k: v for k, v in want.items() if k in store._plot_summary}
        assert len(store._plot_summary) == p.ADHOC_NAMES_MAX
        assert store._plot_evicted == set(want) - set(store._plot_summary)
    finally:
        await store.stop()
