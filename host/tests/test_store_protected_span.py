"""Expiry stops at the edges of the protected sessions (SPEC 3.2 `min_sessions`): a sweep that
takes a session's first or last line has cut the run it promised to keep."""

from __future__ import annotations

import time

import pytest

from mcuscope.store import Store

DAY = 86400.0


async def _expired(store: Store, raw: str) -> int:
    row = await store.add_line(ts=time.time() - 40 * DAY, port="b", dir="rx", chan="debug",
                               seq=None, raw=raw)
    return row["id"]


@pytest.mark.parametrize("sweep", ["age", "size"])
async def test_a_sweep_keeps_a_protected_session_to_its_first_and_last_line(tmp_path,
                                                                           sweep) -> None:
    store = Store(str(tmp_path / "cap.db"))
    await store.start(retention_days=10, min_sessions=1)
    try:
        await store._initial_sweep_task
        before = await _expired(store, "before")
        await store.start_session("kept")
        await _expired(store, "inside")
        await store.stop_session()
        after = await _expired(store, "after")
        first, last = store.retention_span()
        assert before < first < last < after
        # The session's own marker lines, which bound it, carry the current time.
        store._conn.execute("UPDATE lines SET ts = ?", (time.time() - 40 * DAY,))
        store._conn.commit()
        if sweep == "age":
            await store._sweep_retention_async()
        else:
            while store._delete_oldest_chunk(2, (first, last)):
                pass
        left = [r[0] for r in store._conn.execute("SELECT id FROM lines ORDER BY id")]
        kept = [i for i in left if i <= last]
        assert kept == list(range(first, last + 1)), left
        assert after not in left, "positive control: the sweep went past the session"
    finally:
        await store.stop()
