// A click on a chart or a lane takes the paused panes to that time (terminal.js showMoment), and
// where that click's x lies in host time (plots.js clickChart, digital.js).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow } from "./dom_stub.mjs";
import { gapRow, nearestRow } from "../../mcuscope/webui/pane.js";
import { hostBetween, onPlainClick } from "../../mcuscope/webui/timewindow.js";
import { FakeEl } from "./dom_stub.mjs";

installDom();
let queries = [];
globalThis.fetch = async (url) => {
  const q = new URL(url, "http://x").searchParams;
  queries.push(q);
  const asc = q.get("order") === "asc", limit = Number(q.get("limit"));
  const lo = Number(q.get("since_id") || 0) + 1, hi = Number(q.get("id_to")), ts = Number(q.get("since_ts") || 0);
  const lines = [];
  for (let i = 0; i <= hi - lo && lines.length < limit; i++) {
    const row = makeRow(asc ? lo + i : hi - i);
    if (row.ts > ts) lines.push(row);
  }
  return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ lines, truncated: false }) };
};
const { state, hooks } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
const P = await import(webuiUrl("plots.js"));

const rows = (from, to) => Array.from({ length: to - from + 1 }, (_, i) => makeRow(from + i));
const tsOf = (id) => makeRow(id).ts;
function paused(over = {}) {
  return makePane({ autoscroll: false, frozenId: 2000, frozenRows: rows(1001, 2000), rows: rows(1001, 2000), ...over });
}

test("nearestRow finds the closest line a pane holds", () => {
  const pane = paused();
  assert.equal(pane.rows[nearestRow(pane, tsOf(1500) + 0.0004, 2000)].id, 1500);
  assert.equal(pane.rows[nearestRow(pane, tsOf(1500) + 0.0006, 2000)].id, 1501);
});

test("nearestRow says no where the loaded lines do not reach", () => {
  const pane = paused();
  assert.equal(nearestRow(pane, tsOf(900), 2000), -1, "older lines are not loaded");
  pane.historyDone = true;
  assert.equal(nearestRow(pane, tsOf(900), 2000), 0, "there are none: the first is the nearest");
  assert.equal(nearestRow(pane, tsOf(2100), 2000), 999, "nothing newer either");
  assert.equal(nearestRow(pane, tsOf(2100), 2100), -1, "lines arrived since the pause");
  assert.equal(nearestRow(paused({ rows: [] }), tsOf(1500), 2000), -1);
});

test("nearestRow says no inside a hole, and on its edges answers", () => {
  const pane = paused({ rows: [...rows(1001, 1100), gapRow(makeRow(1900), 799), ...rows(1900, 2000)] });
  assert.equal(nearestRow(pane, tsOf(1200), 2000), -1);
  assert.equal(nearestRow(pane, tsOf(1800), 2000), -1);
  assert.equal(pane.rows[nearestRow(pane, tsOf(1050), 2000)].id, 1050);
});

test("a click moves the paused panes and leaves a live one following its tail", async () => {
  queries = [];
  const pane = paused(), live = paused({ autoscroll: true });
  T.panes.push(pane, live);
  try {
    await T.showMoment(tsOf(1500));
    assert.equal(pane.markId, 1500);
    assert.equal(live.markId, null);
    assert.equal(live.autoscroll, true);
    assert.equal(queries.length, 0, "the lines were loaded");

    await T.showMoment(tsOf(500));
    assert.equal(pane.markId, 500, "from the capture where they were not");
    assert.ok(pane.seek);
    T.seekBack(pane);
    assert.equal(pane.markId, 1500, "back returns to the view, its mark included");
    T.setAutoscroll(pane, true);
    assert.equal(pane.markId, null);
  } finally { T.panes.length = 0; }
});

test("hostBetween interpolates a tick, and carries on past the only sample", () => {
  assert.equal(hostBetween({ below: [100, 10], above: [200, 12] }, 150), 11);
  assert.equal(hostBetween({ below: [100, 10], above: [100, 10] }, 100), 10);
  assert.equal(hostBetween({ below: [100, 10], above: null }, 1100), 11);
  assert.equal(hostBetween({ below: null, above: [1100, 10] }, 100), 9);
  assert.equal(hostBetween({ below: null, above: null }, 100), null);
});

test("a chart click goes to the host time drawn there, in every time base and past a clock step", () => {
  const got = [];
  hooks.goToMoment = (ts) => got.push(ts);
  let id = 1;
  const p = (ts, tick) => P.plotIngest({ id: id++, ts, port: "p1", chan: "event", raw: `!p ${tick} a=1` });
  p(1000, 5000); p(1002, 7000);
  const [chart] = P.charts.values();
  state.timeMode = "host";
  P.clickChart(chart, 1001.5);
  state.timeMode = "tick";
  P.clickChart(chart, 6000);
  p(900, 8000); p(901, 9000);   // the host clock stepped back 102 s
  state.timeMode = "host";
  P.clickChart(chart, 1002.5);
  assert.deepEqual(got, [1001.5, 1001, 900.5]);
});

test("a drag is not a click", () => {
  const el = new FakeEl("div");
  let n = 0;
  onPlainClick(el, () => { n++; });
  el.emit("mousedown", { clientX: 10 }); el.emit("click", { clientX: 12 });
  assert.equal(n, 1);
  el.emit("mousedown", { clientX: 10 }); el.emit("click", { clientX: 60 });
  assert.equal(n, 1);
});

test("a second click overtakes the page the first is still loading", async () => {
  const pane = paused();
  T.panes.push(pane);
  try {
    const first = T.showMoment(tsOf(500));   // not loaded
    assert.equal(pane.seek.loading, true);
    const second = T.showMoment(tsOf(1500));   // among the rows the first is about to replace
    await Promise.all([first, second]);
    assert.equal(pane.markId, 1500);
    assert.ok(pane.rows.some((r) => r.id === 1500));
  } finally { T.panes.length = 0; }
});
