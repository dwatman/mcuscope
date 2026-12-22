"""`query_plot_history` and `GET /plot/history`: a long window as whole samples (SPEC 9.2)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from mcuscope import store as store_mod
from mcuscope.server import MAX_HISTORY_NAMES
from mcuscope.store import Store
from tests.support import mk_app, on_loop

# Recent enough that retention keeps it, and on a bucket edge of every width used here.
T0 = time.time() // 600 * 600 - 7200


async def _store(tmp_path) -> Store:
    store = Store(str(tmp_path / "history.db"))
    await store.start()
    return store


async def _add(store: Store, ts: float, port: str = "a", **values: float) -> int:
    row = await store.add_line(
        ts=ts, port=port, dir="rx", chan="event", seq=None, raw="!ps",
        plot=[(int((ts - T0) * 1000), "1", name, value) for name, value in values.items()])
    return row["id"]


def _values(page: dict, column: int = 0) -> list:
    return [row[3][column] for row in page["rows"]]


async def test_a_bucket_keeps_each_channels_first_last_lowest_and_highest_sample(tmp_path) -> None:
    store = await _store(tmp_path)
    try:
        wave = [5, 6, 9, 6, 5, 1, 5, 6, 7, 6]
        other = [0, 0, 0, 1, 0, 0, 0, 0, 0, 0]
        ids = [await _add(store, T0 + i / 10, v=v, b=b)
               for i, (v, b) in enumerate(zip(wave, other, strict=True))]
        page = store.query_plot_history(names=["v", "b"], port="a", bucket_ms=1000)
        # v: first 0, last 9, low 5, high 2. b: high 3. Every one is a whole sample.
        assert [r[0] for r in page["rows"]] == [ids[i] for i in (0, 2, 3, 5, 9)]
        assert _values(page) == [5, 9, 6, 1, 6] and _values(page, 1) == [0, 0, 1, 0, 0]
        assert page["rows"][1][1:3] == [pytest.approx(T0 + 0.2), 200]
        assert page["more"] is False and page["from_id"] == 1
        every = store.query_plot_history(names=["v"], port="a")
        assert _values(every) == wave
    finally:
        await store.stop()


async def test_a_line_without_a_channel_has_null_for_it(tmp_path) -> None:
    store = await _store(tmp_path)
    try:
        await _add(store, T0, v=1)
        await _add(store, T0 + 1, w=2)
        page = store.query_plot_history(names=["w", "v", "never"], port="a")
        assert [r[3] for r in page["rows"]] == [[None, 1, None], [2, None, None]]
    finally:
        await store.stop()


async def test_history_reads_one_port_and_the_given_window(tmp_path) -> None:
    store = await _store(tmp_path)
    try:
        ids = []
        for i in range(6):
            ids.append(await _add(store, T0 + i * 60, v=i))
            await _add(store, T0 + i * 60, port="b", v=100 + i)
        read = lambda **kw: store.query_plot_history(names=["v"], port="a", **kw)  # noqa: E731
        assert _values(read()) == [0, 1, 2, 3, 4, 5]
        assert _values(read(id_from=ids[1] + 1, id_to=ids[3])) == [2, 3]
        assert _values(read(from_ts=T0 + 180)) == [3, 4, 5]
        assert _values(read(from_ts=T0 + 180, bucket_ms=600_000)) == [3, 5]
        empty = read(id_from=ids[5] + 5)
        assert empty == {"rows": [], "from_id": ids[5] + 5, "more": False}
    finally:
        await store.stop()


@pytest.mark.parametrize("bucket_ms", [0, 1000])
async def test_pages_join_into_the_unpaged_read(tmp_path, bucket_ms) -> None:
    store = await _store(tmp_path)
    try:
        for i in range(60):
            await _add(store, T0 + i / 5, v=(i * 7) % 11, w=i)
        whole = store.query_plot_history(names=["v", "w"], port="a", bucket_ms=bucket_ms)
        rows, id_to, pages = [], None, 0
        while True:
            page = store.query_plot_history(names=["v", "w"], port="a", id_to=id_to,
                                            bucket_ms=bucket_ms, budget_s=0)
            rows, pages = page["rows"] + rows, pages + 1
            if not page["more"]:
                break
            assert id_to is None or page["from_id"] <= id_to, "a page must move the read back"
            id_to = page["from_id"] - 1
        assert rows == whole["rows"]
        assert pages > 5
    finally:
        await store.stop()


async def test_a_page_is_capped_in_samples(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "PLOT_HISTORY_ROWS", 10)
    store = await _store(tmp_path)
    try:
        for i in range(30):
            await _add(store, T0 + i, v=i)
        page = store.query_plot_history(names=["v"], port="a", budget_s=60)
        assert _values(page) == list(range(20, 30)) and page["more"] is True
    finally:
        await store.stop()


async def test_a_clock_stepped_back_does_not_stall_or_lose_the_read(tmp_path) -> None:
    store = await _store(tmp_path)
    try:
        for i in range(20):
            await _add(store, T0 + 5000 + i, v=i)
        for i in range(20, 40):
            await _add(store, T0 + i, v=i)
        assert _values(store.query_plot_history(names=["v"], port="a")) == list(range(40))
        page = store.query_plot_history(names=["v"], port="a", bucket_ms=5000)
        assert _values(page)[0] == 0 and _values(page)[-1] == 39
        assert {19, 20} <= set(_values(page)), "a bucket never spans the step"
    finally:
        await store.stop()


@pytest.mark.parametrize("step_s", [60, 300])
async def test_buckets_stay_small_where_the_clock_ran_the_same_times_twice(
    tmp_path, step_s) -> None:
    store = await _store(tmp_path)
    try:
        for i in range(800):   # a sample a second; the clock goes back at 400
            await _add(store, T0 + i - (step_s if i >= 400 else 0), v=i)
        page = store.query_plot_history(names=["v"], port="a", bucket_ms=4000)
        kept = _values(page)
        assert kept[0] == 0 and kept[-1] == 799
        # A bucket that starts just after the step may run into the slack before it.
        assert max(b - a for a, b in zip(kept, kept[1:], strict=False)) <= 16
        ids = [r[0] for r in store.query_plot_history(names=["v"], port="a")["rows"]]
        near = store.query_plot_history(names=["v"], port="a", bucket_ms=1000,
                                        id_from=ids[360], id_to=ids[440])
        assert _values(near) == list(range(360, 441))
    finally:
        await store.stop()


async def test_another_ports_late_stamps_do_not_cut_the_buckets(tmp_path) -> None:
    store = await _store(tmp_path)
    try:
        for i in range(200):
            await _add(store, T0 + i / 100, v=i)
            await _add(store, T0 + i / 100 - 3, port="b", v=i)
        page = store.query_plot_history(names=["v"], port="a", bucket_ms=1000)
        assert _values(page) == [0, 99, 100, 199]
    finally:
        await store.stop()


async def test_a_window_edge_the_clock_passed_twice_keeps_the_samples_before_the_step(
    tmp_path) -> None:
    store = await _store(tmp_path)
    try:
        for i in range(60):   # a sample every 10 s, then the clock goes back 300 s
            await _add(store, T0 + i * 10, v=i)
        for i in range(60, 90):
            await _add(store, T0 + (i - 30) * 10, v=i)
        page = store.query_plot_history(names=["v"], port="a", from_ts=T0 + 400)
        assert set(range(40, 90)) <= set(_values(page))
        assert _values(page)[0] >= 38, "and no more than the slack older"
    finally:
        await store.stop()


async def test_a_quiet_port_does_not_read_through_a_busy_ones_samples(
    tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "PLOT_HISTORY_SEEK_LINES", 10)
    store = await _store(tmp_path)
    try:
        first = await _add(store, T0, port="b", v=1)
        for i in range(100):
            await _add(store, T0 + i, v=i)
        await store.add_line(ts=T0 + 100, port="b", dir="rx", chan="debug", seq=None, raw="hi")
        page = store.query_plot_history(names=["v"], port="b", budget_s=0)
        assert page["rows"] == [] and page["more"] is True, "the budget ends a search too"
        page = store.query_plot_history(names=["v"], port="b", id_to=page["from_id"] - 1)
        assert [r[0] for r in page["rows"]] == [first] and page["more"] is False
        assert store.query_plot_history(names=["v"], port="b", id_from=first + 1)["rows"] == []
    finally:
        await store.stop()


@pytest.fixture
def client(tmp_path):
    with TestClient(mk_app(tmp_path), base_url="http://127.0.0.1") as c:
        yield c


def test_the_endpoint_pages_and_refuses(client) -> None:
    store = client.app.state.store
    ids = [on_loop(client, _add(store, T0 + i, v=i)) for i in range(5)]
    get = lambda **kw: client.get("/plot/history", params={"names": "v", "port": "a", **kw})  # noqa: E731
    body = get(since_id=ids[0], id_to=ids[3]).json()
    assert body["names"] == ["v"] and body["port"] == "a" and body["more"] is False
    assert [r[0] for r in body["rows"]] == ids[1:4]
    assert body["rows"][0] == [ids[1], T0 + 1, 1000, [1.0]]
    for params, error in (
        ({"names": ","}, "names is required"),
        ({"names": "v,v"}, "names lists v twice"),
        ({"port": "nosuch"}, "no such port: nosuch"),
        ({"from_ts": "nan"}, "from_ts must be a finite number"),
        ({"names": ",".join(f"n{i}" for i in range(MAX_HISTORY_NAMES + 1))},
         f"names: at most {MAX_HISTORY_NAMES}"),
    ):
        r = get(**params)
        assert r.status_code == 400 and r.json()["error"] == error, r.text
    assert client.get("/plot/history", params={"names": "v"}).status_code == 422, "port is required"
    assert get(bucket_ms=-1).status_code == 422
