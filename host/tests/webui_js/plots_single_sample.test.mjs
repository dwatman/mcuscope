// plots.js: a chart holding one sample, and a seeded channel whose type the daemon no longer
// knows.
//  - uPlot pads a lone sample's x range before it asks for one, so the window ended on the padded
//    edge: 2084 for a sample of today, with the point nowhere in it, until a second one came.
//  - /plot/channels answers `type: null` for a name outside the newest !pd. That read as an
//    integer type, so after a reload 3.419 showed as 3.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makeRow } from "./dom_stub.mjs";

installDom();
const { state } = await import(webuiUrl("state.js"));
const P = await import(webuiUrl("plots.js"));

test("the window of a one-sample chart ends on that sample, not on uPlot's padding", () => {
  const ts = 1.8e9;
  P.plotIngest(makeRow(1, { ts, chan: "event", raw: "!p 1000 v=21.5" }));
  const chart = P.charts.get("p1|adhoc");
  chart.canvasEl.clientWidth = 300;
  P.redrawPlots();
  const range = chart.uplot.opts.scales.x.range;
  const [min, max] = range({ data: [[ts]] }, 0, ts * 2);
  assert.equal(max, ts);
  assert.equal(max - min, chart.window);
  assert.deepEqual(range({ data: [[]] }, NaN, NaN), [0, 1], "an empty chart still gets a range");
  state.timeMode = "tick";
  assert.equal(range({ data: [[1000]] }, 0, 2000)[1], 1000);
  state.timeMode = "host";
});

const seed = (name, type, values) => ({
  channel: { name, port: "p1", sid: 3, kind: "analog", type, scale: null, unit: null, labels: null },
  points: values.map((value, i) => ({ line_id: 100 + i, ts: 10 + i, tick_ms: i * 1000, value })),
});

test("a seeded channel of unknown type reads as a float once a sample is one, and stays so", () => {
  P.clearAllCharts();
  P.plotSeed([seed("v", null, [1, 3.419, 4]), seed("n", null, [1, 2, 3]), seed("u", "u2", [1, 2, 3])]);
  const chart = P.charts.get("p1|s3");
  assert.equal(chart.isInt.get("v"), false, "3.419 read as 3 after a reload");
  assert.equal(chart.isInt.get("n"), true);
  assert.equal(chart.isInt.get("u"), true);
});
