// timewindow.js chartHeight: the open charts share the room the plots column leaves empty.

import test from "node:test";
import assert from "node:assert/strict";
import { chartHeight, CHART_MIN_H as MIN, CHART_MAX_H as MAX } from "../../mcuscope/webui/timewindow.js";

test("spare room is shared equally, up to the cap", () => {
  assert.equal(chartHeight(600, 2 * (MIN + 50), 2, MIN), MIN + 100);
  assert.equal(chartHeight(5000, MIN + 50, 1, MIN), MAX);
});

test("a height it chose is stable: measuring again at that height changes nothing", () => {
  for (const view of [500, 611, 902]) {
    const h = chartHeight(view, 3 * (MIN + 41), 3, MIN);
    assert.equal(chartHeight(view, 3 * (h + 41), 3, h), h, String(view));
    assert.ok(3 * (h + 41) <= Math.max(view, 3 * (MIN + 41)), "never makes the column scroll");
  }
});

test("a full, hidden or empty column keeps the minimum, and one that shrank gives room back", () => {
  assert.equal(chartHeight(300, 4 * (MIN + 50), 4, MIN), MIN);
  assert.equal(chartHeight(0, 500, 2, MIN), MIN);
  assert.equal(chartHeight(800, 0, 0, MIN), MIN);
  assert.equal(chartHeight(400, 2 * (MAX + 50), 2, MAX), MIN);
});
