"""`mcu can ids`: one line per CAN id (SPEC 4)."""

from __future__ import annotations

import json

from mcuscope import cli
from mcuscope.render import fmt_ts
from tests.support import STATUS, UNREACHABLE, recorder

# The daemon's clock, years from this machine's: an age is measured by it (SPEC 3.4 `now`).
NOW = 1_700_000_000.0


def _row(can_id: int, **over) -> dict:
    return {"port": "a", "bus": 1, "can_id": can_id, "ext": False, "count": 5, "period_ms": 100.0,
            "last_id": 9, "last_ts": NOW - 90, "rtr": False, "dlc": 2, "data_hex": "BEEF",
            **over}


def _run(monkeypatch, capsys, body: dict, *argv: str):
    seen = recorder(monkeypatch, status={**STATUS, "now": NOW}, can_ids=body,
                    ports={"ports": [], "stored": ["a"]})
    rc = cli.main(["can", "ids", *argv, *UNREACHABLE])
    out = capsys.readouterr()
    assert rc == 0, out.err
    return [r for r in seen if r.url.path == "/can/ids"], out


def test_each_id_prints_its_count_period_age_and_data(monkeypatch, capsys) -> None:
    rows = [_row(0x7F0, period_ms=40000.0), _row(0x18FF0100, ext=True, bus=2, period_ms=None),
            _row(0x100, rtr=True, period_ms=2.5)]
    _, out = _run(monkeypatch, capsys, {"ids": rows, "truncated": False})
    lines = [line.split(" last=")[0] for line in out.out.splitlines()]
    assert lines == ["id=100 - n=5 period=2.5ms", "id=7F0 - n=5 period=40.0s",
                     "bus=2 id=18FF0100 x n=5 period=-"], "sorted by bus then id"
    assert out.out.splitlines()[0].endswith("age=1m dlc=2 data=remote")
    assert out.out.splitlines()[1].endswith("age=1m dlc=2 data=BEEF")
    assert "[a]" not in out.out and out.err == ""


def test_gap_ms_prints_the_longest_gap_and_the_count(monkeypatch, capsys) -> None:
    at = NOW - 60
    rows = [_row(0x100, max_gap_ms=1234567, max_gap_ts=at, gaps_over=9),
            _row(0x200, max_gap_ms=None, max_gap_ts=None, gaps_over=0)]
    seen, out = _run(monkeypatch, capsys, {"ids": rows, "truncated": False}, "--gap-ms", "150")
    assert seen[0].url.params["gap_ms"] == "150"
    first, second = out.out.splitlines()
    assert first.endswith(f"data=BEEF gap=1234567ms at {fmt_ts(at)} over=9")
    assert second.endswith("data=BEEF gap=- over=0")


def test_two_boards_are_named(monkeypatch, capsys) -> None:
    body = {"ids": [_row(0x100, port="b"), _row(0x100)], "truncated": False}
    _, out = _run(monkeypatch, capsys, body)
    assert [line.split()[0] for line in out.out.splitlines()] == ["[a]", "[b]"]


def test_the_window_options_reach_the_daemon(monkeypatch, capsys) -> None:
    seen, out = _run(monkeypatch, capsys, {"ids": [], "truncated": False},
                     "--bus", "2", "--last-ms", "5000", "--session", "run", "--from", "00:01")
    q = dict(seen[0].url.params)
    assert (q["bus"], q["last_ms"], q["session"]) == ("2", "5000", "run") and "since_ts" in q
    assert "no CAN frames in this window" in out.out


def test_a_cut_list_says_so_on_stderr(monkeypatch, capsys) -> None:
    _, out = _run(monkeypatch, capsys, {"ids": [_row(1)], "truncated": True})
    assert "1 ids listed" in out.err and "listed" not in out.out


def test_json_is_the_daemons_answer(monkeypatch, capsys) -> None:
    body = {"ids": [_row(0x100)], "truncated": False}
    recorder(monkeypatch, can_ids=body)
    assert cli.main(["--json", "can", "ids", *UNREACHABLE]) == 0
    assert json.loads(capsys.readouterr().out) == body
