"""Only another process's lock holds a batch back (SPEC 3.2): any other database error is
answered at once, or the writer would retry it for ever and the capture would stop."""

from __future__ import annotations

import asyncio
import sqlite3
import time

from mcuscope.store import Store


async def test_an_error_that_is_no_lock_is_not_waited_out(tmp_path, monkeypatch) -> None:
    store = Store(str(tmp_path / "cap.db"))
    await store.start()

    def broken(batch) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    try:
        with monkeypatch.context() as m:
            m.setattr(store, "_insert_batch", broken)
            row = await asyncio.wait_for(
                store.add_line(ts=time.time(), port="b", dir="rx", chan="debug", seq=None,
                               raw="still stored"), timeout=5.0)
        rows, _ = store.query_lines(chans=["debug"], limit=10)
        assert [(r["id"], r["raw"]) for r in rows] == [(row["id"], "still stored")]
        assert store.db_locked_since is None, "no lock to report on /status"
    finally:
        await store.stop()
