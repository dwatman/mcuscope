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
                           | {"kind": kind, "baud": hw_check_sim.BAUD, "serial_number": None,
                              "device": board.device, "monitor": True, "ticks": True,
                              "mon": hw_check_sim.VERSION} | facts, board)
        run.patience = 8.0
        run.notice_wait = 3.0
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
    assert (got["status"], got["failed"]) == ("pass", [])


def test_a_board_that_boots_slowly_still_has_its_monitor_found(rehearse):
    assert rehearse("connect", "adapter", "slow-boot")["status"] == "pass"


def test_a_silent_board_without_the_monitor_does_not_pass_as_alive(rehearse):
    got = rehearse("restart", "adapter", "falls-silent", monitor=False)
    assert "the board still sends after the restart" in got["failed"]


class Scripted(hw_check.Ui if (TOOLS / "hw_check.py").exists() else object):
    """Answers by the first text the prompt contains; anything else is a test failure."""

    def __init__(self, answers):
        super().__init__()
        self.answers = answers

    def ask(self, prompt, default=""):
        for part, answer in self.answers.items():
            if part in prompt:
                return answer or default
        raise AssertionError(f"unexpected prompt: {prompt}")


def test_a_real_run_goes_from_the_list_of_ports_to_a_report(tmp_path, monkeypatch, capsys):
    """The path no rehearsal takes: choose the port, connect, resume without asking again."""
    board = hw_check_sim.Board("adapter")
    real = hw_check.Daemon.mcu

    def mcu(self, *args, **kw):
        ran = real(self, *args, **kw)
        if args != ("devices",):
            return ran
        assert ran.code == 0, ran.why       # listed by a daemon that runs
        return hw_check.Ran(0, json.dumps({"devices": [
            {"device": board.device, "by_id": None, "description": "x", "serial_number": None}
        ]}), "")

    monkeypatch.setattr(hw_check.Daemon, "mcu", mcu)
    monkeypatch.setattr(hw_check, "Ui", lambda auto=False: Scripted({
        "safe to reset": "y", "Which number is it": "1", "Baud rate": "", "stay connected": "y",
        "Still right": "y"}))
    try:
        argv = ["--board", "--only", "connect", "--results", str(tmp_path)]
        assert hw_check.main(argv) == 0
        assert hw_check.main(["--resume", "--only", "lock", "--results", str(tmp_path)]) == 0
    finally:
        board.close()
    [folder] = tmp_path.iterdir()
    data = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    assert data["facts"]["mon"] == hw_check_sim.VERSION
    assert {n: r["status"] for n, r in data["results"].items()} == {
        "connect": "pass", "lock": "skip"}
    assert "on Linux: started" in capsys.readouterr().out or sys.platform == "win32"


def test_a_port_chosen_again_is_the_one_that_is_tested(tmp_path):
    """The daemon opens the port saved before; the run is about the one in its facts."""
    old, new = hw_check_sim.Board("adapter"), hw_check_sim.Board("adapter")
    run = hw_check.Run(hw_check.Ui(auto=True), tmp_path / "again",
                       {"what": "board", "rehearsal": True, "kind": "adapter", "baud": 115200,
                        "device": old.device, "monitor": True})
    try:
        run.ready()
        assert run.attach_saved().code == 0
        run.daemon.stop()
        run.facts["device"] = new.device
        run.ready()
        assert run.daemon.board_now()["device"] == new.device
        run.facts["baud"] = 9600
        run.ready()
        assert run.daemon.board_now()["baud"] == 9600
    finally:
        run.daemon.stop()
        old.close()
        new.close()


def test_results_that_cannot_be_written_do_not_end_the_run(tmp_path, monkeypatch, capsys):
    run = hw_check.Run(hw_check.Ui(auto=True), tmp_path, hw_check.base_facts("pc", False))

    def refuse(self, target):
        raise PermissionError(13, "open elsewhere")

    monkeypatch.setattr(Path, "replace", refuse)
    run.save()
    assert "Could not write" in capsys.readouterr().out


def test_a_number_outside_the_list_of_boot_lines_is_asked_again(tmp_path, monkeypatch):
    answers = iter(["99", "1"])
    ui = hw_check.Ui(auto=True)
    monkeypatch.setattr(ui, "ask", lambda prompt, default="": next(answers))
    run = hw_check.Run(ui, tmp_path, {"kind": "adapter"})
    row = {"id": 5, "dir": "rx", "raw": "boot 1.0"}
    monkeypatch.setattr(run.daemon, "lines", lambda *a: [row])
    monkeypatch.setattr(run.daemon, "mcu", lambda *a, **k: hw_check.Ran(0, "{}", ""))
    hw_check.show_boot(run, 1, 9)
    assert (run.bad, run.facts["first_line"]) == ([], "boot 1.0")


def test_a_check_for_another_kind_of_run_is_refused(tmp_path, capsys):
    assert hw_check.main(["--pc", "--only", "lock", "--results", str(tmp_path)]) == 1
    assert "Not a check for this: lock" in capsys.readouterr().out


def test_a_port_that_is_gone_is_not_called_locked(tmp_path, monkeypatch):
    run = hw_check.Run(hw_check.Ui(auto=True), tmp_path, {"device": "no-such-port", "baud": 9600})
    monkeypatch.setattr(run.daemon, "board", dict)
    if sys.platform != "win32":
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
    run.port_is_locked("now")
    assert len(run.bad) == 1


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
    facts = {"what": what, "kind": kind, "system": system, "rehearsal": rehearsal,
             "monitor": True}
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
    assert [x.split(": ", 1)[1].split(",")[0] for x in lines] == [
        "done", "started", "still to do", "done; failed: pc-tests"]


def test_a_finished_run_is_not_undone_by_a_later_short_one():
    full, short = _data("pc", "", "Windows"), _data("pc", "", "Windows", drop=3)
    assert hw_check.coverage([full, short])[3].endswith(": done")


def test_a_run_that_only_skipped_is_not_done():
    assert hw_check.coverage([_data("pc", "", "Windows", status="skip")])[3].endswith(": started")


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
