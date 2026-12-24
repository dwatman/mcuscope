"""What `mcu daemon stop` reports about a daemon that did not do as asked."""

from __future__ import annotations

import pytest
import typer

from mcuscope import cli_daemonctl
from mcuscope.cli_client import Settings

S = Settings(url="http://127.0.0.1:1", json_out=False, port=None, token=None)


def test_a_daemon_that_ignores_the_stop_is_not_reported_stopped(monkeypatch, capsys,
                                                                tmp_path) -> None:
    """It no longer answers but still runs, so it still holds the capture and the serial port.
    Its pid record is what a second stop needs."""
    record = tmp_path / "d.pid"
    record.write_text("4242", encoding="utf-8")
    signalled: list[int] = []
    monkeypatch.setattr(cli_daemonctl, "_request_shutdown", lambda s: False)
    monkeypatch.setattr(cli_daemonctl, "_signal_daemon_stop", signalled.append)
    monkeypatch.setattr(cli_daemonctl, "_wait_pid_gone", lambda pid, timeout_s: False)
    monkeypatch.setattr(cli_daemonctl, "_status_body", lambda s, timeout=2.0: None)
    with pytest.raises(typer.Exit) as ei:
        cli_daemonctl._stop_running_daemon(S, {"pid": 4242}, str(record), recorded=4242)
    out, err = capsys.readouterr()
    assert signalled == [4242]
    assert ei.value.exit_code == 1 and "pid 4242 did not exit" in err
    assert "stopped" not in out
    assert record.exists()
