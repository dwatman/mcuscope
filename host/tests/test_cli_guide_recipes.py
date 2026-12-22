"""The recipes `mcu ai-guide` opens with, run as written against the simulator.

The commands are taken from the guide's own text, so a recipe cannot change without its test
running the new form. What the guide calls examples (the ready line, the plot names, a line
id, a time) is replaced by what the simulator has.
"""

from __future__ import annotations

import datetime
import re
import shlex
import time

import httpx
import pytest

from mcuscope import cli
from tests.support import Stack
from tests.test_cli import run_mcu

READY = "vbat="            # the simulator's first line of text, 2 s after it starts
RESET = "target reset?"
# Keyword to the example it stands for, where that is no identifier.
EXAMPLES = {"ready": "app: ready", "id": "N", "start": "14:02:10", "end": "14:02:20"}


def _recipe(number: int) -> list[str]:
    """The commands of one recipe, in order: the guide's lines that are only a command."""
    recipes = cli.AI_GUIDE.split("RECIPES")[1].split("WHAT IT IS")[0]
    body = re.split(r"^  \d\. ", recipes, flags=re.M)[number]
    return re.findall(r"^ {7}mcu (.+)$", body, flags=re.M)


def _run(stack: Stack, command: str, expect_rc: int = 0, **swap: str) -> str:
    """Run a recipe line; each `swap` must be in it, so a reworded guide fails here."""
    argv = shlex.split(command)
    for old, new in swap.items():
        old = EXAMPLES.get(old, old)
        assert any(re.search(rf"\b{re.escape(old)}\b", a) for a in argv), (old, command)
        argv = [re.sub(rf"\b{re.escape(old)}\b", new, a) for a in argv]
    r = run_mcu(stack, *argv)
    assert r.returncode == expect_rc, (argv, r.stdout, r.stderr)
    assert "warning" not in r.stderr, (argv, r.stderr)
    return r.stdout + r.stderr


def _wait(stack: Stack, *args: str) -> None:
    r = run_mcu(stack, "wait", *args, "--timeout", "20000")
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.fixture
def demo(make_stack) -> Stack:
    """The simulator as `mcuscoped --sim` runs it."""
    return make_stack(["--demo"])


def test_the_guide_opens_with_three_recipes() -> None:
    assert cli.AI_GUIDE.split("\n\n")[1].startswith("RECIPES")
    assert [len(_recipe(n)) for n in (1, 2, 3)] == [5, 5, 4]


def test_after_flashing(demo: Stack) -> None:
    release, mark, reconnect, verdict, read = _recipe(1)
    _run(demo, release)
    n = re.fullmatch(r"marker (\d+)\n", _run(demo, mark)).group(1)
    _run(demo, reconnect)          # a new link is a freshly started simulator
    _wait(demo, "--since-id", n, "--match", READY)
    # The ready line is already stored: only --since-id can still see it.
    out = _run(demo, verdict, id=n, ready=READY)
    assert "PASS" in out and READY in out
    out = _run(demo, read, id=n)
    assert READY in out and "!ps" not in out and "!can" not in out
    # The other half: firmware that never says it is ready.
    short = verdict.replace("--timeout 10000", "--timeout 3000")
    assert "FAIL" in _run(demo, short, expect_rc=1, id=n)


def test_it_sometimes_crashes(demo: Stack) -> None:
    start, stop, context, before, verdict = _recipe(2)
    _run(demo, start)
    _wait(demo, "--match", READY)
    demo.stop_sim()                # the board goes away and starts again from tick 0
    assert demo.wait_connected(False)
    demo.restart_sim()
    assert demo.wait_connected(True)
    _wait(demo, "--match", READY)
    _run(demo, stop)

    out = _run(demo, context)
    hits = [line for line in out.splitlines() if line.startswith(">")]
    assert len(hits) == 1 and RESET in hits[0], out
    assert READY in out.split(hits[0])[0] and READY in out.split(hits[0])[1], out
    assert "!ps" not in out and "!can" not in out

    at = datetime.datetime.fromtimestamp(_reset_ts(demo))
    window = {"start": (at - datetime.timedelta(seconds=10)).isoformat(timespec="seconds"),
              "end": (at + datetime.timedelta(seconds=1)).isoformat(timespec="seconds")}
    out = _run(demo, before, vbus="tri", **window)
    assert "state=IDLE" in out and "tri=" in out and RESET in out, out

    assert "FAILED  forbid 'target reset': port board: tick went back" in _run(
        demo, verdict, expect_rc=1)
    # With several boards the guide says to add -p: the reset row is the board's, not the daemon's.
    assert "tick went back" in _run(demo, f"-p board {verdict}", expect_rc=1)
    assert RESET in _run(demo, f"-p board {context}")
    # A soak with no reset passes the same command.
    _run(demo, start)
    time.sleep(0.3)
    _run(demo, stop)
    assert "PASS" in _run(demo, verdict)


def _reset_ts(stack: Stack) -> float:
    rows = httpx.get(f"{stack.base_url}/lines", params={"chan": "sys", "match": "target reset"},
                     timeout=10).json()["lines"]
    return rows[0]["ts"]


def test_a_noisy_board(demo: Stack) -> None:
    text, channels, ids, quiet = _recipe(3)
    _wait(demo, "--match", READY)
    out = _run(demo, text)
    assert READY in out and "!ps" not in out and "!can" not in out
    assert re.search(r"^state +s1 ", _run(demo, channels), flags=re.M)
    assert re.search(r"^id=100 .*period=", _run(demo, ids), flags=re.M)
    out = _run(demo, quiet, vbus="tri")
    assert READY in out and "state=IDLE" in out and "!can" not in out
    # Changes only: 20 samples a second for 2 s came down to a few moves of 1 V.
    samples = [float(v) for v in re.findall(r"tri=(-?[\d.]+)V", out)]
    assert 1 < len(samples) < 40
    assert all(abs(a - b) > 0.99 for a, b in zip(samples, samples[1:], strict=False)), samples


def test_text_is_much_smaller_than_json_for_reading_lines(demo: Stack) -> None:
    """The guide's reason for reading lines as text: about a third of the size."""
    _wait(demo, "--match", READY)
    n = run_mcu(demo, "mark", "end").stdout.split()[1]
    assert int(n) > 100
    text = len(run_mcu(demo, "lines").stdout)
    as_json = len(run_mcu(demo, "--json", "lines").stdout)
    assert 2.5 < as_json / text < 4, (text, as_json)
