"""What a CLI option puts in the request: a flag that is accepted and not sent changes what
the daemon deletes, judges or drives, and nothing on the screen says so."""

from __future__ import annotations

import json

import httpx
import pytest

from mcuscope import cli
from tests.test_cli import run_mcu_canned
from tests.test_cli_small_refusals import _recorder

NOTHING_TO_DELETE = {"deleted": 0, "id_from": None, "id_to": None}


def _purge(monkeypatch, capsys, *argv: str) -> dict:
    handler, calls = _recorder(NOTHING_TO_DELETE)
    run_mcu_canned(monkeypatch, capsys, handler, "purge", *argv, "--dry-run")
    (call,) = calls
    assert call[:2] == ("POST", "/purge") and call[2]["dry_run"] is True
    return call[2]


def test_purge_before_days_counts_in_days(monkeypatch, capsys) -> None:
    """A cutoff in a smaller unit, or by a client clock that runs ahead of the daemon's,
    deletes the recent capture it was asked to keep."""
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json={"now": 1_000_000.0})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=NOTHING_TO_DELETE)

    rc, _, err = run_mcu_canned(monkeypatch, capsys, handler,
                                "purge", "--before-days", "2", "--dry-run")
    assert rc == 0, err
    assert [body["before_ts"] for body in sent] == [1_000_000.0 - 2 * 86400]


def test_purge_sends_both_ends_of_an_id_range(monkeypatch, capsys) -> None:
    """Without its upper end the range runs to the newest line."""
    body = _purge(monkeypatch, capsys, "--id-from", "5", "--id-to", "9")
    assert (body["id_from"], body["id_to"]) == (5, 9)


@pytest.mark.parametrize("argv", [
    ["--session", "run", "--all"],
    ["--session", "run", "--before-days", "2"],
    ["--before-days", "2", "--id-from", "5"],
    ["--id-to", "9", "--all"],
    [],
], ids=" ".join)
def test_purge_takes_exactly_one_selector(monkeypatch, capsys, argv) -> None:
    """Two selectors would each mean a different set of lines, and one would be ignored."""
    handler, calls = _recorder(NOTHING_TO_DELETE)
    rc, _, err = run_mcu_canned(monkeypatch, capsys, handler, "purge", *argv, "--dry-run")
    assert rc == 1 and "exactly one of" in err
    assert calls == [], "refused before any request"


def test_a_retrospective_assert_sends_its_window(monkeypatch, capsys) -> None:
    """Without it the verdict covers the whole capture, old failures included."""
    handler, calls = _recorder({"status": "pass", "expect": [], "forbid": [],
                                "checked_lines": 1, "elapsed_ms": 1.0})
    rc, _, err = run_mcu_canned(monkeypatch, capsys, handler,
                                "assert", "--forbid", "PANIC", "--last-ms", "1000")
    assert rc == 0, err
    assert calls[-1][1] == "/assert" and calls[-1][2]["last_ms"] == 1000


def test_sysrq_holds_the_break_for_the_length_given(monkeypatch, capsys) -> None:
    handler, calls = _recorder()
    rc, _, err = run_mcu_canned(monkeypatch, capsys, handler, "sysrq", "b", "--ms", "123")
    assert rc == 0, err
    assert [(path, body.get("ms"), body.get("line")) for _, path, body in calls] == [
        ("/break", 123, None), ("/send", None, "b")]


def test_a_wait_outlasts_its_own_timeout_on_the_wire(monkeypatch, capsys) -> None:
    """The HTTP read has to run longer than the wait, or a wait past the default read timeout
    reports a daemon that stopped answering in place of its verdict."""
    seen: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/wait":
            seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={
            "status": "match", "waited_ms": 1.0, "cmd_result": None, "dropped": 0,
            "trimmed": False, "sends": 0, "send_failures": 0, "ports": [],
            "line": {"id": 1, "ts": 1.0, "port": "b", "dir": "rx", "chan": "debug",
                     "seq": None, "raw": "x"}})

    argv = ["wait", "--match", "x", "--timeout", "60000"]
    assert run_mcu_canned(monkeypatch, capsys, handler, *argv)[0] == 0
    assert run_mcu_canned(monkeypatch, capsys, handler, *argv, "--since-id", "3")[0] == 0
    live, stored = seen
    assert live > 60.0
    assert stored > 60.0 + cli.MATCH_BUDGET_S, "the search of the stored lines comes on top"
