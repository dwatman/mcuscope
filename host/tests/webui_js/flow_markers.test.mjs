// The markers on the charts and the lanes through the ingest path (SPEC 9.2): routing, freeze,
// zoom, clear-all.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };

const { state } = await import(webuiUrl("state.js"));
const { heldMarkers, MARKER_CAP, MARKER_SLACK } = await import(webuiUrl("markers.js"));
const { charts, plotIngest, plotSeed, chartMarkerLines, clearAllCharts, redrawPlots } = await import(webuiUrl("plots.js"));
const { digitalLanes, laneMarkerLines, clearAllDigital, redrawDigital, paintDigitalTag, hideDigitalCursor,
        initDigitalCursorSync } = await import(webuiUrl("digital.js"));
const { pauseAll } = await import(webuiUrl("freeze.js"));

const WIN = { xmin: 1000, xmax: 1010, toPx: (x) => (x - 1000) * 40 };
const texts = (lines) => lines.flatMap((l) => l.marks.map((m) => m.row.raw));
let id = 0;
const event = (ts, raw, port = "p1") => plotIngest({ id: ++id, ts, port, dir: "rx", chan: "event", raw });
const mark = (ts, raw) => plotIngest({ id: ++id, ts, port: "", dir: "-", chan: "marker", raw });
const hex = (n) => n.toString(16).toUpperCase();

// One port, 11 samples a second apart feeding a chart and a bit lane, a marker at 1004.5.
function fixture() {
  pauseAll(false);
  clearAllCharts(); clearAllDigital();
  state.timeMode = "host";
  id = 0;
  event(999, "!pd 0 a:u1 f:u1:/led");
  for (let i = 0; i <= 10; i++) {
    event(1000 + i, `!ps 0 ${hex(5000 + i * 1000)} 01,0${i % 2}`);
    if (i === 4) mark(1004.5, "here");
  }
  return charts.get("p1|s0");
}

test("a marker reaches the chart and the lanes at one place, in both time bases", () => {
  const chart = fixture();
  assert.deepEqual(chartMarkerLines(chart, WIN).map((l) => [l.px, l.est]), [[180, false]]);
  assert.deepEqual(laneMarkerLines("p1", WIN).map((l) => [l.px, l.est]), [[180, false]]);
  state.timeMode = "tick";
  const tick = { xmin: 5000, xmax: 15000, toPx: (x) => (x - 5000) / 25 };
  assert.deepEqual(chartMarkerLines(chart, tick).map((l) => [l.px, l.est]), [[180, true]]);
  assert.deepEqual(laneMarkerLines("p1", tick).map((l) => [l.px, l.est]), [[180, true]]);
});

test("a marker alone builds no chart and moves no edge", () => {
  fixture();
  clearAllCharts(); clearAllDigital();
  mark(1020, "alone");
  assert.equal(charts.size, 0);
  assert.equal(digitalLanes.size, 0);
  assert.deepEqual(heldMarkers().map((r) => r.raw), ["alone"]);
});

test("a new marker repaints a live chart", () => {
  const chart = fixture();
  chart.canvasEl.clientWidth = 400;
  redrawPlots();   // builds
  redrawPlots();   // draws
  assert.equal(chart.dirty, false, "setup: the chart is clean");
  mark(1009.5, "late");
  assert.equal(chart.dirty, true);
});

test("paused surfaces keep their markers while the held list rotates, and resume to the live one", () => {
  const chart = fixture();
  pauseAll(true);
  for (let i = 0; i < MARKER_CAP + MARKER_SLACK + 10; i++) mark(1005, "new");
  assert.ok(!heldMarkers().some((r) => r.raw === "here"), "setup: the marker has rotated out");
  assert.deepEqual(texts(chartMarkerLines(chart, WIN)), ["here"]);
  assert.deepEqual(texts(laneMarkerLines("p1", WIN)), ["here"]);
  pauseAll(false);
  assert.ok(texts(chartMarkerLines(chart, WIN)).includes("new"));
  assert.ok(texts(laneMarkerLines("p1", WIN)).includes("new"));
});

test("a zoomed window draws only the markers in range", () => {
  const chart = fixture();
  mark(1009, "outside");
  assert.deepEqual(texts(chartMarkerLines(chart, { ...WIN, xmin: 1004, xmax: 1005 })), ["here"]);
});

test("clear-all drops the markers", () => {
  fixture();
  clearAllCharts(); clearAllDigital();
  assert.equal(heldMarkers().length, 0);
});

test("a lane redraw strokes the marker on its canvas", () => {
  fixture();
  const lane = digitalLanes.get("p1|led");
  lane.canvas.clientWidth = 400;
  const g = lane.canvas.getContext("2d");
  let dashCalls = 0;
  g.setLineDash = () => { dashCalls += 1; };
  redrawDigital();
  assert.equal(dashCalls, 1);
});

// A built chart whose fake uPlot has a laid-out 400 px plot over 1000..1010 s.
function builtChart() {
  const chart = fixture();
  chart.canvasEl.clientWidth = 400;
  redrawPlots();
  const u = chart.uplot, strokes = [];
  Object.assign(u, {
    over: document.createElement("div"), root: null, scales: { x: { min: 1000, max: 1010 } },
    bbox: { left: 0, top: 0, width: 400, height: 100 }, cursor: { left: -10 },
    valToPos: (x) => (x - 1000) * 40, posToIdx: () => 0,
    ctx: { save() {}, restore() {}, beginPath() {}, moveTo: (x) => strokes.push(x), lineTo() {}, stroke() {},
           fill() {}, setLineDash() {} },
  });
  u.over.clientWidth = 400;
  const fire = (name) => u.opts.hooks[name].forEach((f) => f(u));
  return { chart, u, strokes, fire, tag: () => u.over.children.find((e) => e.className.includes("mk-tag")) };
}

// The pointer at time `x` on a chart, as uPlot publishes it to the lanes; null when it leaves,
// which uPlot sends as a mousemove at -10.
initDigitalCursorSync();
const [lanesSub] = env.syncSubs;
function point(x) {
  if (x === null) lanesSub.pub("mousemove", { posToVal: () => 0 }, -10);
  else lanesSub.pub("mousemove", { posToVal: () => x }, 1);
}

test("uPlot's draw hook strokes the markers", () => {
  const { strokes, fire } = builtChart();
  fire("draw");
  assert.ok(strokes.some((x) => Math.abs(x - 180) <= 1), `strokes at ${strokes}`);
});

test("a chart's hover text shows at the hovered time and outlives a redraw that moves the cursor pixel", () => {
  const { u, fire, tag } = builtChart();
  fire("draw");
  point(1004.5);
  u.cursor.left = 180;
  fire("setCursor");
  assert.equal(tag().hidden, false);
  assert.equal(tag().textContent, "here");
  u.cursor.left = 300;   // what a live redraw leaves: the old pixel, snapped elsewhere
  fire("setCursor");
  assert.equal(tag().hidden, false, "the text went with the next redraw");
  point(null);
  u.cursor.left = -10;
  fire("setCursor");
  assert.equal(tag().hidden, true);
});

test("the lanes' hover text shows near a marker and goes with the cursor", () => {
  fixture();
  for (const l of digitalLanes.values()) l.canvas.clientWidth = 400;
  const tag = document.getElementById("dMarkTag");
  paintDigitalTag(1004.5);
  assert.equal(tag.hidden, false);
  assert.equal(tag.textContent, "here");
  hideDigitalCursor();
  assert.equal(tag.hidden, true);
  paintDigitalTag(1008);
  assert.equal(tag.hidden, true, "no marker there");
});

test("a pause holds a boot marker where it was, though the next sample opens the new clock", () => {
  const chart = fixture();
  state.timeMode = "tick";
  plotIngest({ id: ++id, ts: 1010.2, port: "p1", dir: "rx", chan: "marker", raw: "!m @50 boot" });
  const win = { xmin: 15100, xmax: 15900, toPx: (x) => x };
  pauseAll(true);
  const chartWas = chartMarkerLines(chart, win), lanesWas = laneMarkerLines("p1", win);
  assert.equal(chartWas.length, 1);
  assert.ok(chartWas[0].est && Math.abs(chartWas[0].px - 15200) < 1, "setup: an estimate, 200 ms past the edge");
  event(1010.5, `!ps 0 ${hex(300)} 01,00`);
  assert.deepEqual(chartMarkerLines(chart, win), chartWas);
  assert.deepEqual(laneMarkerLines("p1", win), lanesWas);
});

test("a seeded marker that is the first row after a clock step back draws past it, as it did live", () => {
  fixture();
  clearAllCharts(); clearAllDigital();
  const pt = (line_id, ts) => ({ line_id, ts, tick_ms: line_id * 1000, value: 1 });
  plotSeed([{ channel: { name: "a", port: "p1", sid: null, kind: "analog" },
              points: [pt(1, 1000), pt(2, 1001), pt(3, 1002), pt(5, 943.5)] }], [],
           [{ id: 4, ts: 943, port: "", dir: "-", chan: "marker", raw: "step" }]);
  assert.deepEqual(chartMarkerLines(charts.get("p1|adhoc"), WIN).map((l) => l.px), [80]);
});
