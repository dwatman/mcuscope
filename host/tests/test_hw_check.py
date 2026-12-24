"""tools/hw_check.py, the guided hardware test, against its simulated board.

A check that cannot fail proves nothing about a board, so each fault the simulated board can
have is shown to fail the check made for it. What needs a real serial port or a person is
skipped by the script itself.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"
pytestmark = pytest.mark.skipif(not (TOOLS / "hw_check.py").exists(),
                                reason="tools/ is not in this tree (sdist)")
if (TOOLS / "hw_check.py").exists():
    import hw_check  # found through conftest's tools/ path entry
    import hw_check_sim


@pytest.fixture
def rehearse(tmp_path):
    """Runs one check against a simulated board: rehearse(name, kind, *faults) -> its result."""
    opened = []

    def go(name: str, kind: str, *faults: str, **facts) -> dict:
        board = hw_check_sim.Board(kind, faults)
        run = hw_check.Run(hw_check.Ui(auto=True), tmp_path / "run",
                           hw_check.base_facts("board", True)
                           | {"kind": kind, "baud": 115200, "serial_number": None,
                              "device": board.device, "monitor": True, "ticks": True,
                              "mon": hw_check_sim.VERSION} | facts, board)
        run.patience = 8.0
        run.notice_wait = 6.0
        opened.append((run, board))
        run.one(next(c for c in hw_check.BOARD_CHECKS if c.name == name))
        return run.results[name]

    yield go
    for run, board in opened:
        run.daemon.stop()
        board.close()


@pytest.mark.parametrize(("name", "kind"), [
    ("connect", "adapter"), ("restart", "adapter"), ("kill", "adapter"),
    ("locked-stop", "adapter"), ("txdrop", "adapter"), ("reset", "adapter"),
    ("native-reset", "native"), ("unplug", "native"),
])
def test_a_check_passes_on_a_good_board(rehearse, name, kind):
    got = rehearse(name, kind)
    assert (got["status"], got["failed"]) == ("pass", [])


@pytest.mark.parametrize(("name", "kind", "fault", "said"), [
    ("txdrop", "adapter", "silent-drop", "announced every lost line"),
    ("txdrop", "adapter", "deaf-after-burst", "still answers after the burst"),
    ("reset", "adapter", "no-first-line", "first boot line"),
    ("native-reset", "native", "stays-away", "not seen"),
])
def test_a_check_fails_on_a_board_with_that_fault(rehearse, name, kind, fault, said):
    got = rehearse(name, kind, fault)
    assert got["status"] == "fail"
    assert said in " ".join(got["failed"])


def test_a_board_that_sends_no_ticks_is_still_checked_for_a_reset(rehearse):
    got = rehearse("reset", "adapter", "no-ticks", ticks=False)
    # Without ticks only the user can say when it was, and nobody pressed anything here.
    assert not [x for x in got["failed"] if "first boot line" not in x]


@pytest.mark.parametrize("name", ["pc-second", "pc-export"])
def test_a_check_of_the_computer_passes(tmp_path, name):
    run = hw_check.Run(hw_check.Ui(auto=True), tmp_path, hw_check.base_facts("pc", False))
    try:
        run.one(next(c for c in hw_check.PC_CHECKS if c.name == name))
    finally:
        run.daemon.stop()
    assert (run.results[name]["status"], run.results[name]["failed"]) == ("pass", [])


def test_memory_is_read_on_this_system():
    assert 5 < hw_check.memory_mb(os.getpid()) < 5000


def test_the_script_runs_from_its_command_line(tmp_path, capsys):
    argv = ["--rehearse", "adapter", "--auto", "--only", "lock", "--results", str(tmp_path)]
    assert hw_check.main(argv) == 0
    [folder] = tmp_path.iterdir()
    data = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    # connect always runs first: the others go by what it finds.
    assert {n: r["status"] for n, r in data["results"].items()} == {
        "connect": "pass", "lock": "skip"}
    assert "| lock: Only one program has the port | skip |" in (
        folder / "report.md").read_text(encoding="utf-8")
    assert "1 passed, 0 failed, 1 skipped" in capsys.readouterr().out


def _data(what, kind, system, status="pass", rehearsal=False, drop=0):
    facts = {"what": what, "kind": kind, "system": system, "rehearsal": rehearsal}
    names = [c.name for c in hw_check.checks_for(facts)]
    return Path(), {"facts": facts, "results": {
        n: {"status": status} for n in names[:len(names) - drop]}}


def test_the_round_says_what_is_still_owed():
    lines = hw_check.coverage([
        _data("board", "adapter", "Linux"),
        _data("board", "adapter", "Windows", drop=1),
        _data("board", "native", "Linux", rehearsal=True),
        _data("pc", "", "Windows", status="fail"),
    ])
    assert [x.rsplit(": ", 1)[1] for x in lines] == [
        "done", "started", "still to do", f"done, {len(hw_check.PC_CHECKS)} failed"]


def test_an_unknown_check_is_refused(capsys):
    with pytest.raises(SystemExit):
        hw_check.main(["--pc", "--only", "lokc"])
    assert "no such check: lokc" in capsys.readouterr().err


def test_the_documents_name_every_check():
    text = (TOOLS.parent / "docs" / "HARDWARE_CHECK.md").read_text(encoding="utf-8")
    for check in hw_check.BOARD_CHECKS + hw_check.PC_CHECKS:
        assert f"`{check.name}`" in text


def test_the_rehearsal_board_runs_the_shipped_monitor_version():
    assert hw_check.shipped_monitor() == hw_check_sim.VERSION


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX terminal stands in for the port")
def test_a_port_another_program_can_open_is_not_called_locked(tmp_path, monkeypatch):
    import tty

    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        run = hw_check.Run(hw_check.Ui(auto=True), tmp_path,
                           {"device": os.ttyname(slave), "baud": 115200})
        monkeypatch.setattr(run.daemon, "board", dict)
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        run.port_is_free("now")
        assert run.bad == []
        run.port_is_locked("now")
        assert len(run.bad) == 1
    finally:
        os.close(slave)
        os.close(master)
