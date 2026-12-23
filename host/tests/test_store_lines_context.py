"""`context` on /lines and `mcu lines -C` (SPEC 3.4, 4): the rows around each match."""

from __future__ import annotations

import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import protocol as p
from tests.support import Stack, add_row, captured_plan, mk_app, on_loop, started_store
from tests.test_cli import run_mcu


@pytest.fixture
def c(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as client:
        yield client


def _fill(target, raws: list[str], port: str = "b", chan: str = "debug") -> int:
    """Store `raws`; the id of the first, so `raws[i]` is row `first + i` with no port attached."""
    store = target.app.state.store
    ids = [on_loop(target, store.add_line(
        ts=time.time(), port=port, dir="rx", chan=chan, seq=None, raw=r))["id"] for r in raws]
    return ids[0]


def _get(c: TestClient, **params) -> dict:
    r = c.get("/lines", params={"port": "b", "chan": "debug", "order": "asc", **params})
    assert r.status_code == 200, r.text
    return r.json()


def _shape(body: dict) -> list[tuple[str, bool, int]]:
    return [(r["raw"], r["match"], r["group"]) for r in body["lines"]]


def test_matches_come_with_the_rows_around_them(c) -> None:
    _fill(c, ["a", "b", "HIT 1", "c", "d", "e", "f", "HIT 2", "g"])
    out = _get(c, match="HIT", context=1)
    want = [("b", False, 0), ("HIT 1", True, 0), ("c", False, 0),
            ("f", False, 1), ("HIT 2", True, 1), ("g", False, 1)]
    assert _shape(out) == want and out["truncated"] is False
    assert _shape(_get(c, match="HIT", context=1, order="desc")) == want[::-1]


@pytest.mark.parametrize(("between", "groups"), [
    ([], 1), (["x"], 1), (["x", "y"], 1), (["x", "y", "z"], 2),
])
def test_contexts_that_overlap_or_touch_are_one_group(c, between, groups) -> None:
    _fill(c, ["HIT", *between, "HIT"])
    rows = _shape(_get(c, match="HIT", context=1))
    assert len({g for _, _, g in rows}) == groups
    assert len(rows) == min(len(between), 2) + 2, "no row twice"


def test_the_other_filters_choose_the_context_too(c) -> None:
    first = _fill(c, ["a", "b"])
    _fill(c, ["elsewhere"], port="other")
    _fill(c, ["!p 1 v=2"], chan="event")
    hit = _fill(c, ["HIT", "z", "zz"])
    assert [r["raw"] for r in _get(c, match="HIT", context=2)["lines"]] \
        == ["a", "b", "HIT", "z", "zz"]
    # Every window bound holds for the context.
    assert [r["raw"] for r in _get(c, match="HIT", context=2, since_id=first,
                                   id_to=hit + 1)["lines"]] == ["b", "HIT", "z"]
    chans = {"chan": ["debug", "event"], "match": "HIT", "context": 1}
    assert [r["raw"] for r in _get(c, **chans)["lines"]] == ["!p 1 v=2", "HIT", "z"]
    assert [r["raw"] for r in _get(c, **chans, data=0)["lines"]] == ["b", "HIT", "z"]


def test_limit_counts_matches_and_a_further_match_in_view_is_marked(c) -> None:
    _fill(c, ["HIT 1", "x", "HIT 2", "y", "HIT 3"])
    out = _get(c, match="HIT", context=2, limit=1)
    assert out["truncated"] is True
    assert _shape(out) == [("HIT 1", True, 0), ("x", False, 0), ("HIT 2", True, 0)]
    newest = _get(c, match="HIT", context=1, limit=1, order="desc")
    assert _shape(newest) == [("HIT 3", True, 0), ("y", False, 0)]


def test_context_bounds_are_refused(c) -> None:
    def status(**params) -> tuple[int, str]:
        r = c.get("/lines", params=params)
        return r.status_code, r.json().get("error", "")

    assert status(context=1) == (400, "context needs match")
    code, text = status(match="x", context=100, limit=105)
    assert code == 400 and text.endswith("a limit of at most 104 matches")
    assert status(match="x", context=100, limit=104)[0] == 200
    assert status(match="x", context=p.CONTEXT_MAX + 1)[0] == 422
    assert "match" not in str(c.get("/lines", params={"match": "x", "context": 0}).json())


def test_the_cli_prints_groups_and_says_where_to_go_on(stack: Stack) -> None:
    first = _fill(stack, ["a", "CTX 1", "b", "c", "d", "CTX 2", "e"], port="board")
    base = ("-p", "board", "lines", "--chan", "debug", "--since-id", str(first - 1))
    out = run_mcu(stack, *base, "--match", "CTX", "-C", "1")
    assert out.returncode == 0, out.stderr
    rows = [ln[:2] + ln.split("| ")[-1] if ln != "--" else ln for ln in out.stdout.splitlines()]
    assert rows == ["  a", "> CTX 1", "  b", "--", "  d", "> CTX 2", "  e"]
    # The note names the match it stopped at, not a context line past it.
    # Its id is read back: the simulator stores rows of its own in between.
    hit = json.loads(run_mcu(stack, "--json", *base, "--match", "CTX 1").stdout)["lines"][0]["id"]
    out = run_mcu(stack, *base, "--match", "CTX", "-C", "1", "--limit", "1")
    assert f"--since-id {hit})" in out.stderr, out.stderr
    assert "truncated at 1 matches" in out.stderr
    out = run_mcu(stack, "--json", *base, "--match", "CTX", "-C", "1")
    body = json.loads(out.stdout)
    assert [(r["raw"], r["match"]) for r in body["lines"]][:2] == [("e", False), ("CTX 2", True)]


@pytest.mark.parametrize(("argv", "says"), [
    (["-C", "2"], "needs --match"),
    (["-C", "2", "--match", "x", "--changes"], "drop --changes and --names"),
    (["-C", "2", "--match", "x", "--names", "v"], "drop --changes and --names"),
    (["-C", "1", "--match", "x", "--limit", "1001"], "at most 1000 matches"),
    (["-C", "100", "--match", "x", "--limit", "105"], "at most 104 matches"),
])
def test_the_cli_refuses_a_context_it_cannot_show(capsys, argv, says) -> None:
    from mcuscope import cli
    from tests.support import UNREACHABLE

    assert cli.main(["lines", *argv, *UNREACHABLE]) == 1
    assert says in capsys.readouterr().err


async def test_a_page_has_one_lower_id_bound(tmp_path) -> None:
    """Given two, SQLite seeks to the first and walks to the other: the rows after a late
    match in a long --last-ms window took 25 ms each, times 1000 matches."""
    store = await started_store(tmp_path / "c.db")
    try:
        ids = [(await add_row(store, 100.0 + i, f"r{i}"))["id"] for i in range(40)]
        seen: list[str] = []
        store._conn.set_trace_callback(seen.append)
        rows, _ = store.query_lines(id_from=ids[2], since_id=ids[35], since_ts=101.0,
                                    order="asc", limit=2)
        store._conn.set_trace_callback(None)
        assert [r["id"] for r in rows] == ids[36:38]
        page = next(q for q in seen if "raw" in q)
        assert re.findall(r"\bid >=? (\d+)|\bid > (\d+)", page) == [(str(ids[36]), "")], page
        assert store.query_lines(since_id=2**63 - 1)[0] == []
    finally:
        await store.stop()


async def test_a_match_stored_after_the_match_query_is_not_context(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    store._conn.create_function("regexp", 2, lambda pat, raw: pat in raw)
    try:
        await add_row(store, 1.0, "HIT 1")
        real = store.query_lines

        def query(**kwargs):
            out = real(**kwargs)
            if kwargs.get("match"):
                store._conn.execute("INSERT INTO lines(ts, port, dir, chan, raw) "
                                    "VALUES (2.0, 'board', 'rx', 'debug', 'HIT 2')")
                store._next_id += 1
            return out

        store.query_lines = query
        rows, truncated = store.query_lines_context(
            lambda pat, raw: pat in raw, 1, match="HIT", since_id=None, id_to=None, limit=10,
            order="asc")
        assert [(r["raw"], r["match"]) for r in rows] == [("HIT 1", True)] and not truncated
    finally:
        await store.stop()


async def test_the_daemons_event_rows_are_not_searched_for_through_the_boards(tmp_path) -> None:
    store = await started_store(tmp_path / "c.db")
    try:
        plans = captured_plan(store, lambda: store.query_lines(port="board", data=False))
        assert any("idx_lines_port_chan_id (port=? AND chan=?" in p for p in plans), plans
        await store.add_line(ts=1.0, port="", dir="-", chan="event", seq=None, raw="own")
        assert [r["raw"] for r in store.query_lines(port="board", data=False)[0]] == ["own"]
    finally:
        await store.stop()
