"""`mcu status`, `mcu devices` and `mcu plot channels` output (SPEC 4)."""

from __future__ import annotations

import json

import pytest

from mcuscope import cli
from mcuscope.cli_output import fmt_size
from tests.support import STATUS, UNREACHABLE, recorder

# -- improvement 6: trimmed lines in `mcu status` --------------------------------------


def test_status_reports_trimmed_lines_when_there_are_some(monkeypatch, capsys) -> None:
    recorder(monkeypatch, status={**STATUS, "lines_trimmed": 796693})
    assert cli.main(["status", *UNREACHABLE]) == 0
    assert "trimmed=796693" in capsys.readouterr().out


@pytest.mark.parametrize("body", [{"lines_trimmed": 0}, {}])
def test_status_stays_quiet_about_trimming_when_there_is_none(monkeypatch, capsys,
                                                              body) -> None:
    """Quiet when zero, and `.get` for a daemon too old to send the counter."""
    recorder(monkeypatch, status={**STATUS, **body})
    assert cli.main(["status", *UNREACHABLE]) == 0
    assert "trimmed" not in capsys.readouterr().out


# -- improvement 8: plot channel values ------------------------------------------------


CHANNELS = {"channels": [
    {"name": "vbat", "sid": 0, "type": "f4", "unit": "V", "last_value": 0.14090123772621155,
     "last_ts": None, "count": 3},
    {"name": "lane", "sid": 0, "type": "u1", "unit": None, "last_value": 1.0,
     "last_ts": None, "count": 3},
]}


def test_plot_channels_renders_the_last_value_readably(monkeypatch, capsys) -> None:
    recorder(monkeypatch, status={**STATUS, "now": 2.0}, plot_channels=CHANNELS)
    assert cli.main(["plot", "channels", *UNREACHABLE]) == 0
    out = capsys.readouterr().out
    assert "last=0.140901 V" in out, out
    assert "last=1 " in out, out
    assert "0.14090123772621155" not in out


def test_plot_channels_json_keeps_the_full_precision(monkeypatch, capsys) -> None:
    """The fix belongs on the text side of the --json branch, not before it."""
    recorder(monkeypatch, plot_channels=CHANNELS)
    assert cli.main(["--json", "plot", "channels", *UNREACHABLE]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["channels"][0]["last_value"] == 0.14090123772621155


# -- improvement 13: `mcu devices` columns ---------------------------------------------


def test_devices_labels_its_columns(monkeypatch, capsys) -> None:
    recorder(monkeypatch, devices={"devices": [
        {"device": "/dev/ttyACM0", "description": "STLINK-V3", "vid_pid": "0483:374f",
         "serial_number": "0672FF3"},
    ]})
    assert cli.main(["devices", *UNREACHABLE]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].split() == ["device", "description", "vid:pid", "serial"], out
    assert "0672FF3" in out


def test_devices_with_none_attached_prints_only_its_message(monkeypatch, capsys) -> None:
    """A header over "no serial devices found" reads as a table that failed to load."""
    recorder(monkeypatch, devices={"devices": []})
    assert cli.main(["devices", *UNREACHABLE]) == 0
    assert capsys.readouterr().out == "no serial devices found\n"


# -- where the UI is, how big the capture is, and what is wrong with either -----------------


def _status(monkeypatch, capsys, **body) -> str:
    recorder(monkeypatch, status={**STATUS, **body})
    assert cli.main(["status", *UNREACHABLE]) == 0
    return capsys.readouterr().out


def test_status_names_the_web_ui(monkeypatch, capsys) -> None:
    assert f"web UI: {UNREACHABLE[1]}/ui/" in _status(monkeypatch, capsys)


@pytest.mark.parametrize(("body", "shown"), [
    ({"db_size_bytes": 5 * 2**20, "db_max_bytes": 0, "db_content_bytes": 1}, "(5.0 MB)"),
    # The cap is measured against the content, not the file beside it.
    ({"db_size_bytes": 24 * 2**20, "db_max_bytes": 2**21, "db_content_bytes": 2**20},
     "(24 MB; 1.0 MB of the 2.0 MB cap used)"),
])
def test_status_shows_the_capture_size(monkeypatch, capsys, body, shown) -> None:
    assert shown in _status(monkeypatch, capsys, **body).splitlines()[0]


def test_status_shows_config_warnings(monkeypatch, capsys) -> None:
    out = _status(monkeypatch, capsys, config_warnings=["config: max_db_bytes too small", "b\nc"])
    assert "  config warning: max_db_bytes too small\n" in out
    assert "  config warning: b\\x0ac\n" in out, "one warning is one line"


def test_status_says_lines_were_not_saved(monkeypatch, capsys) -> None:
    assert "LINES NOT SAVED: write_errors=7" in _status(monkeypatch, capsys, write_errors=7)
    assert "NOT SAVED" not in _status(monkeypatch, capsys, write_errors=0)
    # The daemon's own reason, once it gives one; an older daemon does not.
    assert "check for a full disk" in _status(monkeypatch, capsys, write_errors=7)
    out = _status(monkeypatch, capsys, write_errors=7,
                  write_error_detail="commit failed: disk I/O error")
    assert "the last: commit failed: disk I/O error" in out and "full disk" not in out


@pytest.mark.parametrize("command", ["status", "ports"])
def test_undecodable_lines_show_per_port(monkeypatch, capsys, command) -> None:
    port = {"alias": "b", "device": "d", "baud": 1, "connected": True, "lines_rx": 1,
            "lines_tx": 0, "plot_undecodable": 4, "can_undecodable": 6}
    recorder(monkeypatch, status={**STATUS, "ports": [port]}, ports={"ports": [port]})
    assert cli.main([command, *UNREACHABLE]) == 0
    out = capsys.readouterr().out
    assert "plot_undecodable=4" in out and "can_undecodable=6" in out


@pytest.mark.parametrize(("n", "text"), [
    (0, "0 B"), (1023, "1023 B"), (1536, "1.5 kB"), (31 * 2**20, "31 MB"), (2**41, "2.0 TB"),
])
def test_sizes_read_as_in_the_web_ui(n, text) -> None:
    assert fmt_size(n) == text
