"""A user pattern matches a line as captured or without its colour codes (SPEC 3.4)."""

from __future__ import annotations

import time

import pytest

from mcuscope import cli_output, render
from mcuscope import server as server_mod
from mcuscope import store as store_mod
from mcuscope.store import MatchBudgetExceeded, Store, compile_user_regex
from tests.support import add_row

RED = "\x1b[1;31m<err> bus off\x1b[0m"
CASES = [
    ("^<err>", RED, True),               # hidden by the leading code before
    ("off$", RED, True),
    (r"\x1b\[1;31m", RED, True),         # a pattern that names the escape still matches
    ("31m<err>", RED, True),
    ("^ok$", "\x1b[32mo\x1b[0mk", True),
    ("^<err>", " " + RED, False),
    ("^K", "\x1b[K", False),             # not a colour code: nothing is removed
    ("^plain$", "plain", True),
]


@pytest.mark.parametrize(("pattern", "raw", "hit"), CASES)
async def test_stored_and_live_matching_follow_one_rule(tmp_path, pattern, raw, hit) -> None:
    store = Store(str(tmp_path / "c.db"))
    await store.start()
    try:
        await add_row(store, time.time(), raw)
        rows, _more = await store.query_lines_safe(match=pattern, port="board")
        assert [r["raw"] for r in rows] == ([raw] if hit else [])   # stored text unchanged
    finally:
        await store.stop()
    pat = compile_user_regex(pattern)
    assert server_mod._search_batch(pat, ["other", raw]) == (1 if hit else None)
    assert server_mod._scan_batch([pat], [raw]) == ([(0, 0)] if hit else [])


def test_a_slow_pattern_on_the_stripped_text_is_still_a_budget_error(monkeypatch) -> None:
    # The raw text fails fast (it must start with an `a`); the stripped one backtracks.
    monkeypatch.setattr(server_mod, "MATCH_TIMEOUT_S", 0.05)
    monkeypatch.setattr(store_mod, "MATCH_TIMEOUT_S", 0.05)
    raw = "\x1b[0m" + "a" * 40 + "!"
    with pytest.raises(MatchBudgetExceeded):
        server_mod._search_batch(compile_user_regex("^(a|a)+$"), [raw])
    rx = store_mod._make_regexp()
    with pytest.raises(TimeoutError):
        rx("^(a|a)+$", raw)
    assert rx.timed_out and not rx.window_spent


def test_the_colour_set_is_the_one_the_cli_keeps() -> None:
    assert f"({render.SGR.pattern})" in cli_output._CONTROLS.pattern


def test_a_line_without_colour_is_not_searched_twice() -> None:
    assert render.without_sgr("plain") is None and render.without_sgr("\x1b[2J") is None
    assert render.without_sgr(RED) == "<err> bus off"
