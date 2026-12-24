"""What an exported file says about each row, for a reader that has only the file: the board
it came from, a readable time, the unit, and CAN frames in a form other tools read."""

from __future__ import annotations

import csv
import io
import json
import zipfile

import pytest

from mcuscope import render, server
from tests.support import on_loop

T0 = 1_700_000_000.25


def add(client, raw: str, *, port: str = "a", ts: float = T0, can=None, plot=None) -> int:
    return on_loop(client, client.app.state.store.add_line(
        ts=ts, port=port, dir="rx", chan="event", seq=None, raw=raw, can=can, plot=plot))["id"]


def add_can(client, can_id: int, data: bytes, *, port="a", bus=1, ext=False, rtr=False, dlc=None):
    return add(client, "!can", port=port, can={
        "tick_ms": 5, "bus": bus, "can_id": can_id, "ext": ext, "rtr": rtr,
        "dlc": len(data) if dlc is None else dlc, "data": data})


def add_plot(client, value: float, *, name="v", sid: str | None = "0", port="a"):
    return add(client, "!ps", port=port, plot=[(1, sid, name, value)])


def rows_of(client, path: str, **params) -> list[dict[str, str]]:
    r = client.get(path, params=params)
    assert r.status_code == 200, r.text
    return list(csv.DictReader(io.StringIO(r.text)))


def test_every_csv_carries_the_local_time(client) -> None:
    add_can(client, 0x100, b"\x01")
    add_plot(client, 1.5)
    want = render.fmt_local(T0)
    assert want.endswith(".250") and len(want) == len("2023-11-14 22:13:20.250")
    for path, params in (
        ("/lines/export", {"format": "csv", "chan": "event"}),
        ("/can/frames", {"format": "csv"}),
        ("/plot/export", {"names": "v"}),
        ("/plot/export", {"names": "v", "format": "wide"}),
    ):
        assert rows_of(client, path, **params)[0]["time"] == want, path


def test_two_boards_rows_can_be_told_apart(client) -> None:
    """Both boards name a channel `v` and send id 100: without the port their rows are one
    indistinguishable series."""
    for port, value in (("a", 1.0), ("b", 9.0)):
        add_can(client, 0x100, b"\x01", port=port)
        add_plot(client, value, port=port)
    assert [r["port"] for r in rows_of(client, "/can/frames", format="csv")] == ["a", "b"]
    long = rows_of(client, "/plot/export", names="v")
    assert [(r["port"], r["value"]) for r in long] == [("a", "1.0"), ("b", "9.0")]
    wide = rows_of(client, "/plot/export", names="v", format="wide")
    assert [(r["port"], r["v"]) for r in wide] == [("a", "1.0"), ("b", "9.0")]


def test_a_can_frame_has_a_cell_no_spreadsheet_reads_as_a_number(client) -> None:
    add_can(client, 0x123, bytes.fromhex("1E05"))
    add_can(client, 0x18A, bytes.fromhex("0011"), ext=True)
    add_can(client, 0x7FF, b"", rtr=True, dlc=8)
    rows = rows_of(client, "/can/frames", format="csv")
    assert [r["frame"] for r in rows] == ["123#1E05", "0000018A#0011", "7FF#R8"]
    assert rows[0]["data"] == "1E05", "the plain column stays as it was"


def test_the_candump_format(client) -> None:
    add_can(client, 0x5, bytes.fromhex("DEADBEEF"))
    add_can(client, 0x18A, b"\x2f", ext=True, bus=2)
    add_can(client, 0x400, b"", rtr=True, dlc=0)
    add_can(client, 0x401, b"")
    r = client.get("/can/frames", params={"format": "candump"})
    assert r.headers["content-disposition"].endswith('.log"')
    assert r.text.splitlines() == [
        "(1700000000.250000) can1 005#DEADBEEF",
        "(1700000000.250000) can2 0000018A#2F",
        "(1700000000.250000) can1 400#R0",
        "(1700000000.250000) can1 401#",
    ]


def test_candump_of_several_boards_needs_a_port(client) -> None:
    add_can(client, 0x100, b"\x01")
    add_can(client, 0x200, b"\x02", port="b")
    r = client.get("/can/frames", params={"format": "candump"})
    assert r.status_code == 400 and "port=" in r.json()["error"]
    r = client.get("/can/frames", params={"format": "candump", "port": "b"})
    assert r.text == "(1700000000.250000) can1 200#02\n"


@pytest.mark.parametrize("decode", [0, 1])
def test_long_rows_carry_the_unit_in_force(client, decode) -> None:
    add(client, "!pd 0 v:f4:V")
    add_plot(client, 1.0)
    add(client, "!pd 0 v:f4:mV")
    add_plot(client, 2.0)
    add_plot(client, 3.0, name="adhoc", sid=None)
    rows = rows_of(client, "/plot/export", decode=decode)
    assert [(r["name"], r["unit"]) for r in rows] == [("v", "V"), ("v", "mV"), ("adhoc", "")]


def test_a_refused_wide_export_lists_every_channel(client) -> None:
    names = [f"motor_current_{i}" for i in range(9)]
    for i, name in enumerate(names):
        add_plot(client, 1.0 + i, name=name, sid=str(i % 2))
    error = client.get("/plot/export", params={"format": "wide"}).json()["error"]
    assert all(name in error for name in names), error


def test_omitted_names_mean_every_channel(client, monkeypatch) -> None:
    add_plot(client, 1.0, name="x")
    add_plot(client, 2.0, name="y")
    add_plot(client, 3.0, name="z", sid="1", port="b")
    assert [r["name"] for r in rows_of(client, "/plot/export")] == ["x", "y", "z"]
    assert [r["name"] for r in rows_of(client, "/plot/export", port="b")] == ["z"]
    # One stream in the window: its channels alone are the columns.
    wide = client.get("/plot/export", params={"format": "wide", "port": "a"}).text
    assert wide.splitlines()[0].split(",")[3:5] == ["x", "y"] and "z" not in wide.splitlines()[0]
    r = client.get("/plot/export", params={"format": "wide"})
    assert r.status_code == 400 and "share one stream" in r.json()["error"]
    assert r.json()["error"].endswith("stream 0: x, y; stream 1: z"), "it says what to split by"
    # Given and empty is still a mistake, not a request for all of them.
    assert client.get("/plot/export", params={"names": ""}).status_code == 400
    # A name the summary has dropped is still exported.
    monkeypatch.setattr(client.app.state.store, "_plot_summary", {})
    assert [r["name"] for r in rows_of(client, "/plot/export")] == ["x", "y", "z"]


def test_omitted_names_on_an_empty_capture_is_a_header(client) -> None:
    assert client.get("/plot/export").text.count("\n") == 1
    r = client.get("/plot/export", params={"format": "wide"})
    assert r.status_code == 200 and r.text == "time,ts,tick_ms,port\n"


def test_plot_defs_pages_past_its_limit(client) -> None:
    ids = [add(client, f"!pd {i} v:f4") for i in range(5)]
    add(client, "!pdx not a definition")
    store = client.app.state.store
    page, more = on_loop(client, store.plot_defs_safe(
        port="a", since_id=ids[0], id_to=None, limit=2))
    assert [r["id"] for r in page] == ids[1:3] and more
    page, more = on_loop(client, store.plot_defs_safe(
        port=None, since_id=ids[2], id_to=ids[4], limit=2))
    assert [r["id"] for r in page] == ids[3:5] and not more


def bundle(client, sid: int) -> zipfile.ZipFile:
    r = client.get(f"/sessions/{sid}/bundle")
    assert r.status_code == 200, r.text
    return zipfile.ZipFile(io.BytesIO(r.content))


def session(client) -> int:
    return client.post("/sessions", json={"name": "run"}).json()["session"]["id"]


def test_a_bundle_has_a_can_log_per_board_and_the_units(client) -> None:
    sid = session(client)
    add(client, "!pd 0 v:f4:V")
    add_plot(client, 1.0)
    add_can(client, 0x100, b"\x01")
    add_can(client, 0x200, b"\x02", port="b")
    client.post("/sessions/stop")
    zf = bundle(client, sid)
    assert zf.read("can_a.log").decode().endswith("100#01\n")
    assert zf.read("can_b.log").decode().endswith("200#02\n")
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["plots"] == [{"file": "plot_a_0.csv", "port": "a", "sid": "0", "channels": [
        {"name": "v", "column": "v", "type": "f4", "unit": "V"}]}]
    assert manifest["lost"] == {}
    assert all(i.date_time[0] >= 2023 for i in zf.infolist()), "a member dated 1980"


def test_a_bundle_names_a_loss_recorded_after_the_session(client) -> None:
    """The row saying lines were lost can be stored after the session's end marker, where no
    member of the zip reaches it."""
    sid = session(client)
    line_id = add(client, "x")
    client.post("/sessions/stop")
    raw = f"port a: dropped 3 more received lines between A and B (after line {line_id})"
    on_loop(client, client.app.state.store.add_line(
        ts=T0, port="a", dir="-", chan="sys", seq=None, raw=raw))
    zf = bundle(client, sid)
    assert raw not in zf.read("lines.txt").decode()
    lost = json.loads(zf.read("manifest.json"))["lost"]
    assert lost == {"a": {"notices": 1, "first": raw}}


def test_a_bundle_says_when_the_sessions_oldest_lines_are_gone(client) -> None:
    sid = session(client)
    ids = [add(client, f"line {i}") for i in range(4)]
    stopped = client.post("/sessions/stop").json()["session"]
    whole = json.loads(bundle(client, sid).read("manifest.json"))
    client.post("/purge", json={"id_from": 1, "id_to": ids[1]})
    zf = bundle(client, sid)
    cut = json.loads(zf.read("manifest.json"))
    assert whole["trimmed"] is False and cut["trimmed"] is True
    assert cut["trimmed"] == client.get("/sessions").json()["sessions"][-1]["trimmed"]
    assert "line 1" not in zf.read("lines.txt").decode()
    # The session's own span, not what is left of it.
    assert (cut["from_id"], cut["to_id"]) == (stopped["start_id"], stopped["end_id"])


def test_a_bundle_member_can_pass_the_zip32_size(client, monkeypatch) -> None:
    """zipfile refuses a streamed member past 2 GiB unless told to expect it; lowered here."""
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 2000)
    sid = session(client)
    for i in range(100):
        add(client, f"line {i} " + "x" * 40)
    client.post("/sessions/stop")
    assert bundle(client, sid).read("lines.txt").count(b"\n") > 100


DAY = 86400.0


def text_of(client, **params) -> list[str]:
    r = client.get("/lines/export", params=params)
    assert r.status_code == 200, r.text
    return r.text.splitlines()


def test_a_text_export_over_two_days_dates_every_line(client) -> None:
    """A time of day alone does not say which day; within one day the date is noise."""
    for ts, raw in ((T0, "one"), (T0 + 1, "two"), (T0 + DAY, "three")):
        add(client, raw, ts=ts)
    assert text_of(client, chan="event") == [
        f"{render.fmt_local(ts)}  event| {raw}"
        for ts, raw in ((T0, "one"), (T0 + 1, "two"), (T0 + DAY, "three"))]
    assert text_of(client, until_ts=T0 + 2, chan="event") == [
        f"{render.fmt_ts(ts)}  event| {raw}" for ts, raw in ((T0, "one"), (T0 + 1, "two"))]
    # The window decides, not what the filter left: one day's matches still say which day.
    assert text_of(client, match="two") == [f"{render.fmt_local(T0 + 1)}  event| two"]


def test_a_bundles_text_over_two_days_is_dated(client, monkeypatch) -> None:
    # The session's own first and last rows are stamped now, so the day is faked.
    monkeypatch.setattr(server, "same_day", lambda a, b: False)
    on_loop(client, client.app.state.store.start_session("run", ""))
    add(client, "one", ts=T0)
    sid = on_loop(client, client.app.state.store.stop_session())["id"]
    r = client.get(f"/sessions/{sid}/bundle")
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        lines = zf.read("lines.txt").decode().splitlines()
    assert f"{render.fmt_local(T0)}  event| one" in lines, lines


def test_two_streams_sharing_a_name_keep_their_own_unit(client) -> None:
    """Looked up by name alone, a rebroadcast of one stream blanked the other's unit."""
    add(client, "!pd 0 t:f4:C")
    add(client, "!pd 1 t:f4:K")
    for _ in range(2):
        add_plot(client, 1.0, name="t", sid="0")
        add_plot(client, 2.0, name="t", sid="1")
        add(client, "!pd 1 t:f4:K")
    assert [r["unit"] for r in rows_of(client, "/plot/export")] == ["C", "K", "C", "K"]


def test_the_manifest_keeps_the_unit_of_a_channel_a_redefinition_dropped(client) -> None:
    on_loop(client, client.app.state.store.start_session("run", ""))
    add(client, "!pd 0 v:f4:V")
    add_plot(client, 1.0)
    add(client, "!pd 0 w:f4:A")
    add_plot(client, 2.0, name="w")
    sid = on_loop(client, client.app.state.store.stop_session())["id"]
    with zipfile.ZipFile(io.BytesIO(client.get(f"/sessions/{sid}/bundle").content)) as zf:
        (plot,) = json.loads(zf.read("manifest.json"))["plots"]
    assert [(c["name"], c["type"], c["unit"]) for c in plot["channels"]] == [
        ("v", "f4", "V"), ("w", "f4", "A")]


@pytest.mark.parametrize("format", ["long", "wide"])
def test_a_deadband_on_a_channel_outside_the_window_is_refused_without_names(
        client, format) -> None:
    add_plot(client, 1.0)
    add_plot(client, 2.0, name="z", port="b")
    params = {"port": "a", "decode": 1, "changes": 1, "format": format}
    r = client.get("/plot/export", params={**params, "deadband": "z=1"})
    assert r.status_code == 400 and "deadband names no exported channel: z" in r.json()["error"]
    assert client.get("/plot/export", params={**params, "deadband": "v=1"}).status_code == 200


@pytest.mark.parametrize("ts", [1e18, float("inf")])
def test_a_stamp_with_no_local_time_leaves_the_cell_empty(ts) -> None:
    assert render.fmt_local(ts) == ""


def test_the_local_time_does_not_round_up_or_back() -> None:
    assert render.fmt_local(T0 + 0.7499).endswith(".999")
    assert render.fmt_local(T0 + 0.75).endswith(".000")
