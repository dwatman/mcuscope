"""`wait --since-id` and `assert --since-id` (SPEC 4)."""

from __future__ import annotations

import time

import pytest

from mcuscope import cli
from tests.support import UNREACHABLE, Stack, on_loop
from tests.test_cli import run_mcu
from tests.test_cli_verdict_outcomes import TIMEOUT, UP, _answer, run_mcu_canned


def test_a_boot_that_was_over_before_the_wait_is_found(stack: Stack) -> None:
    mark = run_mcu(stack, "mark", "flashing").stdout.split()[1]
    on_loop(stack, stack.app.state.store.add_line(
        ts=time.time(), port="board", dir="rx", chan="debug", seq=None, raw="boot finished"))
    out = run_mcu(stack, "wait", "--match", "boot finished", "--since-id", mark)
    assert out.returncode == 0 and "boot finished" in out.stdout, out.stderr
    out = run_mcu(stack, "assert", "--expect", "boot finished", "--since-id", mark)
    assert out.returncode == 0 and "PASS" in out.stdout, out.stderr
    # Positive control: the plain wait starts too late.
    out = run_mcu(stack, "wait", "--match", "boot finished", "--timeout", "100")
    assert out.returncode == 2


@pytest.mark.parametrize("argv", [["wait", "--match", "x"], ["assert", "--expect", "x"]])
def test_since_id_with_send_is_refused_before_the_round_trip(capsys, argv) -> None:
    rc = cli.main([*argv, "--since-id", "5", "--send", "ping", "--timeout", "100", *UNREACHABLE])
    assert rc == 1 and "--since-id does not combine with --send" in capsys.readouterr().err


def test_a_timeout_names_the_line_and_warns_of_trimmed_ones(monkeypatch, capsys) -> None:
    seen: list = []
    rc, _, err = run_mcu_canned(monkeypatch, capsys,
                                _answer({**TIMEOUT, "trimmed": True}, [UP], seen),
                                "wait", "--match", "x", "--since-id", "7")
    assert rc == 2 and seen[0]["since_id"] == 7
    assert "warning: the lines after line 7 were lost to retention or a purge" in err
    assert "timeout: no line after line 7 matched 'x' in 500 ms" in err
