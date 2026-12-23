"""`/assert` and `/purge`: one verdict over a capture window, and deliberate deletion.

`wait` answers "did this line appear?"; `assert` answers "did this run pass?". The tests
here pin the parts that make that a usable verdict: negative conditions, the scope the
verdict covers, and that a failure names the line that caused it.
"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from tests.support import mk_app, on_loop, on_subscribe


def _line_coro(c: TestClient, text: str):
    """The add_line `_lines` runs, as a coroutine for `on_subscribe` to start on the loop."""
    return c.app.state.store.add_line(
        ts=time.time(), port="", dir="rx", chan="debug", seq=None, raw=text)


def _lines(c: TestClient, *texts: str) -> None:
    """Device lines (`dir` rx): a verdict judges only what the target sent."""
    for text in texts:
        on_loop(c, c.app.state.store.add_line(
            ts=time.time(), port="", dir="rx", chan="debug", seq=None, raw=text))


def _after(ts: float) -> float:
    """Block until the wall clock reads strictly later than `ts`, and return that reading.

    time.time() has a 15.625 ms granularity on Windows, so consecutive calls routinely
    return the identical float and a `time.sleep(0.01)` can fail to advance it at all.
    Every ts boundary in the store is exclusive (`WHERE ts < ?`), so a test that wants a
    line on a given side of a cut has to wait for a strictly greater reading rather than
    assume one happened.
    """
    while True:
        now = time.time()
        if now > ts:
            return now
        time.sleep(0.002)


def _named(c: TestClient) -> list[dict]:
    """Sessions someone actually named, ignoring the daemon's automatic one."""
    return [s for s in c.get("/sessions").json()["sessions"] if not s["auto"]]


# -- retrospective ---------------------------------------------------------------------


def test_pass_when_every_expect_matched_and_no_forbid(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "BOOT OK", "CALIB DONE", "idle")
        body = c.post("/assert", json={
            "expect": ["BOOT OK", "CALIB DONE"], "forbid": ["ERR|retry"],
        }).json()
        assert body["status"] == "pass"
        assert [e["matched"] for e in body["expect"]] == [True, True]
        assert body["expect"][0]["line"]["raw"] == "BOOT OK"
        assert body["forbid"][0]["matched"] is False
        assert body["checked_lines"] >= 3


def test_missing_expect_fails_and_says_which(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "BOOT OK")
        body = c.post("/assert", json={"expect": ["BOOT OK", "CALIB DONE"]}).json()
        assert body["status"] == "fail"
        assert body["expect"][0]["matched"] is True
        assert body["expect"][1]["matched"] is False
        assert body["expect"][1]["line"] is None


def test_forbidden_line_fails_and_is_named(tmp_path) -> None:
    # A failure that does not point at the offending line is not much use to an agent.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "BOOT OK", "ERR i2c nak", "done")
        body = c.post("/assert", json={"expect": ["BOOT OK"], "forbid": ["ERR"]}).json()
        assert body["status"] == "fail"
        assert body["expect"][0]["matched"] is True
        assert body["forbid"][0]["line"]["raw"] == "ERR i2c nak"


def test_verdict_is_scoped_to_the_session(tmp_path) -> None:
    # The whole point of a retrospective assert: judge one run, not the whole capture.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "ERR from an earlier run")
        c.post("/sessions", json={"name": "run-1"})
        _lines(c, "BOOT OK")
        c.post("/sessions/stop")
        _lines(c, "ERR from a later run")

        scoped = c.post("/assert", json={
            "expect": ["BOOT OK"], "forbid": ["ERR"], "session": "run-1",
        }).json()
        assert scoped["status"] == "pass", "errors outside the run must not fail it"

        unscoped = c.post("/assert", json={"expect": ["BOOT OK"], "forbid": ["ERR"]}).json()
        assert unscoped["status"] == "fail"


def test_running_session_is_open_ended(tmp_path) -> None:
    # Checking a run mid-flight is the natural agent move; an unfinished session has no
    # end_id, so its scope has to stay open at the top rather than matching nothing.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.post("/sessions", json={"name": "in-progress"})
        _lines(c, "STEP 1 OK")
        body = c.post("/assert", json={
            "expect": ["STEP 1 OK"], "forbid": ["ERR"], "session": "in-progress",
        }).json()
        assert body["status"] == "pass"
        assert body["checked_lines"] > 0


def test_last_ms_window(tmp_path) -> None:
    """A narrow last_ms must exclude what predates it, not merely not error.

    Asserting a pass under a 60 s window over a capture seconds old holds whether or not the
    parameter ever reaches the query: this is /assert's only time selector, so the window has
    to be driven from both sides.
    """
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        # Stamped, not timed: a window counts back from now, so each round trip spends its
        # margin, and a spin to a millisecond boundary left "recent" one loaded round trip
        # from falling out (class 21). Two minutes apart, a one-minute window has a minute
        # of margin on each side.
        now = time.time()
        for ts, text in ((now - 120.0, "old"), (now, "recent")):
            on_loop(c, c.app.state.store.add_line(
                ts=ts, port="", dir="rx", chan="debug", seq=None, raw=text))
        window_ms = 60_000

        still_there = c.post("/assert", json={"expect": ["recent"], "last_ms": window_ms}).json()
        wide = c.post("/assert", json={"expect": ["old"], "last_ms": 600_000}).json()
        narrow = c.post("/assert", json={"expect": ["old"], "last_ms": window_ms}).json()
    assert wide["status"] == "pass"
    assert narrow["status"] == "fail", "the window did not exclude a line older than it"
    assert still_there["status"] == "pass", "the window excluded a line inside it too"


def test_a_live_window_refuses_a_retrospective_scope(tmp_path) -> None:
    """`session` and `last_ms` select a past window, and a live watch has none.

    Accepting them silently judged a scope the caller never got: `--session typo` is a 400
    retrospectively and was a confident `pass` live. The mirror guard on min_window_ms
    (below) has always refused the opposite mistake, which is what this one is modelled on.
    """
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "hello")
        r = c.post("/assert", json={
            "expect": ["hello"], "timeout_ms": 200, "session": "no-such-run",
        })
        assert r.status_code == 400
        assert "session" in r.json()["error"]
        r = c.post("/assert", json={"expect": ["hello"], "timeout_ms": 200, "last_ms": 1})
        assert r.status_code == 400
        assert "last_ms" in r.json()["error"]
        # And the other direction: only the live branch sends, so a retrospective assert with
        # --send was judging a board that never got the command. Found by running class 31's
        # own sweep over every request model field after filing the class.
        r = c.post("/assert", json={"expect": ["hello"], "send": "reset"})
        assert r.status_code == 400
        assert "send" in r.json()["error"]
        # Both are still honoured with no live window, which is the half that already worked.
        assert c.post("/assert", json={"expect": ["hello"], "last_ms": 60_000}).json()[
            "status"] == "pass"


def test_unknown_session_is_an_error_not_a_pass(tmp_path) -> None:
    # An empty scope would vacuously satisfy every forbid; a typo must not read as a pass.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        r = c.post("/assert", json={"forbid": ["ERR"], "session": "typo"})
        assert r.status_code == 400
        assert "no such session" in r.json()["error"]


def test_bad_input_rejected(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.post("/assert", json={}).status_code == 400          # nothing to judge
        assert c.post("/assert", json={"expect": ["("]}).status_code == 400   # bad regex
        assert c.post("/assert", json={"expect": ["x" * 500]}).status_code == 400
        many = c.post("/assert", json={"expect": [f"p{i}" for i in range(20)]})
        assert many.status_code == 422


def test_min_window_needs_a_live_window_it_fits_in(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        retro = c.post("/assert", json={"forbid": ["ERR"], "min_window_ms": 500})
        assert retro.status_code == 400 and "live window" in retro.json()["error"]
        toobig = c.post("/assert", json={
            "forbid": ["ERR"], "timeout_ms": 200, "min_window_ms": 500,
        })
        assert toobig.status_code == 400 and "exceed" in toobig.json()["error"]


# -- live windows ----------------------------------------------------------------------


def test_live_window_closes_early_without_a_minimum(tmp_path) -> None:
    # The default: an assertion whose expectation is already satisfiable returns at once
    # rather than sitting out its timeout.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.post("/marker", json={"text": "seed"})   # ensure the store is live
        started = time.monotonic()
        body = c.post("/assert", json={
            "expect": ["never appears"], "timeout_ms": 400,
        }).json()
        assert body["status"] == "empty"   # no line arrived in the window (CLI-3)
        # The lower bound is the claim; the upper one is a hang guard (class 21): a
        # loaded runner can spend seconds around a 400 ms window.
        assert 0.3 < time.monotonic() - started < 30.0, "should use its window, then stop"


def test_min_window_holds_the_window_open(tmp_path, monkeypatch) -> None:
    # The reason the option exists: without it, "boot then stay clean" would judge the
    # forbid over only the milliseconds the boot took. The boot line lands once the watch
    # has subscribed, so the expect is met at the very start of the window.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        wrote = on_subscribe(monkeypatch, lambda: _line_coro(c, "BOOT OK"))
        started = time.monotonic()
        body = c.post("/assert", json={
            "expect": ["BOOT OK"], "forbid": ["PANIC"],
            # A timeout far past the minimum: the upper bound below then separates "ended
            # at the minimum" from "ran to the timeout" by tens of seconds, not by one a
            # loaded runner can spend on request startup (class 21).
            "min_window_ms": 900, "timeout_ms": 60_000,
        }).json()
        elapsed = time.monotonic() - started
        assert wrote.result(5)["raw"] == "BOOT OK"
        assert body["status"] == "pass", body
        assert elapsed >= 0.85, f"the minimum window was cut short ({elapsed:.2f}s)"
        assert elapsed < 30.0, "it should end at the minimum, not run to the timeout"


def test_forbidden_line_ends_a_minimum_window_immediately(tmp_path, monkeypatch) -> None:
    # A minimum window is about proving absence, not about delaying a decided failure.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        wrote = on_subscribe(monkeypatch, lambda: _line_coro(c, "PANIC now"))
        started = time.monotonic()
        body = c.post("/assert", json={
            # Far past any startup delay, so "ended at the hit" and "waited out the window"
            # differ by tens of seconds (class 21).
            "forbid": ["PANIC"], "min_window_ms": 60_000, "timeout_ms": 60_000,
        }).json()
        elapsed = time.monotonic() - started
        assert wrote.result(5)["raw"] == "PANIC now"
        assert body["status"] == "fail"
        assert elapsed < 30.0, f"a decided failure should not wait out the window ({elapsed:.2f}s)"


# -- purge -----------------------------------------------------------------------------


def test_dry_run_reports_without_deleting(tmp_path) -> None:
    # A purge is not recoverable, so the count has to be available before the delete.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "a", "b", "c")
        before = len(c.get("/lines", params={"limit": 200}).json()["lines"])
        body = c.post("/purge", json={"all": True, "dry_run": True}).json()
        assert body["deleted"] == before and body["dry_run"] is True
        assert len(c.get("/lines", params={"limit": 200}).json()["lines"]) == before

        done = c.post("/purge", json={"all": True}).json()
        assert done["deleted"] == before
        assert c.get("/lines", params={"limit": 200}).json()["lines"] == []


def test_purge_by_session_leaves_the_rest(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "keep me before")
        c.post("/sessions", json={"name": "junk"})
        _lines(c, "big useless capture")
        c.post("/sessions/stop")
        _lines(c, "keep me after")

        body = c.post("/purge", json={"session": "junk"}).json()
        assert body["deleted"] > 0
        raws = [r["raw"] for r in c.get("/lines", params={"limit": 200}).json()["lines"]]
        assert "big useless capture" not in raws
        assert "keep me before" in raws and "keep me after" in raws
        # The label survives its data and honestly reads as empty.
        assert _named(c)[0]["lines"] == 0


def test_purge_by_id_range(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        ids = [c.post("/marker", json={"text": f"line {i}"}).json()["line_id"] for i in range(5)]
        body = c.post("/purge", json={"id_from": ids[1], "id_to": ids[3]}).json()
        assert body["deleted"] == 3
        left = [r["raw"] for r in c.get("/lines", params={"limit": 200}).json()["lines"]]
        assert "line 0" in left and "line 4" in left
        assert "line 2" not in left


def test_purge_before_ts_deletes_only_what_predates_it(tmp_path) -> None:
    """`mcu purge --before N` is the one destructive selector the suite never drove, so
    both of its own branches - a cut-off with nothing behind it, and a real cut - were
    shipped unexercised."""
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "old one", "old two")
        # Pin the cut to the stored data, not to a bare time.time(): on a 15.625 ms clock
        # `cut` landed in the same tick as "old two", which `ts < cut` then spared, and the
        # test failed 4 runs in 8 on Windows.
        old_ts = max(r["ts"] for r in c.get("/lines", params={"limit": 200}).json()["lines"])
        cut = _after(old_ts)               # strictly newer than every line so far
        _after(cut)                        # and "new one" strictly newer than the cut
        _lines(c, "new one")

        # Nothing predates the epoch: the early return, not a purge of everything.
        empty = c.post("/purge", json={"before_ts": 0.0}).json()
        assert empty == {"deleted": 0, "id_from": None, "id_to": None, "dry_run": False}

        # The range starts at 1, so it takes the daemon's own start rows with it; what
        # matters is that the dry run predicts the delete exactly and the cut lands right.
        dry = c.post("/purge", json={"before_ts": cut, "dry_run": True}).json()
        assert dry["id_from"] == 1 and dry["deleted"] >= 2 and dry["dry_run"] is True

        done = c.post("/purge", json={"before_ts": cut}).json()
        assert done["deleted"] == dry["deleted"]
        raws = [r["raw"] for r in c.get("/lines", params={"limit": 200}).json()["lines"]]
        assert "new one" in raws and "old one" not in raws and "old two" not in raws


def test_purge_needs_exactly_one_selector(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.post("/purge", json={}).status_code == 400
        assert c.post("/purge", json={"all": True, "id_from": 1}).status_code == 400
        assert c.post("/purge", json={"session": "nope"}).status_code == 400


def test_delete_session_with_data(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        started = c.post("/sessions", json={"name": "throwaway"}).json()["session"]
        _lines(c, "inside")
        c.post("/sessions/stop")
        _lines(c, "outside")

        body = c.delete(f"/sessions/{started['id']}", params={"data": "true"}).json()
        assert body["lines_deleted"] > 0
        raws = [r["raw"] for r in c.get("/lines", params={"limit": 200}).json()["lines"]]
        assert "inside" not in raws and "outside" in raws
        assert _named(c) == []


# -- session export --------------------------------------------------------------------


def test_session_export_is_a_normal_capture_file(tmp_path) -> None:
    # The export's value is that it is not a bespoke archive format: the same queries work.
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "before the run")
        started = c.post("/sessions", json={"name": "run/1", "note": "archive me"}).json()
        _lines(c, "inside the run")
        c.post("/sessions/stop")
        _lines(c, "after the run")

        resp = c.get(f"/sessions/{started['session']['id']}/export")
        assert resp.status_code == 200
        assert "run_1.db" in resp.headers["content-disposition"], "name sanitized for a filename"
        out = tmp_path / "run.db"
        out.write_bytes(resp.content)

        conn = sqlite3.connect(str(out))
        conn.row_factory = sqlite3.Row
        raws = [r["raw"] for r in conn.execute("SELECT raw FROM lines ORDER BY id")]
        assert "inside the run" in raws
        assert "before the run" not in raws and "after the run" not in raws
        sess = conn.execute("SELECT * FROM sessions").fetchall()
        assert len(sess) == 1 and sess[0]["name"] == "run/1"
        # Ids are preserved, so the copied session row still scopes its own lines.
        lo, hi = sess[0]["start_id"], sess[0]["end_id"]
        n = conn.execute(
            "SELECT COUNT(*) FROM lines WHERE id >= ? AND id <= ?", (lo, hi)
        ).fetchone()[0]
        assert n == len(raws)
        conn.close()


def test_export_of_a_running_session(tmp_path) -> None:
    """A session with no end_id yet exports everything captured so far.

    Every other export test stopped the session first, so the `id_to is None` branch was
    never exercised: it resolved the upper bound through the loop-thread connection from
    the worker thread the copy runs on, and sqlite3 refused it. Exporting the session in
    progress - including the automatic one the daemon always has open - answered 400.
    """
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "before the run")
        started = c.post("/sessions", json={"name": "still-going"}).json()
        _lines(c, "during the run")

        resp = c.get(f"/sessions/{started['session']['id']}/export")
        assert resp.status_code == 200, resp.text
        out = tmp_path / "live.db"
        out.write_bytes(resp.content)

        conn = sqlite3.connect(str(out))
        conn.row_factory = sqlite3.Row
        raws = [r["raw"] for r in conn.execute("SELECT raw FROM lines ORDER BY id")]
        assert "during the run" in raws and "before the run" not in raws
        sess = conn.execute("SELECT * FROM sessions").fetchall()
        # The copy records an unfinished run as unfinished rather than inventing an end.
        assert len(sess) == 1 and sess[0]["end_id"] is None
        conn.close()

        # And the run is still open afterwards: the export only ever reads.
        (live,) = _named(c)
        assert live["id"] == started["session"]["id"] and live["ended_ts"] is None


def test_export_by_name_and_unknown_ref(tmp_path) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.post("/sessions", json={"name": "by-name"})
        _lines(c, "payload")
        c.post("/sessions/stop")
        assert c.get("/sessions/by-name/export").status_code == 200
        assert c.get("/sessions/nope/export").status_code == 400


# -- CaptureWatch ----------------------------------------------------------------------
#
# /wait and /assert share one watch, so its ordering rules are pinned here once against a
# bare Store rather than twice through a daemon. Each of these was previously reachable
# only by driving HTTP against a sim, which is why the drain rule held for one endpoint
# and not the other.


def _watch_store(tmp_path, name):
    from mcuscope.store import Store

    return Store(str(tmp_path / name))


async def _sys(store, raw, chan="sys"):
    return await store.add_line(
        ts=time.time(), port="t", dir="-", chan=chan, seq=None, raw=raw
    )


async def _rx(store, raw):
    """A row the target sent: the only kind a verdict's watch hands out by default."""
    return await store.add_line(
        ts=time.time(), port="t", dir="rx", chan="debug", seq=None, raw=raw
    )


def test_watch_ignores_rows_committed_before_it_opened(tmp_path) -> None:
    """The watermark is read before subscribing, so only newer ids are candidates."""
    import asyncio

    from mcuscope.server import CaptureWatch

    async def run() -> None:
        store = _watch_store(tmp_path, "wm.db")
        await store.start()
        try:
            await _rx(store, "before")
            watch = CaptureWatch(store)
            watch.open()
            try:
                await _rx(store, "after")
                batch = await watch.next_batch(0.5)
                assert [r["raw"] for r in batch] == ["after"]
            finally:
                watch.close()
        finally:
            await store.stop()

    asyncio.run(run())


def test_watch_drains_a_queued_burst_after_the_deadline_has_passed(tmp_path) -> None:
    """The rule /assert was missing: a spent window still evaluates what is already queued.

    `send` is given the same timeout as the whole window, so a command that consumes it
    leaves the deadline expired with the match sitting in the queue. next_batch is called
    with a non-positive remaining and must still return the rows.
    """
    import asyncio

    from mcuscope.server import CaptureWatch

    async def run() -> None:
        store = _watch_store(tmp_path, "drain.db")
        await store.start()
        try:
            watch = CaptureWatch(store)
            watch.open()
            try:
                await _rx(store, "queued while the send ran")
                batch = await watch.next_batch(-1.0)   # window already spent
                assert [r["raw"] for r in batch] == ["queued while the send ran"]
            finally:
                watch.close()
        finally:
            await store.stop()

    asyncio.run(run())


def test_watch_separates_an_empty_window_from_a_filtered_one(tmp_path) -> None:
    """None means nothing arrived; [] means rows arrived and none matched the filter.

    Collapsing the two would end the window early on the first row of another channel.
    """
    import asyncio

    from mcuscope.server import CaptureWatch

    async def run() -> None:
        store = _watch_store(tmp_path, "filt.db")
        await store.start()
        try:
            watch = CaptureWatch(store, chan="rx")
            watch.open()
            try:
                assert await watch.next_batch(0.05) is None      # quiet window
                await _sys(store, "noise", chan="sys")
                assert await watch.next_batch(0.5) == []         # arrived, filtered out
            finally:
                watch.close()
        finally:
            await store.stop()

    asyncio.run(run())


def test_watch_counts_the_rows_the_feed_shed(tmp_path) -> None:
    """A hole in the window must be reported, or a forbid reads as judged when it is not."""
    import asyncio

    from mcuscope.server import CaptureWatch

    async def run() -> None:
        store = _watch_store(tmp_path, "drop.db")
        await store.start()
        try:
            watch = CaptureWatch(store, maxsize=2)
            watch.open()
            try:
                for i in range(5):
                    await _rx(store, f"line {i}")
                batch = await watch.next_batch(0.5)
                assert len(batch) == 2          # the queue only ever held two
                assert watch.dropped_total() == 3
            finally:
                watch.close()
        finally:
            await store.stop()

    asyncio.run(run())


def test_watch_close_releases_the_subscription(tmp_path) -> None:
    """The subscriber list must not grow by one per /wait."""
    import asyncio

    from mcuscope.server import CaptureWatch

    async def run() -> None:
        store = _watch_store(tmp_path, "unsub.db")
        await store.start()
        try:
            before = len(store._subscribers)
            watch = CaptureWatch(store)
            watch.open()
            assert len(store._subscribers) == before + 1
            watch.close()
            assert len(store._subscribers) == before
            watch.close()   # idempotent: the finally in each handler may double up
            assert len(store._subscribers) == before
        finally:
            await store.stop()

    asyncio.run(run())


# -- retention tick --------------------------------------------------------------------


def test_sweep_tick_writes_the_trim_into_the_capture(tmp_path) -> None:
    """The sys row a user actually sees, previously reachable only by waiting 60 s.

    Nothing in the suite matched "storage: trimmed": the sweeps were tested directly and
    everything wrapped around them - this row, the hourly cadence, the failure guard - sat
    behind the sleeping loop.
    """
    import asyncio

    from mcuscope.store import Store

    async def run() -> None:
        store = Store(str(tmp_path / "trim.db"))
        await store.start(max_db_bytes=1)   # any content at all is over the cap
        try:
            for i in range(40):
                await _sys(store, f"filler {i}")
            trimmed = await store.sweep_tick(tick=1)
            assert trimmed > 0
            rows, _ = store.query_lines(chans=["sys"], limit=100)
            assert any("storage: trimmed" in r["raw"] for r in rows), rows
        finally:
            await store.stop()

    asyncio.run(run())


def test_sweep_tick_survives_a_failing_sweep(tmp_path) -> None:
    """A sweep that raises must not kill the daemon's maintenance loop."""
    import asyncio

    from mcuscope.store import Store

    async def run() -> None:
        store = Store(str(tmp_path / "boom.db"))
        await store.start()
        try:
            await store._initial_sweep_task   # it calls the same sweeps
            ran = []

            async def boom() -> int:
                ran.append(1)
                raise RuntimeError("disk gone")

            store._sweep_size_async = boom          # type: ignore[method-assign]
            assert await store.sweep_tick(tick=1) == 0   # swallowed, not raised
            assert ran == [1], "the failing sweep never ran, so nothing was swallowed"
        finally:
            await store.stop()

    asyncio.run(run())


def test_sweep_tick_runs_the_age_sweep_only_when_the_hour_divides(tmp_path) -> None:
    import asyncio

    from mcuscope.store import _RETENTION_TICKS, Store

    async def run() -> None:
        store = Store(str(tmp_path / "cadence.db"))
        await store.start()
        try:
            await store._initial_sweep_task   # it calls the same sweeps
            calls = []

            async def spy() -> int:
                calls.append(1)
                return 0

            store._sweep_retention_async = spy      # type: ignore[method-assign]
            await store.sweep_tick(tick=1)
            assert calls == []
            await store.sweep_tick(tick=_RETENTION_TICKS)
            assert len(calls) == 1
        finally:
            await store.stop()

    asyncio.run(run())


def test_unknown_session_is_a_400_on_lines_and_on_assert(tmp_path) -> None:
    """One policy, on both endpoints: a ref that resolves to nothing is refused.

    /lines used to answer it as an empty 200, which reads to an agent exactly like "that
    run captured nothing"; /assert has always refused. Pinning them together is what stops
    the next change from quietly giving one endpoint the other's behaviour.
    """
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "one", "two")
        refused_lines = c.get("/lines", params={"session": "no-such-run"})
        assert refused_lines.status_code == 400
        assert refused_lines.json()["error"] == "no such session: no-such-run"
        refused = c.post("/assert", json={"expect": ["one"], "session": "no-such-run"})
        assert refused.status_code == 400
        assert "no such session" in refused.json()["error"]


# -- a hole in the feed is reported by the handler, not just counted by the watch -----------


def _flood(store, count: int, first: str | None = None) -> None:
    """Broadcast `count` rows straight into the subscriber feed, `first` before the rest."""
    for i in range(count):
        store._broadcast({
            "id": 900_000 + i, "port": "", "dir": "rx", "chan": "debug",
            "raw": first if (i == 0 and first) else f"noise{i}",
        })


def test_a_live_assert_reports_the_rows_its_feed_shed(stack, monkeypatch) -> None:
    """A verdict reached over a window with holes in it must say so.

    CaptureWatch counts the shed rows and a unit test pins that, but a unit test cannot see a
    handler that stops putting the count in its response - which is exactly what /assert did
    while its /wait sibling was fixed and pinned.
    """
    import httpx

    from mcuscope.store import Store

    store = stack.app.state.store
    original = Store.subscribe
    monkeypatch.setattr(Store, "subscribe",
                        lambda self, pf=None, maxsize=2000, **kw: original(self, pf, 4, **kw))

    # On the loop, once the watch has subscribed: a burst fired on a timer could land
    # before the subscribe on a loaded runner and shed nothing (class 21).
    burst = on_subscribe(monkeypatch, lambda: _flood(store, 50))
    res = httpx.post(stack.base_url + "/assert",
                     json={"expect": ["NEVER-APPEARS-ANYWHERE"], "timeout_ms": 1500},
                     timeout=20).json()
    burst.result(5)
    assert res["dropped"] > 0, (
        f"rows were shed and the verdict reported none: a fail from this run is "
        f"indistinguishable from a window that was genuinely judged ({res})"
    )


def test_a_wait_that_matched_still_reports_what_it_lost(stack, monkeypatch) -> None:
    """The match return has the same hole as the timeout return, and had a different answer.

    The scan that finds the match is an await, so the writer keeps shedding during it. The
    existing test sheds the needle itself, so it only ever drives the timeout return, and the
    match return kept reading `dropped_so_far` - the count as of the batch already taken.
    """
    import httpx

    from mcuscope import server as server_mod
    from mcuscope.store import Store

    store = stack.app.state.store
    original = Store.subscribe
    monkeypatch.setattr(Store, "subscribe",
                        lambda self, pf=None, maxsize=2000, **kw: original(self, pf, 4, **kw))

    real_search = server_mod._search_batch
    fired: list[bool] = []

    def flooding_search(pattern, raws):
        # Shed rows from inside the scan itself, which is the window the match return missed.
        if not fired:
            fired.append(True)
            _flood(store, 50)
        return real_search(pattern, raws)

    monkeypatch.setattr(server_mod, "_search_batch", flooding_search)

    # The sim is broadcasting throughout, so rows are shed before the scan too and a bare
    # `dropped > 0` would hold on the stale count as well. Assert instead that the answer was
    # collected fresh at the point of answering: only dropped_total() takes what the scan shed.
    collected: list[int] = []
    real_total = server_mod.CaptureWatch.dropped_total

    def spy_total(self) -> int:
        value = real_total(self)
        collected.append(value)
        return value

    monkeypatch.setattr(server_mod.CaptureWatch, "dropped_total", spy_total)

    # The needle repeats until the wait answers, never fires once: the watch queue is 4
    # deep and the feed sheds oldest-first, so on a loaded runner a one-shot needle that
    # lands while the handler is inside a scan await is itself shed as soon as four more
    # sim rows arrive - and the only matchable row is gone, turning "match" into an
    # honest "timeout" (reproduced deterministically by stalling the scan 1 s). Every
    # returned batch is preceded by a drain, so a surviving needle is guaranteed the
    # moment the handler makes any progress at all, however slowly.
    answered = threading.Event()

    def needle() -> None:
        while not answered.is_set():
            _flood(store, 1, first="NEEDLE-IN-THE-BATCH")
            time.sleep(0.05)

    needle_thread = threading.Thread(target=needle, daemon=True)
    needle_thread.start()
    try:
        res = httpx.post(stack.base_url + "/wait",
                         json={"match": "NEEDLE-IN-THE-BATCH", "timeout_ms": 2000},
                         timeout=20).json()
    finally:
        answered.set()
        needle_thread.join(timeout=2)
    assert res["status"] == "match", f"the needle was not matched, wrong path driven ({res})"
    assert collected, "the match return answered without collecting what the scan had shed"
    assert res["dropped"] == collected[-1], (
        f"the match return reported a count it did not just collect ({res})"
    )
    assert res["dropped"] > 0, (
        f"the scan that found the match shed rows and reported none ({res})"
    )


def test_purge_with_one_bound_takes_the_capture_end_as_the_other(tmp_path) -> None:
    """Branch instrumentation showed neither one-sided range was ever driven."""
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "one", "two", "three", "four")
        ids = [row["id"] for row in c.get("/lines", params={"order": "asc"}).json()["lines"]]
        # id_from alone runs to the end of the capture.
        body = c.post("/purge", json={"id_from": ids[2], "dry_run": True}).json()
        assert body["id_to"] == ids[-1]
        assert body["deleted"] == len(ids) - 2
        # id_to alone runs from the start of it.
        body = c.post("/purge", json={"id_to": ids[1], "dry_run": True}).json()
        assert body["id_from"] == 1
        assert body["deleted"] == 2


def test_purge_with_an_inverted_range_deletes_nothing(tmp_path) -> None:
    """Deleting the `hi < lo` short-circuit alone does not fail this, and should not: the
    range is empty either way. What it detects is the tempting repair - normalising the
    bounds instead of refusing them, which turns a typo into a deletion nobody asked for.
    """
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "keep me", "and me")
        ids = [row["id"] for row in c.get("/lines", params={"order": "asc"}).json()["lines"]]
        body = c.post("/purge", json={"id_from": ids[-1], "id_to": ids[0]}).json()
        assert body["deleted"] == 0
        after = [row["id"] for row in c.get("/lines", params={"order": "asc"}).json()["lines"]]
    assert after == ids, "an inverted range deleted rows instead of nothing"


def test_the_pattern_bound_is_on_the_total_not_each_list(tmp_path) -> None:
    """SPEC 3.4 bounds `expect` and `forbid` at 16 in total; the model bounded each at 16.

    Each pattern costs a query retrospectively and a scan live, which is what the bound is
    for, so 16 + 16 bought twice the work the limit exists to prevent.
    """
    from mcuscope.server import MAX_ASSERT_PATTERNS

    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        half = MAX_ASSERT_PATTERNS // 2
        ok = c.post("/assert", json={"expect": ["a"] * half, "forbid": ["b"] * half})
        assert ok.status_code == 200
        over = c.post("/assert", json={
            "expect": ["a"] * MAX_ASSERT_PATTERNS, "forbid": ["b"] * MAX_ASSERT_PATTERNS,
        })
        assert over.status_code == 400
        assert "total" in over.json()["error"]


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_purge_refuses_a_non_finite_before_ts_and_deletes_nothing(tmp_path, token) -> None:
    app = mk_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        _lines(c, "keep me")
        before = len(c.get("/lines", params={"limit": 200}).json()["lines"])
        r = c.post("/purge", content=f'{{"before_ts": {token}}}',
                   headers={"Content-Type": "application/json"})
        assert r.status_code == 400, r.text
        assert r.json()["error"] == "before_ts must be a finite number"
        assert len(c.get("/lines", params={"limit": 200}).json()["lines"]) == before


@pytest.mark.parametrize("scope", [{}, {"since_id": 0}, {"session": "s"}])
def test_a_stored_window_ends_at_the_newest_line_of_the_call(tmp_path, monkeypatch, scope) -> None:
    """Every pattern and the count judge the same lines, whatever is stored between them."""
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as c:
        c.post("/sessions", json={"name": "s"})
        _lines(c, "boot")
        store = c.app.state.store
        real, left = store.query_lines_safe, ["started", "done"]

        async def slow(**kw):
            out = await real(**kw)
            if left and kw.get("match"):
                await _line_coro(c, left.pop(0))
            return out

        monkeypatch.setattr(store, "query_lines_safe", slow)
        body = c.post("/assert", json={"expect": ["boot", "done", "started"], **scope}).json()
        assert not left, "precondition: both lines came during the call"
        assert [e["matched"] for e in body["expect"]] == [True, False, False], body
        assert body["checked_lines"] == 1
