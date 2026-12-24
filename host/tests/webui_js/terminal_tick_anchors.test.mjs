// terminal.js fillAnchors: under the tick time base, a page read without the plot and CAN lines
// takes the ticks its estimates start from out of the capture (SPEC 9.1).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

installDom();
// Every 10th line is text and the rest plot samples, one line a second; the board resets at 585.
let gap = 1;   // s a line
const tickOf = (id) => (id >= 585 ? (id - 585) * 1000 + 5 : id * 1000);
let sample = (id) => ({ chan: "event", raw: `!p ${tickOf(id)} a=1` });
let sysAt = 0;
const captured = (id) => (id === sysAt ? makeRow(id, { ts: 1000 + id * gap, port: "p1", chan: "sys", raw: "port p1: tick went back" })
  : makeRow(id, { ts: 1000 + id * gap, port: "p1", ...(id % 10
  ? sample(id) : { chan: "debug", raw: "text " + id }) }));
let probes = [], data = true, firstTick = 0;
globalThis.fetch = async (url) => {
  const q = new URL(url, "http://x").searchParams;
  const re = q.has("match") ? new RegExp(q.get("match")) : null;
  if (re) probes.push(q);
  const lo = Number(q.get("since_id") || 0) + 1, hi = Number(q.get("id_to")), lines = [];
  const asc = q.get("order") === "asc";
  for (let i = 0; i <= hi - lo && lines.length < Number(q.get("limit")); i++) {
    const row = captured(asc ? lo + i : hi - i);
    if (row.id < firstTick && row.chan === "event") continue;
    if (row.chan !== "debug" && row.chan !== "sys" && (q.get("data") === "0" || !data)) continue;
    if ((re && !re.test(row.raw)) || (q.has("chan") && !q.getAll("chan").includes(row.chan))) continue;
    lines.push(row);
  }
  return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ lines, truncated: lo > 1 }) };
};
const { state } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
const { estimateTick } = await import(webuiUrl("timewindow.js"));
const estimate = (pane, r) => estimateTick(pane.frozenAnchors.map, r);

async function page(timeMode, over = {}) {
  probes = [];
  state.timeMode = timeMode; state.anchorTick = 0; state.maxId = 1000;
  const pane = makePane({ autoscroll: false, frozenId: 1000, frozenRows: [captured(1000)], rows: [captured(1000)], data: false,
                          frozenAnchors: { gen: state.captureGen, map: new Map() }, ...over });
  await T.loadHistory(pane);
  for (let i = 0; i < 8; i++) await tick(0);
  return pane;
}
const estimates = (pane) => pane.vlist.children.map((ln) => [ln.__row.id, ln.children[0].textContent]);

test("a page without its data lines still estimates the ticks, across a reset too", async () => {
  const pane = await page("tick");
  assert.equal(pane.rows.length, 100);
  assert.ok(probes.length > 0 && probes.length <= 100, `${probes.length} lookups`);
  const f = pane.frozenAnchors;
  const off = pane.rows.filter((r) => estimateTick(f.map, r) === null);
  assert.deepEqual(off.map((r) => r.id), [], "no line reads ~-");
  for (const r of pane.rows.slice(0, -1)) assert.equal(estimate(pane, r), tickOf(r.id), `line ${r.id}`);
  const drawn = estimates(pane);
  assert.ok(drawn.length && drawn.every(([id, t]) => t === "~" + tickOf(id)), JSON.stringify(drawn.slice(0, 4)));
  const n = probes.length;
  T.setTimeMode("tick");
  await T.loadHistory(pane);
  for (let i = 0; i < 8; i++) await tick(0);
  assert.equal(probes.length, n, "and what was asked is not asked again");
});

test("nothing is looked up in another time base, live, or with the data lines there", async () => {
  await page("host");
  assert.equal(probes.length, 0);
  await page("tick", { autoscroll: true });
  assert.equal(probes.length, 0);
  await page("tick", { data: true });
  assert.equal(probes.length, 0);
});

test("switching to the tick base looks up what the pane already holds", async () => {
  const pane = await page("host");
  T.panes.push(pane);
  try {
    T.setTimeMode("tick");
    for (let i = 0; i < 8; i++) await tick(0);
    assert.ok(probes.length > 0);
    assert.ok(estimates(pane).every(([, t]) => t !== "~-"));
  } finally { T.panes.length = 0; }
});

test("lines from before the board's first tick do not hide it from the ones after", async () => {
  firstTick = 11;   // text at 10, then samples
  gap = 0.1;
  try {
    const pane = await page("tick");
    const drawn = new Map(pane.rows.map((r) => [r.id, estimate(pane, r)]));
    assert.equal(drawn.get(10), null, "nothing earlier to estimate from");
    assert.notEqual(drawn.get(20), null, "1 s on, well inside one lookup's stretch");
  } finally { firstTick = 0; gap = 1; }
});

test("the lines after a sys row are not estimated from before the reset it tells of", async () => {
  gap = 0.1; sysAt = 590;
  try {
    const pane = await page("tick");
    assert.equal(estimate(pane, captured(600)), tickOf(599) + 100, "from the sample just before it");
  } finally { gap = 1; sysAt = 0; }
});

test("every kind of line that carries a tick is found", async () => {
  await import(webuiUrl("can.js"));
  const plot = sample;
  try {
    for (const [chan, line] of [["event", (t) => `!can2 ${t} - 100 00`], ["event", (t) => `!can ${t} - 100 00`],
                                ["marker", (t) => `!m @${t} here`]]) {
      sample = (id) => ({ chan, dir: "rx", raw: line(tickOf(id)) });
      const pane = await page("tick", { channels: new Set(["debug", "event"]) });
      const text = pane.rows.filter((r) => r.chan === "debug" && r.id < 1000);
      assert.ok(text.length && text.every((r) => estimate(pane, r) === tickOf(r.id)), line(1));
    }
  } finally { sample = plot; }
});

test("a port with no ticks is given up on", async () => {
  data = false;
  try {
    await page("tick");
    assert.equal(probes.length, 80, "40 stretches of the 100, before and after each");
  } finally { data = true; }
});

test("a board that sends no ticks keeps reading ~-", async () => {
  data = false;
  try {
    const pane = await page("tick");
    assert.ok(probes.length > 0);
    assert.ok(estimates(pane).every(([, t]) => t === "~-"));
  } finally { data = true; }
});
