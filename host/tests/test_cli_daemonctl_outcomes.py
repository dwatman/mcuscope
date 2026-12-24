"""What `mcu daemon stop` reports about a daemon that did not do as asked."""

from __future__ import annotations

import types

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


@pytest.mark.parametrize(("log", "free", "says"), [
    ("", 4096, True), (None, 4096, True), ("", 1 << 30, False),
    ("mcuscoped: bad config\n", 4096, False),
])
def test_a_start_that_failed_on_a_full_disk_says_so(monkeypatch, capsys, tmp_path, log, free,
                                                    says) -> None:
    """The daemon's own words go to a file on that disk, which then stays empty."""
    from mcuscope import store

    err_path = tmp_path / "d.err"
    if log is not None:
        err_path.write_text(log, encoding="utf-8")
    monkeypatch.setattr(store.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=free))
    child = types.SimpleNamespace(poll=lambda: 3, pid=4242)
    with pytest.raises(typer.Exit) as ei:
        cli_daemonctl._abandon_daemon(child, str(tmp_path / "d.pid"), S, 1.0,
                                      str(err_path) if log is not None else None)
    err = capsys.readouterr().err
    assert ei.value.exit_code == 1 and "exited with status 3" in err
    assert (f"the disk that holds {tmp_path} is full: {store.DISK_FULL_ADVICE}" in err) is says, err
