// plots.js applyHoverCursor: the shared cursor at a time a chart holds no sample for (SPEC 9.2).
// The nearest sample was taken at any distance, so a terminal line from before a chart's data put
// the cursor on the first sample, labelled with that sample's time.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, lineCell, makeRow } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };
await import(webuiUrl("state.js"));
const P = await import(webuiUrl("plots.js"));
const D = await import(webuiUrl("digital.js"));

let id = 0;
// A chart holding 1020..1030 s in a 1000..1030 window, 10 px a second.
function chartAt() {
  P.paneMouseLeave();
  P.clearAllCharts();
  for (let i = 0; i <= 10; i++) P.plotIngest(makeRow(++id, { ts: 1020 + i, chan: "event", raw: `!p ${i} v=${i}` }));
  const chart = P.charts.values().next().value;
  chart.canvasEl.clientWidth = 300;
  P.redrawPlots();
  const u = chart.uplot, set = [];
  Object.assign(u, { over: document.createElement("div"), root: null, cursor: { left: -10 },
    scales: { x: { min: 1000, max: 1030 } }, valToPos: (x) => (x - 1000) * 10,
    posToVal: (p) => 1000 + p / 10, posToIdx: () => 0,
    setCursor: (c) => { u.cursor = c; set.push(c.left); } });
  return () => set.at(-1);
}

function hoverLine(ts) {
  env.document.elementFromPoint = () => lineCell(makeRow(++id, { ts }));
  P.paneMouseMove({ clientX: Math.random(), clientY: 5 });
  env.runFrames();
}

test("a terminal line older than the chart's data draws no cursor on it", () => {
  const left = chartAt();
  hoverLine(1005);
  assert.equal(left(), -10);
  hoverLine(1024.2);
  assert.equal(left(), 240, "inside the data it snaps to the nearest sample");
  P.paneMouseLeave();
});

test("a pointer over a panel at such a time keeps its own place through a redraw", () => {
  const left = chartAt();
  D.initDigitalCursorSync();
  env.syncSubs.at(-1).pub("mousemove", { posToVal: () => 1005 }, 50);
  P.applyHoverCursor();   // as the redraw loop does
  assert.equal(left(), 50, "it jumped to the first sample, or vanished under a resting pointer");
  env.syncSubs.at(-1).pub("mousemove", { posToVal: () => 0 }, -10);
});
