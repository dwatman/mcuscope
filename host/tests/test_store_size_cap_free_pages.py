"""The size cap counts what the capture holds, not the size of its file (SPEC 3.2).

A database made without incremental auto-vacuum never gives a freed page back. Counted against
the cap, those pages keep it exceeded after a trim, and each sweep deletes more of the capture.
"""

from __future__ import annotations

import sqlite3
import time

from mcuscope.store import Store


async def test_a_file_that_cannot_shrink_is_not_trimmed_to_nothing(tmp_path) -> None:
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE made_by_an_older_version(x)")
    db.commit()
    db.close()
    store = Store(str(path))
    await store.start(max_db_bytes=0)
    try:
        await store._initial_sweep_task
        assert store._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        for i in range(2000):
            await store.submit_line(ts=time.time(), port="b", dir="rx", chan="debug", seq=None,
                                    raw=f"{i} " + "x" * 200)
        await store.drain_writes()
        cap = store.content_bytes() // 2
        store.set_max_db_bytes(cap)
        for _ in range(10):
            await store._sweep_size_async()
        assert store._conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
        assert store.content_bytes() <= cap
        kept = store._conn.execute("SELECT COUNT(*) FROM lines WHERE port = 'b'").fetchone()[0]
        assert kept > 600, f"{kept} of 2000 lines left under a cap that holds about 900"
    finally:
        await store.stop()
