"""Who holds a capture (SPEC 3.2): the record that a refused second daemon quotes."""

from __future__ import annotations

import json
import os

import pytest

from mcuscope.lockfile import CaptureLock, LockError


def test_a_longer_record_left_by_a_crash_does_not_spoil_the_new_one(tmp_path) -> None:
    """A daemon that dies releases the lock and leaves its record. What sticks out past the
    next holder's shorter one makes it unreadable, and the refusal can then name nobody."""
    db = str(tmp_path / "cap.db")
    holder = CaptureLock(db)
    stale = json.dumps({"pid": 1, "host": "h" * 600, "started": 0.0, "db": db})
    with open(holder.path, "wb") as fh:
        fh.write(b"#" + stale.encode())
    holder.acquire()
    try:
        with pytest.raises(LockError) as ei:
            CaptureLock(db).acquire(timeout=0)
        assert ei.value.holder is not None and ei.value.holder["pid"] == os.getpid()
    finally:
        holder.release()
