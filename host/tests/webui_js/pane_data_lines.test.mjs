// The browser half of tests/data_line_cases.json (the Python half is
// tests/test_render_data_lines.py): the DATA chip hides exactly the lines the daemon's `data=0`
// leaves out, or a pane and the page it loads from the capture disagree.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { isDataRow, emptyPaneText, hiddenDataText } from "../../mcuscope/webui/pane.js";

const cases = JSON.parse(readFileSync(new URL("../data_line_cases.json", import.meta.url), "utf8"));

test("a data line is an event line with a plot or CAN token first", () => {
  for (const [raw, want] of Object.entries(cases.event)) {
    assert.equal(isDataRow({ chan: "event", raw }), want, raw);
    for (const chan of cases.other_channels) assert.equal(isDataRow({ chan, raw }), false, chan + " " + raw);
  }
});

test("a pane whose every line is hidden data says so, and how to see it", () => {
  const base = { total: 9, scoped: 0, cleared: false, ports: 1, port: "all", channels: 6, regex: false };
  assert.equal(emptyPaneText({ ...base, hidden: 9 }).text, "9 data lines hidden: tick data above to show them");
  assert.ok(emptyPaneText({ ...base, hidden: 99999 }).text.length <= 56, "one line in a narrow pane");
  assert.equal(hiddenDataText(1), "1 data line hidden");
  assert.equal(emptyPaneText({ ...base, scoped: 3, regex: true, hidden: 6 }).text,
    "No match; 6 data lines not searched: tick data above", "a !can pattern finds nothing until DATA is on");
  assert.ok(emptyPaneText({ ...base, scoped: 3, regex: true, hidden: 99999 }).text.length <= 56);
  assert.equal(emptyPaneText({ ...base, scoped: 3, regex: true }).text, "None of the 3 loaded lines match");
  assert.match(emptyPaneText({ ...base, channels: 0, hidden: 0 }).text, /^No channels ticked/);
});
