"""`mcu daemon restart` with a port that did not come back exits 1 (SPEC 4), however it is
printed: the daemon is up, so the exit code is all a script has to go on."""

from __future__ import annotations

import io
import json
import sys

import httpx
import pytest

from mcuscope import cli, cli_output
from tests.support import DEAD, canned

PORT = {"alias": "b", "device": "/dev/x", "serial_number": None, "baud": 9600, "eol": "lf",
        "held": False}


class _Spawned:
    """The new daemon's process, up for good."""

    pid = 4242
    start_id = ""

    def __init__(self, args, **kwargs) -> None:
        _Spawned.start_id = kwargs["env"]["MCUSCOPED_START_ID"]

    def poll(self) -> None:
        return None


class _ReaderGone(io.StringIO):
    """stdout into a pipe whose reader has closed it."""

    def write(self, text: str) -> int:
        raise BrokenPipeError(32, "Broken pipe")


@pytest.fixture
def restart(monkeypatch, tmp_path):
    """Run `mcu daemon restart` over a daemon with one port, which the new one answers
    `attach` for."""
    state = {"running": "old", "attach": httpx.Response(200, json={"port": {}})}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/ports":
            return state["attach"]
        if request.url.path == "/ports":
            return httpx.Response(
                200, json={"ports": [PORT] if state["running"] == "old" else []})
        return httpx.Response(200, json={"devices": []})

    def status_body(s, timeout=2.0, **kwargs):
        if state["running"] == "stopped":
            state["running"] = "new"       # start's look for a daemon already there
            return None
        return {"version": "0", "uptime_s": 0.0, "ports": [], "pid": _Spawned.pid}

    canned(monkeypatch, handler)
    monkeypatch.setattr(cli, "_status_body", status_body)
    monkeypatch.setattr(cli, "_status_or_refusal",
                        lambda s, timeout=2.0, **kwargs: (status_body(s), None, _Spawned.start_id))
    monkeypatch.setattr(cli, "_stop_daemon",
                        lambda s, restarting=False: state.update(running="stopped"))
    monkeypatch.setattr(cli, "_pid_file", lambda s: str(tmp_path / "d.pid"))
    monkeypatch.setattr(cli.subprocess, "Popen", _Spawned)

    def run(*flags: str, attach: httpx.Response | None = None) -> int:
        state["running"] = "old"
        if attach is not None:
            state["attach"] = attach
        return cli.main([*flags, "--url", DEAD, "daemon", "restart"])
    return run


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_a_restart_that_lost_a_port_exits_1(restart, capsys, flags) -> None:
    assert restart(*flags) == 0, "positive control: the port came back"
    capsys.readouterr()
    assert restart(*flags, attach=httpx.Response(400, json={"error": "too many ports"})) == 1
    out, err = capsys.readouterr()
    assert "too many ports" in out
    assert "mcu attach /dev/x --baud 9600 --alias b" in err
    if flags:
        assert json.loads(out)["ok"] is False


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_a_reader_that_left_does_not_hide_the_lost_port(restart, monkeypatch, capsys,
                                                        flags) -> None:
    """`mcu daemon restart | head -0`: the print fails before the command can raise its code."""
    monkeypatch.setattr(sys, "stderr", sys.stderr)   # click swaps both on a closed pipe
    monkeypatch.setattr(sys, "stdout", _ReaderGone())
    assert restart(*flags) == 0, "positive control: a closed pipe alone is no failure"
    monkeypatch.setattr(sys, "stdout", _ReaderGone())
    assert restart(*flags, attach=httpx.Response(400, json={"error": "too many ports"})) == 1


@pytest.mark.parametrize("code", [1, 3])
def test_a_closed_pipe_keeps_the_verdict_already_reached(monkeypatch, code) -> None:
    """A failed verdict piped into a reader that leaves early must not read as success."""
    def judged_then_cut_off(*args, **kwargs):
        cli_output.decided(code)
        raise BrokenPipeError

    monkeypatch.setattr(cli, "_silence_stdout", lambda: None)
    monkeypatch.setattr(cli, "app", judged_then_cut_off)
    assert cli.main(["assert", "--expect", "x"]) == code
