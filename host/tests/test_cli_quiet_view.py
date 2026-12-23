"""The quiet view: `--no-data`, `--deadband`, and one command that joins them (SPEC 4)."""

from __future__ import annotations

import json
import re
import time

import httpx
import pytest
import websockets

from mcuscope import cli
from mcuscope.cli_output import LineDecoder
from mcuscope.render import is_data_row
from tests.support import UNREACHABLE, ScriptedWS, Stack, canned, on_loop
from tests.test_cli import run_mcu_canned

PD = "!pd 0 state:u1:=0=IDLE,1=RUN vbus:u1:V imot:u1:A"


def _row(i: int, raw: str, chan: str = "event") -> dict:
    return {"id": i, "ts": 1.0 + i, "port": "b", "dir": "rx", "chan": chan, "seq": None, "raw": raw}


# A run: text, samples whose vbus drifts by one and whose state changes once, a CAN frame.
RUN = [
    _row(1, PD),
    _row(2, "boot ok", "debug"),
    _row(3, "!ps 0 1 00,18,01"),     # vbus 24
    _row(4, "!ps 0 2 00,19,05"),     # +1: within the band
    _row(5, "!can 5 - 100 01"),
    _row(6, "!ps 0 3 00,1A,05"),     # +2 from what was printed, though +1 from the last
    _row(7, "!e notice"),
    _row(8, "!ps 0 4 01,1A,05"),     # RUN
    _row(9, "!p other=1"),
    _row(10, "stopping", "debug"),
]
QUIET = ("--no-data", "--names", "state,vbus", "--changes", "--deadband", "vbus=1")
QUIET_TEXT = ["boot ok", "s0 state=IDLE vbus=24V", "s0 state=IDLE vbus=26V", "!e notice",
              "s0 state=RUN vbus=26V", "stopping"]


def _daemon(asked: list | None = None):
    """The capture above behind /lines, with the filters the CLI sends."""
    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        if request.url.path == "/ports":
            return httpx.Response(200, json={"ports": [{"alias": "b"}], "stored": []})
        if asked is not None:
            asked.append(dict(q))
        rows = RUN
        if q.get("data") == "0":
            rows = [r for r in rows if not is_data_row(r)]
        if q.get("match") == "^!pd ":
            rows = [r for r in rows if r["raw"].startswith("!pd ")]
        if "id_to" in q:
            rows = [r for r in rows if r["id"] <= int(q["id_to"])]
        if "since_id" in q:
            rows = [r for r in rows if r["id"] > int(q["since_id"])]
        if q.get("order") != "asc":
            rows = rows[::-1]
        return httpx.Response(200, json={"lines": rows[: int(q["limit"])], "truncated": False})
    return handler


def _texts(out: str) -> list[str]:
    return [line.split("| ", 1)[1] for line in out.splitlines()]


def _quiet(argv: list[str], monkeypatch, capsys, handler=None):
    return run_mcu_canned(monkeypatch, capsys, handler or _daemon(), *argv)


@pytest.mark.parametrize("command", [["lines"], ["tail", "-n", "50"], ["log", "export"]])
def test_one_command_gives_the_text_and_the_state_changes(monkeypatch, capsys, command) -> None:
    rc, out, err = _quiet([*command, *QUIET], monkeypatch, capsys)
    assert rc == 0, err
    assert _texts(out) == QUIET_TEXT
    assert "warning" not in err


@pytest.mark.parametrize("command", [["lines"], ["tail", "-n", "50"]])
def test_no_data_alone_is_the_daemons_filter(monkeypatch, capsys, command) -> None:
    asked: list = []
    rc, out, err = _quiet([*command, "--no-data"], monkeypatch, capsys, _daemon(asked))
    assert rc == 0, err
    assert _texts(out) == ["boot ok", "!e notice", "stopping"]
    assert [q.get("data") for q in asked if "match" not in q] == ["0"], "samples were fetched"
    asked.clear()
    _quiet([*command], monkeypatch, capsys, _daemon(asked))
    assert "data" not in asked[0], "an older daemon refuses a parameter it does not know"


def test_an_export_streamed_by_the_daemon_carries_the_filter(monkeypatch, capsys) -> None:
    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/lines/export":
            seen.append(request.url.params.get("data"))
            return httpx.Response(200, text="")
        return httpx.Response(200, json={
            "ports": [], "stored": [], "lines": [], "truncated": False})

    for extra in ([], ["--no-data"]):
        _quiet(["log", "export", *extra], monkeypatch, capsys, handler)
    assert seen == [None, "0"]


def test_decode_with_no_data_prints_no_sample_left_raw(monkeypatch, capsys) -> None:
    rc, out, err = _quiet(["lines", "--no-data", "--decode"], monkeypatch, capsys)
    assert rc == 0, err
    assert _texts(out) == ["boot ok", "!e notice", "stopping"]


def test_a_follow_takes_the_same_filters(monkeypatch, capsys) -> None:
    def follow(*argv):
        canned(monkeypatch, lambda request: httpx.Response(200, json={
            "lines": [], "truncated": False, "ports": [{"alias": "b"}], "stored": []}))
        monkeypatch.setattr(websockets, "connect",
                            lambda *a, **kw: ScriptedWS([json.dumps(RUN)]))
        cli.main([*UNREACHABLE, "tail", "-f", "-n", "0", *argv])
        return _texts(capsys.readouterr().out)

    assert follow() == [r["raw"] for r in RUN], "positive control"
    assert follow("--no-data") == ["boot ok", "!e notice", "stopping"]
    assert follow(*QUIET) == QUIET_TEXT
    for decoding in (["--decode"], ["--changes"], ["--changes", "--deadband", "vbus=1"]):
        assert follow("--no-data", *decoding) == ["boot ok", "!e notice", "stopping"], decoding


@pytest.mark.parametrize("spec,says", [
    ("vbus", "deadband needs name=value: vbus"),
    ("=1", "deadband needs name=value: =1"),
    ("vbus=1,vbus=2", "deadband names vbus twice"),
    ("vbus=x", "deadband value is not a number: vbus=x"),
    ("vbus=nan", "deadband value is not a number: vbus=nan"),
    ("vbus=-1", "deadband for vbus must be >= 0"),
])
@pytest.mark.parametrize("command", [["lines"], ["tail"], ["log", "export"]])
def test_a_bad_deadband_is_refused_before_any_read(
    monkeypatch, capsys, command, spec, says,
) -> None:
    asked: list = []
    rc, out, err = _quiet(
        [*command, "--changes", "--deadband", spec], monkeypatch, capsys, _daemon(asked))
    assert rc == 1 and says in err, err
    assert not asked and not out


def test_a_deadband_without_changes_is_refused(monkeypatch, capsys) -> None:
    rc, _, err = _quiet(["lines", "--decode", "--deadband", "vbus=1"], monkeypatch, capsys)
    assert rc == 1 and "deadband requires changes" in err


def test_a_deadband_that_banded_nothing_is_warned_about(monkeypatch, capsys) -> None:
    rc, _, err = _quiet(
        ["lines", "--changes", "--names", "vbus,state",
         "--deadband", "vbus=1,state=1", "--deadband", "imot=1"], monkeypatch, capsys)
    assert rc == 0
    assert "--deadband state,imot: no numeric field of those names was rendered" in err


def test_a_band_is_measured_from_the_last_printed_value() -> None:
    dec = LineDecoder(changes=True, bands={"v": 1.0})
    out = [dec.decode(f"!p {i} v={v}")
           for i, v in enumerate(["10", "11", "9", "11.5", "10.5", "10"])]
    assert out == ["p:v v=10", None, None, "p:v v=11.5", None, "p:v v=10"]


def test_a_field_with_no_band_still_shows_every_change() -> None:
    dec = LineDecoder(changes=True, bands={"v": 5.0})
    assert dec.decode("!p 1 v=1 w=1") is not None
    assert dec.decode("!p 2 v=2 w=1") is None
    assert dec.decode("!p 3 v=2 w=2") == "p:v,w v=2 w=2"


def test_a_follow_pattern_matches_a_coloured_line_as_the_daemon_does(monkeypatch, capsys) -> None:
    import regex

    line = "\x1b[0;31mE (120) wifi: lost\x1b[0m"
    assert cli._follow_match(regex.compile(r"^E \("), line), "the line without its colour codes"
    assert cli._follow_match(regex.compile(r"\[0;31mE"), line), "the line as captured"
    assert not cli._follow_match(regex.compile("^W"), line)


def test_the_quiet_view_against_a_real_daemon(stack: Stack, capsys) -> None:
    store = stack.app.state.store
    mine = [r for r in RUN]
    first = None
    for r in mine:
        got = on_loop(stack, store.add_line(
            ts=time.time(), port="quietcli", dir="rx", chan=r["chan"], seq=None, raw=r["raw"]))
        first = first if first is not None else got["id"]
    rc = cli.main(["--url", stack.base_url, "-p", "quietcli", "lines", "--since-id", str(first - 1),
                   "--limit", "1000", *QUIET])
    out, err = capsys.readouterr()
    assert rc == 0, err
    # The daemon's own rows (session starts and notices) belong to every -p read.
    board = [ln for ln in out.splitlines() if not re.search(r" (sys|marker)\| ", ln)]
    assert _texts("\n".join(board)) == QUIET_TEXT, out


def test_a_definition_stored_while_the_follow_starts_is_learned(monkeypatch, capsys) -> None:
    """Primed before the socket opened, the follow's decoder missed a `!pd` that only the
    snapshot covered, and labelled every later sample with the old names."""
    old, new = "!pd 0 old:u1", "!pd 0 new:u1"
    rows = [_row(1, old), _row(2, "!ps 0 1 01")]

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        if request.url.path == "/ports":
            return httpx.Response(200, json={"ports": [{"alias": "b"}], "stored": []})
        if "match" in q and len(rows) == 2 and connected:
            pytest.fail("the snapshot was not taken first")
        if "match" not in q and connected and len(rows) == 2:
            rows.extend([_row(3, new), _row(4, "!ps 0 2 02")])
        got = [r for r in rows if r["id"] <= int(q.get("id_to", 99))
               and r["id"] > int(q.get("since_id", 0))
               and ("match" not in q or r["raw"].startswith("!pd"))]
        got = got if q.get("order") == "asc" else got[::-1]
        return httpx.Response(200, json={"lines": got[: int(q["limit"])], "truncated": False})

    connected = []

    def connect(url, **kw):
        connected.append(1)
        return ScriptedWS([json.dumps([_row(5, "!ps 0 3 03")])])

    canned(monkeypatch, handler)
    monkeypatch.setattr(websockets, "connect", connect)
    cli.main(["tail", "-f", "--decode", *UNREACHABLE])
    samples = [line for line in capsys.readouterr().out.splitlines() if "s0 " in line]
    assert [s.split("s0 ")[1] for s in samples] == ["old=1", "new=2", "new=3"]
