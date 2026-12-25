// plothistory.js: what a window still needs from the store, page after page, and how the stored
// samples are placed before the ones the page holds (SPEC 9.2).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

installDom();
const { state } = await import(webuiUrl("state.js"));
const TW = await import(webuiUrl("timewindow.js"));
const H = await import(webuiUrl("plothistory.js"));

// A stream sampled at 10 Hz whose line id is its tenth of a second: the ring starts at id 1000.
const T0 = 5000;
const sample = (id, v = id % 7) => [id, T0 + id / 10, id * 100, [v]];
const range = (a, b, step = 1) => { const r = []; for (let i = a; i <= b; i += step) r.push(sample(i)); return r; };
const clocks = () => ({ hostClock: TW.newHostClock(), tickClocks: TW.newTickClocks() });
const at = (id) => ({ id, host: T0 + id / 10, tick: id * 100 });
function src(over = {}) {
  return { port: "p1", names: ["v"], hold: false, first: at(1000), clocks: clocks(),
           low: T0 + 50, high: null, span: 60, ...over };
}
function fresh() { state.maxId = 0; H.clearHistory(); return H.newHistory(); }
// Answer `need` from the model store of ids 1..`last`, as one whole page.
function answer(h, s, need, over = {}) {
  const lo = Math.max((need.params.since_id ?? 0) + 1, need.params.from_ts ? Math.ceil((need.params.from_ts - T0) * 10) : 1);
  H.takePage(h, s, { top: need.params.id_to, ...need }, { rows: range(lo, need.params.id_to), from_id: lo, more: false, ...over });
}

test("a window the page's own samples cover needs nothing", () => {
  const h = fresh();
  assert.equal(H.historyNeed(h, src({ low: T0 + 100 })), null);
  assert.equal(H.historyNeed(h, src({ names: [] })), null);
});

test("a window reaching further back asks from its edge up to the oldest sample held", () => {
  const h = fresh(), s = src();
  const need = H.historyNeed(h, s);
  assert.equal(need.kind, "down");
  assert.deepEqual(need.params, { from_ts: T0 + 50, since_id: 0, id_to: 999, bucket_ms: 60 });
  answer(h, s, need);
  assert.equal(H.historyNeed(h, s), null, "filled");
  const v = H.historyView(h, s);
  assert.deepEqual([v.ids[0], v.ids.at(-1)], [500, 999]);
  assert.equal(v.xsTick[0], 50000);
});

test("a page that stopped short is followed by the one before it", () => {
  const h = fresh(), s = src();
  H.takePage(h, s, H.historyNeed(h, s), { rows: range(800, 999), from_id: 800, more: true });
  const next = H.historyNeed(h, s);
  assert.equal(next.params.id_to, 799);
  answer(h, s, next);
  assert.deepEqual(H.historyView(h, s).ids, range(500, 999).map((r) => r[0]), "in order, none twice");
});

test("a page with no sample still moves the read back", () => {
  const h = fresh(), s = src();
  H.takePage(h, s, H.historyNeed(h, s), { rows: [], from_id: 700, more: true });
  assert.equal(H.historyNeed(h, s).params.id_to, 699);
});

test("a page that starts above the samples held does not have them read again", () => {
  const h = fresh(), s = src({ span: 3600 });
  answer(h, s, H.historyNeed(h, s));
  const wider = src({ span: 3600, low: T0 + 20 });
  H.takePage(h, wider, H.historyNeed(h, wider), { rows: [], from_id: 700, more: false });
  assert.equal(H.historyNeed(h, src({ span: 3600, low: T0 + 10 })).params.id_to, 499);
});

test("nothing older stored: the window is not asked for again", () => {
  const h = fresh(), s = src({ low: T0 - 1000, span: 9900 });
  answer(h, s, H.historyNeed(h, s));
  assert.equal(h.start, true);
  assert.equal(H.historyNeed(h, src({ low: T0 - 9000, span: 9900 })), null);
});

test("samples the ring trimmed since are read back in between", () => {
  const h = fresh(), s = src();
  answer(h, s, H.historyNeed(h, s));
  const later = src({ first: at(1200), low: T0 + 55 });
  const need = H.historyNeed(h, later);
  assert.equal(need.kind, "up");
  assert.deepEqual([need.params.since_id, need.params.id_to], [999, 1199]);
  answer(h, later, need);
  assert.deepEqual([h.view.ids[0], h.view.ids.at(-1)], [500, 1199]);
  assert.equal(new Set(h.view.ids).size, h.view.ids.length);
});

test("a sliding window drops the stored samples it has left behind, and reads them again if widened", () => {
  const h = fresh(), s = src();
  answer(h, s, H.historyNeed(h, s));
  const later = src({ first: at(1300), low: T0 + 90 });
  answer(h, later, H.historyNeed(h, later));
  assert.ok(h.view.ids[0] >= 750, "a quarter of the window is kept past the edge");
  assert.equal(H.historyNeed(h, later), null);
  assert.equal(H.historyNeed(h, src({ first: at(1300), low: T0 + 20 })).kind, "down");
});

test("a much narrower window is read again in its own detail", () => {
  const h = fresh(), wide = src({ span: 3600 });
  answer(h, wide, H.historyNeed(h, wide));
  assert.equal(h.bucket, 3600);
  assert.equal(H.historyNeed(h, wide), null);
  const need = H.historyNeed(h, src({ span: 300 }));
  assert.equal(need.params.bucket_ms, 300);
  assert.equal(h.rows.length, 0);
});

test("a channel that appears later is read over the whole window", () => {
  const h = fresh(), s = src();
  answer(h, s, H.historyNeed(h, s));
  H.historyNeed(h, src({ names: ["v", "w"] }));
  assert.deepEqual(h.names, ["v", "w"]);
});

test("a zoom into reduced samples loads that stretch in detail, one kept sample past each edge", () => {
  const h = fresh(), wide = src({ span: 3600, low: T0 });
  H.takePage(h, wide, H.historyNeed(h, wide), { rows: range(0, 999, 36), from_id: 1, more: false });
  const z = src({ span: 10, low: T0 + 40, high: T0 + 50 });
  const need = H.historyNeed(h, z);
  assert.equal(need.kind, "detail");
  assert.deepEqual([need.params.since_id, need.params.id_to, need.params.bucket_ms], [395, 504, 10]);
  assert.equal(H.historyView(h, z), h.view, "the reduction until it is in");
  answer(h, z, need);
  const v = H.historyView(h, z);
  assert.deepEqual([v.ids[0], v.ids.at(-1), v.ids.length], [396, 504, 109]);
  assert.equal(H.historyNeed(h, z), null);
  assert.equal(H.historyView(h, wide), h.view, "out of the zoom the window draws its own");
});

test("a clear is a floor no later read goes below", () => {
  const h = fresh();
  state.maxId = 900;
  H.clearHistory();
  assert.equal(H.historyNeed(h, src()).params.since_id, 900);
  const g = H.newHistory();
  assert.equal(H.historyNeed(g, src({ first: at(901) })), null, "the ring starts right after the clear");
  H.raiseHistoryFloor(950);
  H.raiseHistoryFloor(10);
  assert.equal(H.historyFloorId(), 950, "a floor only rises");
});

test("an ad-hoc channel holds its value over lines that print others, a stream channel gaps", () => {
  const rows = [[1, 1, 100, [5, null]], [2, 2, 200, [null, 7]], [3, 3, 300, [6, null]]];
  for (const [hold, v, w] of [[true, [5, 5, 6], [null, 7, 7]], [false, [5, null, 6], [null, 7, null]]]) {
    const h = fresh(), s = src({ names: ["v", "w"], hold, first: { id: 4, host: 4, tick: 400 }, low: 0 });
    H.takePage(h, s, H.historyNeed(h, s), { rows, from_id: 1, more: false });
    assert.deepEqual([h.view.ys.get("v"), h.view.ys.get("w")], [v, w]);
  }
});

test("a lane keeps one vertex per change, and a break", () => {
  const view = { xsHost: [1, 2, 3, 4, 5], xsTick: [1, 2, 3, 4, 5], ids: [1, 2, null, 4, 5],
                 ys: new Map([["b", [0, 0, null, 0, 1]]]) };
  assert.deepEqual(H.laneView(view, "b"), { xsHost: [1, 3, 4, 5], xsTick: [1, 3, 4, 5], vs: [0, null, 0, 1] });
  assert.deepEqual(H.laneView(view, "other").vs, []);
});

test("joined samples stop where the page's own begin", () => {
  const view = { xsHost: [1, 2, 3], xsTick: [10, 20, 30], ids: [1, 2, 3], ys: new Map([["v", [1, 2, 3]]]) };
  const own = { xsHost: [3, 4], xsTick: [30, 40], ids: [3, 4], ys: new Map([["v", [3, 4]], ["w", [8, 9]]]) };
  const j = H.joinHistory(view, own, ["v", "w"]);
  assert.deepEqual(j.ids, [1, 2, 3, 4]);
  assert.deepEqual(j.ys.get("w"), [null, null, 8, 9]);
});

test("the host time of a tick before the page's samples is read off the stored ones", () => {
  const h = fresh(), s = src();
  assert.equal(H.hostOfTick(h, 90000, s.first), T0 + 90, "carried back with none held");
  answer(h, s, H.historyNeed(h, s));
  assert.ok(Math.abs(H.hostOfTick(h, 60050, s.first) - (T0 + 60.05)) < 1e-6);
});

test("a zoom far behind the samples held does not read the way there at its own detail", () => {
  const h = fresh();
  const first = { id: 400000, host: T0 + 40000, tick: 4e7 };
  const z = src({ first, low: T0 + 100, high: T0 + 160, span: 60 });
  const need = H.historyNeed(h, z);
  assert.equal(need.params.bucket_ms, H.bucketFor(39900, 1));
});

test("a window of more samples than expected is kept, not dropped and read again", () => {
  const h = fresh(), s = src({ first: at(60000), low: T0, span: 6000 });
  answer(h, s, H.historyNeed(h, s));
  assert.equal(h.rows.length, 59999);
  assert.equal(H.historyNeed(h, s), null);
  assert.equal(h.view.ids.length, 59999);
});

test("a window read again for more detail draws what it had until that is in", () => {
  const h = fresh(), wide = src({ span: 3600 });
  answer(h, wide, H.historyNeed(h, wide));
  const had = h.view, s = src({ span: 300 });
  const need = H.historyNeed(h, s);
  assert.equal(H.historyView(h, s), had);
  H.takePage(h, s, need, { rows: range(800, 999), from_id: 800, more: true });
  assert.equal(H.historyView(h, s), had, "a part of it is not shown for the whole");
  answer(h, s, H.historyNeed(h, s));
  assert.equal(H.historyView(h, s), h.view);
  assert.equal(h.view.ids.length, 500);
});

test("a window that slides inside the part read so far stops drawing the old view", () => {
  const h = fresh(), wide = src({ span: 3600 });
  answer(h, wide, H.historyNeed(h, wide));
  const s = src({ span: 300 });
  H.takePage(h, s, H.historyNeed(h, s), { rows: range(510, 999), from_id: 510, more: true });
  const later = src({ span: 300, low: T0 + 52 });
  assert.equal(H.historyNeed(h, later), null);
  assert.equal(H.historyView(h, later), h.view);
});

test("the page's own samples newer than the stored ones stay until those reach the join", () => {
  const view = { xsHost: [1, 2], xsTick: [1, 2], ids: [1, 2], ys: new Map([["v", [1, 2]]]) };
  const own = { xsHost: [3, 4, 5], xsTick: [3, 4, 5], ids: [3, 4, 5], ys: new Map([["v", [3, 4, 5]], ["w", [null, null, 9]]]) };
  assert.deepEqual(H.joinHistory(view, own, ["v", "w"], 2).ys.get("v"), [1, 2, 3, 4, 5]);
});

test("ids for a stretch run to the kept sample past either edge", () => {
  const view = { xsHost: [10, 20, 25, 30, 40], xsTick: [1, 2, 2.5, 3, 4], ids: [100, 200, null, 300, 400] };
  assert.deepEqual(H.viewIds(view, false, 15, 28, 500), { sinceId: 100, idTo: 299 });
  assert.deepEqual(H.viewIds(view, false, 20, 30, 500), { sinceId: 100, idTo: 399 }, "an edge on a sample holds it");
  assert.deepEqual(H.viewIds(view, false, 5, Infinity, 500), { sinceId: 99, idTo: 499 });
  assert.deepEqual(H.viewIds(view, true, 2.7, 3.5, 500), { sinceId: 200, idTo: 399 });
  assert.equal(H.viewIds({ ...view, ids: [100, 101, null, 102, 103] }, false, 21, 29, 104), null);
});

test("samples of a slow channel older than the view stay, and hold their value into it", () => {
  const view = { xsHost: [3, 4], xsTick: [30, 40], ids: [3, 4], ys: new Map([["a", [1, 2]], ["b", [null, 7]]]) };
  const own = { xsHost: [1, 4, 5], xsTick: [10, 40, 50], ids: [1, 4, 5], ys: new Map([["a", [null, null, 3]], ["b", [6, 7, 7]]]) };
  const j = H.joinHistory(view, own, ["a", "b"], 2, true);
  assert.deepEqual(j.ids, [1, 3, 4, 5]);
  assert.deepEqual(j.ys.get("a"), [null, 1, 2, 3]);
  assert.deepEqual(j.ys.get("b"), [6, 6, 7, 7]);
});

// ---- fillHistory: the requests --------------------------------------------------------

function daemon(reply) {
  const urls = [];
  globalThis.fetch = async (u) => {
    urls.push(new URLSearchParams(String(u).split("?")[1]));
    const body = await reply(urls.at(-1), urls.length);
    if (body instanceof Error) throw body;
    return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
  };
  return urls;
}
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };

test("fillHistory asks once at a time and says when a page is in", async () => {
  const h = fresh(), s = src();
  const urls = daemon(() => ({ rows: range(500, 999), from_id: 500, more: false }));
  let changed = 0;
  const fill = () => H.fillHistory(h, () => s, () => { changed += 1; });
  fill(); fill();
  assert.equal(urls.length, 1);
  await settle();
  assert.equal(changed, 1);
  assert.deepEqual([urls[0].get("names"), urls[0].get("port")], ["v", "p1"]);
  fill();
  assert.equal(urls.length, 1, "the window is filled");
});

test("a trimmed stretch is taken whole or not at all, however many pages it is", async () => {
  const h = fresh(), s = src();
  answer(h, s, H.historyNeed(h, s));
  const later = src({ first: at(1200) });
  const urls = daemon((q, n) => (n === 1 ? { rows: range(1100, 1199), from_id: 1100, more: true }
    : { rows: range(1000, 1099), from_id: 1000, more: false }));
  H.fillHistory(h, () => later, () => {});
  await settle();
  assert.deepEqual(urls.map((q) => q.get("id_to")), ["1199", "1099"]);
  assert.deepEqual(h.view.ids, range(500, 1199).map((r) => r[0]));
  assert.equal(h.toId, 1199);
});

test("a failed page is noted, waits, and is asked for again", async (t) => {
  t.mock.method(console, "error", () => {});
  t.mock.timers.enable({ apis: ["Date"], now: 1e12 });   // or a slow runner's read is "loading"
  const h = fresh(), s = src();
  let up = false;
  const urls = daemon(() => (up ? { rows: range(500, 999), from_id: 500, more: false } : new Error("offline")));
  const fill = () => H.fillHistory(h, () => s, () => {});
  fill();
  await settle();
  assert.equal(H.historyNote(h), "history not loaded");
  fill();
  assert.equal(urls.length, 1, "not on the next frame");
  up = true;
  h.retryAt = 0;
  fill();
  await settle();
  assert.equal(H.historyNote(h), "");
  assert.equal(h.view.ids.length, 500);
});

test("a read of many short pages says it is loading", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1e12 });
  const h = fresh(), s = src();
  daemon((q) => { const to = Number(q.get("id_to")); return { rows: range(to - 99, to), from_id: to - 99, more: to > 600 }; });
  const fill = () => H.fillHistory(h, () => s, () => {});
  fill();
  assert.equal(H.historyNote(h), "", "not for a quick one");
  t.mock.timers.tick(300);
  await settle();
  fill();
  t.mock.timers.tick(300);
  assert.equal(H.historyNote(h), "loading history");
  for (let i = 0; i < 6; i++) { await settle(); fill(); }
  assert.equal(H.historyNote(h), "");
});

test("a page answering after a clear is dropped", async () => {
  const h = fresh(), s = src();
  let release;
  daemon(() => new Promise((ok) => { release = ok; }));
  let changed = 0;
  H.fillHistory(h, () => s, () => { changed += 1; });
  H.clearHistory();
  release({ rows: range(500, 999), from_id: 500, more: false });
  await settle();
  assert.equal(h.view, null);
  assert.equal(changed, 0);
  assert.equal(h.busySince, 0, "and the next fill is free to run");
});

test("at most two reads run at once over every chart", async () => {
  fresh();
  const urls = daemon(() => ({ rows: [], from_id: 1, more: false }));
  for (let i = 0; i < 4; i++) H.fillHistory(H.newHistory(), () => src(), () => {});
  assert.equal(urls.length, 2);
  await settle();
});
