"""Which lines are plot or CAN data (SPEC 3.4 `data`): one rule, written three times.

data_line_cases.json holds the cases; the browser half is webui_js/pane_data_lines.test.mjs."""

from __future__ import annotations

import json
import time
from pathlib import Path

from mcuscope.render import is_data_row
from mcuscope.store import Store

CASES = json.loads((Path(__file__).parent / "data_line_cases.json").read_text("utf-8"))


def test_the_renderer_and_the_cli_read_a_data_line_as_the_fixture_does() -> None:
    for raw, want in CASES["event"].items():
        assert is_data_row({"chan": "event", "raw": raw}) is want, raw
        for chan in CASES["other_channels"]:
            assert not is_data_row({"chan": chan, "raw": raw}), (chan, raw)


async def test_the_query_leaves_out_exactly_the_same_lines(tmp_path) -> None:
    store = Store(str(tmp_path / "data.db"))
    await store.start()
    try:
        for chan in ["event", *CASES["other_channels"]]:
            for raw in CASES["event"]:
                await store.add_line(
                    ts=time.time(), port="b", dir="rx", chan=chan, seq=None, raw=raw)
        every = store.query_lines(limit=1000)[0]
        want = [r for r in every if not is_data_row(r)]
        assert len(want) < len(every), "control: the fixture holds data lines"
        assert store.query_lines(limit=1000, data=False)[0] == want
    finally:
        await store.stop()
