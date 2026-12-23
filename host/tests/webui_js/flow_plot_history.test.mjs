// plots.js, digital.js and markers.js with plothistory.js: a window reaching behind what the page
// holds is filled from /plot/history and drawn, exported and cleared as one (SPEC 9.2).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";
import { installExportDaemon } from "./exportdlg_guards.mjs";

const env = installDom();
const seen = installExportDaemon(env);
const exportFetch = globalThis.fetch;

const { state } = await import(webuiUrl("state.js"));
const F = await import(webuiUrl("freeze.js"));
const TW = await import(webuiUrl("timewindow.js"));
const P = await import(webuiUrl("plots.js"));
const D = await import(webuiUrl("digital.js"));
const M = await import(webuiUrl("markers.js"));
const { hooks } = await import(webuiUrl("state.js"));
const { initExportDialog } = await import(webuiUrl("exportdlg.js"));
initExportDialog();
D.initDigitalCursorSync();
hooks.fillMarkers = P.fillPlotMarkers;

// The store: one sample a second, id = its second, v = id, b0 toggling every 50. The page holds
// only ids from `base + 900` on.
let base = 0, asked = [], markers = [];
const T0 = 100000;
const val = (i) => [i, Math.floor(i / 50) % 2];
globalThis.fetch = async (url, opts) => {
  const u = String(url), q = new URLSearchParams(u.split("?")[1]);
  let body;
  if (u.startsWith("/plot/history")) {
    asked.push(q);
    const names = q.get("names").split(",");
    const lo = Math.max(base + 1, Number(q.get("since_id") || 0) + 1, q.has("from_ts") ? Math.ceil(Number(q.get("from_ts")) - T0) : 0);
    const rows = [];
    for (let id = lo; id <= Number(q.get("id_to")); id++) {
      const [v, b] = val(id - base);
      rows.push([id, T0 + id, (id - base) * 1000, names.map((n) => (n === "v" ? v : b))]);
    }
    body = { names, port: q.get("port"), rows, from_id: lo, more: false };
  } else if (u.startsWith("/lines?chan=marker")) {
    body = { lines: markers.filter((m) => m.id > Number(q.get("since_id"))) };
  } else return exportFetch(url, opts);
  return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
};

function feed(i) {
  const id = base + i, hex = (n, w) => n.toString(16).padStart(w, "0");
  state.maxId = id;
  P.plotIngest({ id, ts: T0 + id, port: "p1", chan: "event", raw: `!ps 1 ${hex(i * 1000, 8)} ${hex(i, 4)},${hex(val(i)[1], 2)}` });
}

// A fresh page over 1000 stored samples of which it holds the newest 100.
function open() {
  TW.setZoom(null);
  F.pauseAll(false);
  state.timeMode = "host";
  base = state.maxId + 100;
  P.clearAllCharts();
  D.clearAllDigital();
  asked = []; markers = [];
  P.plotIngest({ id: base, ts: T0 + base, port: "p1", chan: "event", raw: "!pd 1 v:u2 f:u1:/b0" });
  for (let i = 900; i <= 1000; i++) feed(i);
  const chart = P.charts.get("p1|s1"), lane = D.digitalLanes.get("p1|b0");
  chart.canvasEl.clientWidth = 2000;
  return { chart, lane };
}
const settle = async () => { for (let i = 0; i < 8; i++) await tick(); };
async function show(chart, secs) { chart.window = secs; P.redrawPlots(); await settle(); P.redrawPlots(); }

async function exportShown(open) {
  seen.lastUrl = null;
  open();
  env.byId("expModeShown").emit("change");
  env.byId("expGo").emit("click");
  await settle();
  return new URLSearchParams(seen.lastUrl.split("?")[1]);
}

test("a window inside the page's own samples asks for nothing", async () => {
  const { chart } = open();
  await show(chart, 30);
  assert.equal(asked.filter((q) => q.get("names") === "v").length, 0);
});

test("a longer window fills from the store and draws as one trace", async () => {
  const { chart } = open();
  await show(chart, 600);
  const [xs, ys] = P.currentData(chart, 2000);
  assert.equal(ys[0], 400, "the window's first sample");
  assert.equal(ys.at(-1), 1000);
  assert.equal(xs.length, 601);
  assert.ok(xs.every((x, i) => !i || x > xs[i - 1]));
});

test("a chart export over stored samples names the lines it draws", async () => {
  const { chart } = open();
  await show(chart, 600);
  P.setChartPaused(chart, true);
  const q = await exportShown(() => P.exportChart(chart));
  assert.deepEqual([q.get("since_id"), q.get("id_to")], [String(base + 399), String(base + 1000)]);
  assert.equal(q.has("since_ts") || q.has("until_ts"), false, "a time also picks lines from across a clock step");
});

test("a chart zoomed wholly into stored samples exports that stretch", async () => {
  const { chart } = open();
  await show(chart, 600);
  F.pauseAll(true);
  TW.setZoom({ min: T0 + base + 500, max: T0 + base + 510, mode: "host" });
  const q = await exportShown(() => P.exportChart(chart));
  assert.deepEqual([q.get("since_id"), q.get("id_to")], [String(base + 499), String(base + 510)]);
});

test("an ad-hoc chart fills the fast channel over the stretch only the slow one covers", async () => {
  open();
  const at = (i, raw) => { state.maxId = base + i; P.plotIngest({ id: base + i, ts: T0 + base + i, port: "p2", chan: "event", raw }); };
  for (let i = 1001; i < 1900; i += 100) at(i, `!p ${i * 1000} f=1`);   // as a seed leaves them
  for (let i = 1901; i <= 2000; i++) at(i, `!p ${i * 1000} v=${i}`);
  const chart = P.charts.get("p2|adhoc") || [...P.charts.values()].find((c) => c.port === "p2");
  chart.canvasEl.clientWidth = 2000;
  asked = [];
  await show(chart, 600);
  const q = asked.find((a) => a.get("port") === "p2");
  assert.equal(q && q.get("id_to"), String(base + 1900));
  const src = P.currentData(chart, 2000);
  assert.ok(src[1 + chart.names.indexOf("v")].filter((v) => v !== null).length > 550);
});

test("a clear is not filled again with what it cleared", async () => {
  const { chart } = open();
  await show(chart, 600);
  P.clearAllCharts();
  asked = [];
  P.plotIngest({ id: base + 1000, ts: T0 + base + 1000, port: "p1", chan: "event", raw: "!pd 1 v:u2 f:u1:/b0" });
  for (let i = 1001; i <= 1005; i++) feed(i);
  const again = P.charts.get("p1|s1");
  again.canvasEl.clientWidth = 2000;
  await show(again, 600);
  assert.equal(P.currentData(again, 2000)[0].length, 5);
});

test("a lane reads its stored transitions, and holds their value under the cursor", async () => {
  const { lane } = open();
  const near = () => D.laneDrawData(lane, T0 + base + 400);
  const own = near().vs.length;
  D.buildDigitalHead();
  env.byId("digitalHead").querySelector(".plot-win").children.find((b) => b.dataset.secs === "3600").emit("click");
  D.redrawDigital();
  await settle();
  assert.ok(asked.some((q) => q.get("names") === "b0"));
  const d = near();
  assert.ok(d.vs.length > own + 10, `${d.vs.length} vertices`);
  assert.ok(d.vs.every((v, i) => !i || v !== d.vs[i - 1] || v === null), "one vertex per change");
});

test("a lane whose level held into the page's own samples has no vertex where they meet", async () => {
  open();
  P.clearAllCharts();
  D.clearAllDigital();
  base = state.maxId + 100;
  P.plotIngest({ id: base, ts: T0 + base, port: "p1", chan: "event", raw: "!pd 1 v:u2 f:u1:/b0" });
  for (let i = 920; i <= 1000; i++) feed(i);   // b0 changed at 900
  const lane = D.digitalLanes.get("p1|b0");
  D.buildDigitalHead();
  env.byId("digitalHead").querySelector(".plot-win").children.find((b) => b.dataset.secs === "3600").emit("click");
  D.redrawDigital();
  await settle();
  const d = D.laneDrawData(lane, T0 + base + 400);
  assert.ok(d.vs.length > 10);
  assert.ok(d.xs.includes(T0 + base + 900) && !d.xs.includes(T0 + base + 920), String(d.xs.slice(-4)));
});

test("a longer window loads its markers, and a frozen chart takes those before its freeze", async () => {
  const { chart } = open();
  markers = [{ id: base + 450, ts: T0 + base + 450, port: "", dir: "-", chan: "marker", raw: "early" },
             { id: base + 5000, ts: T0 + base + 5000, port: "", dir: "-", chan: "marker", raw: "late" }];
  P.setChartPaused(chart, true);
  await show(chart, 600);
  assert.deepEqual(chart.frozen.markers.map((m) => m.raw), ["early"]);
  assert.deepEqual(M.heldMarkers().map((m) => m.raw), ["early", "late"]);
});

test("a click on stored samples finds the moment under the tick base too", async () => {
  const { chart } = open();
  let went = null;
  const was = hooks.goToMoment;
  hooks.goToMoment = (ts) => { went = ts; };
  state.timeMode = "tick";
  await show(chart, 600);
  P.clickChart(chart, 450500);
  state.timeMode = "host";
  hooks.goToMoment = was;
  assert.equal(went.toFixed(3), (T0 + base + 450.5).toFixed(3));
});
