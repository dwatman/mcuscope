"""The recipes of `mcu ai-guide`, run as written against the simulator.

The commands are taken from the guide's own text, so a recipe cannot change without its test
running the new form. What the guide calls examples (the ready line, the plot names, a line
id, a time) is replaced by what the simulator has.
"""

from __future__ import annotations

import datetime
import json
import re
import shlex
import time

import httpx
import pytest

from mcuscope.ai_guide import TOPICS
from tests.support import Stack, on_loop
from tests.test_cli import run_mcu

READY = "vbat="            # the simulator's first line of text, 2 s after it starts
RESET = "target reset?"
# Keyword to the example it stands for, where that is no identifier.
EXAMPLES = {"id": "N", "start": "14:02:10", "end": "14:02:20"}


def _recipe(topic: str) -> list[str]:
    """The commands of one page, in order: the guide's lines that are only a command."""
    body = TOPICS[topic]
    return re.findall(r"^ {7}mcu (.+)$", body, flags=re.M)


def _run(stack: Stack, command: str, expect_rc: int = 0, warns: str = "", **swap: str) -> str:
    """Run a recipe line; each `swap` must be in it, so a reworded guide fails here.
    `warns` is text of its one warning, empty when it must give none."""
    argv = shlex.split(command)
    for old, new in swap.items():
        old = EXAMPLES.get(old, old)
        assert any(re.search(rf"\b{re.escape(old)}\b", a) for a in argv), (old, command)
        argv = [re.sub(rf"\b{re.escape(old)}\b", new, a) for a in argv]
    r = run_mcu(stack, *argv)
    assert r.returncode == expect_rc, (argv, r.stdout, r.stderr)
    assert r.stderr.count("warning") == bool(warns) and warns in r.stderr, (argv, r.stderr)
    return r.stdout + r.stderr


def _wait(stack: Stack, *args: str) -> None:
    r = run_mcu(stack, "wait", *args, "--timeout", "20000")
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.fixture
def demo(make_stack) -> Stack:
    """The simulator as `mcuscoped --sim` runs it."""
    return make_stack(["--demo"])


def _say(stack: Stack, text: str) -> None:
    """A line from the board that the simulator does not print itself."""
    on_loop(stack, stack.app.state.store.add_line(
        ts=time.time(), port="board", dir="rx", chan="debug", seq=None, raw=text))


def _restart(stack: Stack) -> None:
    """The board goes away and starts again from tick 0."""
    stack.stop_sim()
    assert stack.wait_connected(False)
    stack.restart_sim()
    assert stack.wait_connected(True)


def _marker(out: str) -> str:
    return re.fullmatch(r"marker (\d+)\n", out).group(1)


def test_after_flashing(demo: Stack) -> None:
    release, reconnect, mark, booted, no_fault, one_boot, ping, read, boots, earlier = \
        _recipe("flash")
    _run(demo, release)
    _run(demo, reconnect)
    n = _marker(_run(demo, mark))
    # Not up yet: the wait ends with the timeout code, not a pass.
    _run(demo, booted.replace("--timeout 10000", "--timeout 200"), expect_rc=2, id=n)
    _say(demo, "app: ready")
    _say(demo, "app: running")
    # The line is already stored: only --since-id can still see it.
    line = json.loads(_run(demo, booted, id=n))["line"]
    assert line["raw"] == "app: ready"
    first = str(line["id"])
    began = time.monotonic()
    assert "PASS" in _run(demo, no_fault, id=n)
    assert time.monotonic() - began >= 5          # it watched, and did not just look back
    assert "PASS" in _run(demo, one_boot, L=first)
    assert "monitor 1" in _run(demo, ping)
    out = _run(demo, read, id=n)
    assert "app: ready" in out and "!ps" not in out and "!can" not in out

    # Both boot searches find the lines, one from the mark and one over the whole capture.
    assert "app: ready" in _run(demo, boots, id=n) and "app: ready" in _run(demo, earlier)

    # The failing side: a second boot, each fault the recipe names, and a board that is gone.
    _say(demo, "app: ready")
    assert "FAILED" in _run(demo, one_boot, expect_rc=1, L=first)
    for fault in ("PANIC at 0x08001234", "HardFault"):
        since = _marker(_run(demo, mark))
        _say(demo, fault)
        assert fault in _run(demo, no_fault, expect_rc=1, id=since)
    demo.stop_sim()
    assert demo.wait_connected(False)
    _run(demo, ping, expect_rc=1)


def test_it_sometimes_crashes(demo: Stack) -> None:
    start, stop, context, ids, frames, before, no_fault, no_reset, ping = _recipe("crash")
    _run(demo, start)
    _wait(demo, "--match", READY)
    _say(demo, "PANIC at 0x08001234")
    _say(demo, "HardFault")
    _restart(demo)
    _wait(demo, "--match", READY)
    _run(demo, stop)

    out = _run(demo, context)
    hits = [line for line in out.splitlines() if line.startswith(">")]
    assert len(hits) == 3 and "PANIC" in hits[0] and "HardFault" in hits[1], out
    assert RESET in hits[2], out
    assert READY in out.split(hits[0])[0] and READY in out.split(hits[2])[1], out
    assert "!ps" not in out and "!can" not in out

    assert re.search(r"^id=100 ", _run(demo, ids), flags=re.M)
    assert "id=100 " in _run(demo, frames, **{"301": "100"})

    at = datetime.datetime.fromtimestamp(_reset_ts(demo))
    window = {"start": (at - datetime.timedelta(seconds=10)).isoformat(timespec="seconds"),
              "end": (at + datetime.timedelta(seconds=1)).isoformat(timespec="seconds")}
    out = _run(demo, before, vbus="tri", **window)
    assert "state=IDLE" in out and "tri=" in out and RESET in out, out
    _assert_only_moves(out)

    # This board's port went with it, as one on its own USB does.
    assert "PANIC" in _run(demo, no_fault, expect_rc=1, warns="port board was disconnected for ")
    assert "FAILED  forbid 'target reset': port board: tick went back" in _run(
        demo, no_reset, expect_rc=1)
    # With several boards the guide says to add -p: the reset row is the board's, not the daemon's.
    assert "tick went back" in _run(demo, f"-p board {no_reset}", expect_rc=1)
    assert RESET in _run(demo, f"-p board {context}")

    # The soak of a fixed board passes the same commands.
    _run(demo, start)
    _wait(demo, "--match", READY)
    _run(demo, stop)
    assert "PASS" in _run(demo, no_fault)
    assert "PASS" in _run(demo, no_reset)
    assert "monitor 1" in _run(demo, ping)
    # A board that said nothing is no pass.
    demo.stop_sim()
    assert demo.wait_connected(False)
    _run(demo, start)
    _run(demo, stop)
    _run(demo, no_fault, expect_rc=1, warns="port board was disconnected for the whole window")
    _run(demo, ping, expect_rc=1)


def _reset_ts(stack: Stack) -> float:
    rows = httpx.get(f"{stack.base_url}/lines", params={"chan": "sys", "match": "target reset"},
                     timeout=10).json()["lines"]
    return rows[0]["ts"]


def _assert_only_moves(out: str) -> None:
    """--changes --deadband vbus=1: no sample within 1 V of the one printed before it."""
    boots = re.split(re.escape(RESET), out)       # a restarted simulator starts its wave again
    for part in boots:
        samples = [float(v) for v in re.findall(r"tri=(-?[\d.]+)V", part)]
        assert all(abs(a - b) > 0.99 for a, b in zip(samples, samples[1:], strict=False)), samples


def test_a_noisy_board(demo: Stack) -> None:
    text, channels, ids, quiet = _recipe("read")
    _wait(demo, "--match", READY)
    out = _run(demo, text)
    assert READY in out and "!ps" not in out and "!can" not in out
    assert re.search(r"^state +s1 ", _run(demo, channels), flags=re.M)
    assert re.search(r"^id=100 .*period=", _run(demo, ids), flags=re.M)
    out = _run(demo, quiet, vbus="tri")
    assert READY in out and "state=IDLE" in out and "!can" not in out
    assert out.count("tri=") > 1
    _assert_only_moves(out)
    # The note the guide says to look for when --limit was too small.
    assert "results truncated" in _run(demo, quiet.replace("5000", "20"), vbus="tri")


def test_text_is_much_smaller_than_json_for_reading_lines(demo: Stack) -> None:
    """The guide's reason for reading lines as text: about a third of the size."""
    _wait(demo, "--match", READY)
    n = run_mcu(demo, "mark", "end").stdout.split()[1]
    assert int(n) > 100
    text = len(run_mcu(demo, "lines").stdout)
    as_json = len(run_mcu(demo, "--json", "lines").stdout)
    assert 2.5 < as_json / text < 4, (text, as_json)
