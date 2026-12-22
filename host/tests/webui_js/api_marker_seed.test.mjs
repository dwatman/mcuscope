// api.js: a page load fetches the stored markers over the window it seeds the charts with
// (SPEC 9.2), once each beside the backfill's copies, and never onto cleared charts.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
const marker = (id, ts, raw) => ({ id, ts, port: "", dir: "-", chan: "marker", raw });
const BACKFILL = [
  { id: 30, ts: 1003, port: "p1", dir: "rx", chan: "event", raw: "!p 3000 a=3" },
  marker(25, 1002.5, "recent"),
];
const STORED = [marker(25, 1002.5, "recent"), marker(12, 1000.5, "older")];
const POINTS = [{ line_id: 10, ts: 1000, tick_ms: 0, value: 1 }, { line_id: 20, ts: 1002, tick_ms: 2000, value: 2 }];

const seen = [];
let onMarkers = null;   // runs while the marker request is out
let failMarkers = false;
globalThis.fetch = async (url) => {
  const u = String(url);
  seen.push(u);
  let body;
  if (u.startsWith("/plot/channels")) {
    body = { channels: [{ name: "a", port: "p1", sid: null, kind: "analog", last_ts: 1002, count: 2 }] };
  } else if (u.startsWith("/plot/series")) body = { points: POINTS };
  else if (u.includes("chan=marker")) {
    if (onMarkers) onMarkers();
    if (failMarkers) throw new Error("no markers");
    body = { lines: STORED };
  } else body = { lines: u.includes("match=") ? [] : BACKFILL };
  return { ok: true, status: 200, json: async () => body };
};

const { state, buffer } = await import(webuiUrl("state.js"));
const { charts, clearAllCharts } = await import(webuiUrl("plots.js"));
const { clearAllDigital } = await import(webuiUrl("digital.js"));
const { heldMarkers } = await import(webuiUrl("markers.js"));
const { connectWs } = await import(webuiUrl("api.js"));

async function load({ during = null, fail = false } = {}) {
  state.maxId = 0;
  buffer.length = 0;
  clearAllCharts(); clearAllDigital();
  seen.length = 0;
  onMarkers = during; failMarkers = fail;
  connectWs();
  env.sockets.at(-1).onopen();
  for (let i = 0; i < 4; i++) await tick(0);
}
const held = () => heldMarkers().map((r) => r.raw);

test("the stored markers seed once each, over the charts' window and up to the same line", async () => {
  await load();
  assert.deepEqual(held(), ["older", "recent"]);
  const asked = seen.filter((u) => u.includes("chan=marker"));
  assert.equal(asked.length, 1);
  const q = new URLSearchParams(asked[0].split("?")[1]);
  const series = new URLSearchParams(seen.find((u) => u.startsWith("/plot/series")).split("?")[1]);
  assert.equal(q.get("id_to"), "30");
  assert.equal(q.get("last_ms"), series.get("last_ms"));
});

test("a clear-all while the markers are out drops them", async () => {
  await load({ during: () => { clearAllCharts(); clearAllDigital(); } });
  assert.deepEqual(held(), []);
});

test("a failed marker request leaves the charts seeded", async () => {
  await load({ fail: true });
  assert.ok(charts.get("p1|adhoc").xsHost.length >= 2);
  assert.deepEqual(held(), ["recent"]);
});
