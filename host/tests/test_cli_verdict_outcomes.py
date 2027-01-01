"""`wait` and `assert` outcomes the daemon reports beyond pass/match: a failed send, a shed
window, a timeout on a port that is down (SPEC 4, rulings OP-9, AGENTUX-4, AGENTUX-7)."""

from __future__ import annotations

import json

import httpx
import pytest

from mcuscope.render import fmt_ts
from tests.support import Stack
from tests.test_cli import run_mcu, run_mcu_canned

LINE = {"id": 7, "ts": 1.0, "port": "b", "dir": "rx", "chan": "event", "seq": None,
        "raw": "BOOT OK"}


def _answer(body: dict, ports: list[dict], seen: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ports":
            return httpx.Response(200, json={"ports": ports, "stored": []})
        if seen is not None:
            seen.append(json.loads(request.content or b"{}"))
        return httpx.Response(200, json=body)
    return handler


TIMEOUT = {"status": "timeout", "line": None, "waited_ms": 500.0, "cmd_result": None,
           "dropped": 0, "sends": 0, "send_failures": 0}
DOWN = {"alias": "b2", "connected": False, "disconnect_reason": "open_failed"}
UP = {"alias": "b", "connected": True}


# -- a wait that timed out on a port that is down says so ------------------------------------


def test_a_wait_timeout_on_a_down_port_names_its_state(monkeypatch, capsys) -> None:
    rc, out, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [UP, DOWN]),
                                  "-p", "b2", "wait", "--match", "x")
    assert rc == 2, err
    assert err.strip().endswith("; port b2 is disconnected (open_failed)"), err


def test_a_wait_timeout_on_a_connected_port_adds_nothing(monkeypatch, capsys) -> None:
    rc, out, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [UP, DOWN]),
                                  "-p", "b", "wait", "--match", "x")
    assert rc == 2 and "timeout: no line matched 'x' on port b in 500 ms" in err
    assert "disconnected" not in err


def test_a_wait_timeout_at_a_prompt_says_no_pattern_can_match_it(monkeypatch, capsys) -> None:
    at_prompt = {**UP, "rx_pending": {"bytes": 14, "text": "router login:"}}
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [at_prompt]),
                                "wait", "--match", "login:")
    assert rc == 2 and err.strip().endswith(
        "; port b holds text with no line ending, which no pattern matches: router login:"), err
    unreadable = {**UP, "rx_pending": {"bytes": 14, "text": None}}
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [unreadable]),
                                "wait", "--match", "login:")
    assert rc == 2 and "line ending" not in err


def test_a_failed_check_names_the_line_and_the_pattern_as_typed(monkeypatch, capsys) -> None:
    line = {"id": 7, "ts": 0.5, "raw": "boot 2.1"}
    body = {"status": "fail", "checked_lines": 1, "elapsed_ms": 1, "expect": [],
            "forbid": [{"pattern": r"2\.1", "matched": True, "line": line}]}
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(body, [UP]),
                                "assert", "--forbid", r"2\.1", "--last-ms", "1000")
    assert rc == 1 and rf"FAILED  forbid '2\.1': boot 2.1 (line 7, {fmt_ts(0.5)})" in err


@pytest.mark.parametrize(("code", "name"), [(1, "badcmd"), (2, "badarg")])
def test_a_command_the_firmware_lacks_gets_a_note(monkeypatch, capsys, code, name) -> None:
    body = {"status": "err", "err_code": code, "err_name": name, "err_detail": ""}
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(body, [UP]), "cmd", "help")
    assert rc == 1 and err.startswith(f"ERR {code} {name}\n")
    assert ("no such command" in err) == (name == "badcmd")


def test_without_p_the_one_attached_port_is_the_one_watched(monkeypatch, capsys) -> None:
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [DOWN]),
                                "wait", "--match", "x")
    assert rc == 2 and "port b2 is disconnected (open_failed)" in err


def test_without_p_several_ports_name_no_single_culprit(monkeypatch, capsys) -> None:
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [DOWN, UP]),
                                "wait", "--match", "x")
    assert rc == 2 and "disconnected" not in err


def test_a_port_whose_state_is_not_reported_gets_no_claim(monkeypatch, capsys) -> None:
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [{"alias": "b"}]),
                                "-p", "b", "wait", "--match", "x")
    assert rc == 2 and err.strip().endswith("in 500 ms"), err


# -- assert: incomplete, --allow-dropped, and where each verdict line goes -------------------


def _verdict(status: str, **extra) -> dict:
    return {"status": status, "reason": None, "expect": [], "forbid": [
        {"pattern": "PANIC", "matched": False, "line": None}],
        "checked_lines": 0 if status == "empty" else 5, "elapsed_ms": 1.0, "dropped": 0,
        **extra}


def test_an_incomplete_verdict_is_exit_1_on_stdout(monkeypatch, capsys) -> None:
    rc, out, err = run_mcu_canned(monkeypatch, capsys,
                                  _answer(_verdict("incomplete", dropped=3), [UP]),
                                  "assert", "--forbid", "PANIC")
    assert rc == 1
    assert "INCOMPLETE  3 lines were shed unjudged" in out and "--allow-dropped" in out
    assert "PASS" not in out and "FAIL " not in out
    assert "3 lines were shed during the window" in err   # the warning stays on stderr


def test_an_incomplete_verdict_in_json_is_exit_1(monkeypatch, capsys) -> None:
    rc, out, _ = run_mcu_canned(monkeypatch, capsys,
                                _answer(_verdict("incomplete", dropped=3), [UP]),
                                "--json", "assert", "--forbid", "PANIC")
    assert rc == 1 and json.loads(out)["status"] == "incomplete"


def test_allow_dropped_is_sent_only_when_given(monkeypatch, capsys) -> None:
    seen: list = []
    handler = _answer(_verdict("pass"), [UP], seen)
    rc, *_ = run_mcu_canned(monkeypatch, capsys, handler,
                            "assert", "--forbid", "PANIC", "--allow-dropped")
    assert rc == 0 and seen[-1]["allow_dropped"] is True
    rc, *_ = run_mcu_canned(monkeypatch, capsys, handler, "assert", "--forbid", "PANIC")
    assert rc == 0 and "allow_dropped" not in seen[-1]


def test_expect_reset_is_sent_only_when_given_and_named_on_a_pass(monkeypatch, capsys) -> None:
    seen: list = []
    down = {"port": "b", "start_ts": 1.0, "end_ts": 2.25, "seconds": 1.25, "expected": True}
    handler = _answer(_verdict("pass", disconnects=[down]), [UP], seen)
    rc, out, _ = run_mcu_canned(monkeypatch, capsys, handler,
                                "assert", "--forbid", "PANIC", "--expect-reset")
    assert rc == 0 and seen[-1]["expect_reset"] is True
    assert "note: port b was disconnected for 1.2 s and came back, as expected" in out, out
    handler = _answer(_verdict("pass", disconnects=[{**down, "expected": False}]), [UP], seen)
    rc, out, _ = run_mcu_canned(monkeypatch, capsys, handler, "assert", "--forbid", "PANIC")
    assert rc == 0 and "expect_reset" not in seen[-1] and "note:" not in out


@pytest.mark.parametrize("status", ["pass", "fail", "empty", "incomplete"])
def test_every_verdict_line_goes_to_stdout(monkeypatch, capsys, status) -> None:
    word = {"pass": "PASS", "fail": "FAIL", "empty": "EMPTY", "incomplete": "INCOMPLETE"}
    _, out, err = run_mcu_canned(monkeypatch, capsys,
                                  _answer(_verdict(status, dropped=1), [UP]),
                                  "assert", "--forbid", "PANIC")
    assert any(line.startswith(word[status] + " ") for line in out.splitlines()), out
    assert not any(line.startswith(word[status] + " ") for line in err.splitlines()), err


# -- against a running daemon -----------------------------------------------------------------


def test_a_refused_send_ends_the_wait_at_once(stack: Stack) -> None:
    r = run_mcu(stack, "--json", "wait", "--send", "bogus", "--match", "zzzz",
                "--timeout", "60000")
    assert r.returncode == 1, r.stderr
    res = json.loads(r.stdout)
    assert res["status"] == "send_failed" and res["cmd_result"]["status"] == "err"
    assert res["waited_ms"] < 60000   # the window was not waited out
    r = run_mcu(stack, "wait", "--send", "bogus", "--match", ".")
    assert r.returncode == 1 and r.stdout == ""   # no "match" line printed as success
    assert "--send 'bogus' failed: ERR 1 badcmd" in r.stderr


def test_a_capture_gap_is_an_incomplete_verdict_naming_it(monkeypatch, capsys) -> None:
    gap = "port b: dropped 1 received line longer than the 4096 byte cap"
    rc, out, err = run_mcu_canned(monkeypatch, capsys,
                                  _answer(_verdict("incomplete", gaps=[gap]), [UP]),
                                  "assert", "--forbid", "PANIC")
    assert rc == 1
    assert "INCOMPLETE  the capture has a gap in the window" in out, out
    assert "None lines" not in out and "0 lines" not in out
    assert gap in err


def test_a_capture_gap_is_named_beside_a_verdict_it_did_not_change(monkeypatch, capsys) -> None:
    rc, out, err = run_mcu_canned(monkeypatch, capsys,
                                  _answer(_verdict("pass", gaps=["session x lost lines"]), [UP]),
                                  "assert", "--forbid", "PANIC", "--allow-dropped")
    assert rc == 0 and "PASS" in out and "session x lost lines" in err


# -- a match that was already there before the window ----------------------------------------

EARLIER = {**LINE, "id": 3, "raw": "BOOT OK (old)"}


def test_a_stale_wait_exits_1_and_shows_the_earlier_line(monkeypatch, capsys) -> None:
    seen: list = []
    body = {**TIMEOUT, "status": "stale", "line": LINE, "before": EARLIER}
    rc, out, err = run_mcu_canned(monkeypatch, capsys, _answer(body, [UP], seen),
                                  "wait", "--match", "BOOT", "--fresh-ms", "2000")
    assert (rc, out) == (1, "") and seen[0]["fresh_ms"] == 2000
    assert "proves nothing" in err and "BOOT OK (old)" in err, err


def test_a_stale_assert_exits_1_and_names_the_expectation(monkeypatch, capsys) -> None:
    seen: list = []
    body = {"status": "stale", "reason": "r", "forbid": [], "checked_lines": 1,
            "elapsed_ms": 3.0, "dropped": 0, "gaps": [], "disconnects": [], "resets": 0,
            "cmd_result": None, "expect": [
                {"pattern": "BOOT", "matched": True, "line": LINE, "before": EARLIER}]}
    rc, out, err = run_mcu_canned(monkeypatch, capsys, _answer(body, [UP], seen), "assert",
                                  "--expect", "BOOT", "--timeout", "500", "--fresh-ms", "2000")
    assert rc == 1 and seen[0]["fresh_ms"] == 2000
    assert out.startswith("STALE"), out
    assert "STALE   expect 'BOOT'" in err and "BOOT OK (old) (line 3," in err, err


@pytest.mark.parametrize("args", [
    ("wait", "--match", "x", "--since-id", "1"),
    ("assert", "--expect", "x", "--timeout", "9", "--since-id", "1"),
    ("assert", "--expect", "x"),
    ("assert", "--forbid", "x", "--timeout", "9"),
])
def test_fresh_ms_is_refused_where_it_means_nothing(monkeypatch, capsys, args) -> None:
    seen: list = []
    rc, _, err = run_mcu_canned(monkeypatch, capsys, _answer(TIMEOUT, [UP], seen),
                                *args, "--fresh-ms", "100")
    assert rc == 1 and "--fresh-ms" in err and not seen, err
