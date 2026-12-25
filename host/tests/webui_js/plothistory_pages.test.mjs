// plothistory.js: reads that take several pages, fail partway or come back late (SPEC 9.2).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

installDom();
const { state } = await import(webuiUrl("state.js"));
const TW = await import(webuiUrl("timewindow.js"));
const H = await import(webuiUrl("plothistory.js"));

// A stream sampled at 10 Hz whose line id is its tenth of a second: the ring starts at id 1000.
const T0 = 5000;
const range = (a, b, step = 1) => {
  const r = [];
  for (let id = a; id <= b; id += step) r.push([id, T0 + id / 10, id * 100, [id % 7]]);
  return r;
};
const idsOf = (rows) => rows.map((r) => r[0]);
const at = (id) => ({ id, host: T0 + id / 10, tick: id * 100 });
function src(over = {}) {
  return { port: "p1", names: ["v"], hold: false, first: at(1000), low: T0 + 50, high: null, span: 60,
           clocks: { hostClock: TW.newHostClock(), tickClocks: TW.newTickClocks() }, ...over };
}
function fresh() { state.maxId = 0; H.clearHistory(); return H.newHistory(); }

// Take one page of ids `from`..`to` as the answer to what `s` needs.
function take(h, s, from, to, over = {}) {
  const need = H.historyNeed(h, s);
  H.takePage(h, s, { ...need, top: need.params.id_to },
             { rows: range(from, to), from_id: from, more: false, ...over });
  return need;
}
// A window held reduced to one sample in 36, so a zoom into it asks for detail.
function reduced() {
  const h = fresh();
  take(h, src({ span: 3600, low: T0 }), 1, 999, { rows: range(1, 999, 36) });
  return h;
}

// Serve /plot/history from `reply(query, n)`, an Error for a failed request.
function daemon(reply) {
  let n = 0;
  globalThis.fetch = async (u) => {
    const body = await reply(new URLSearchParams(String(u).split("?")[1]), ++n);
    if (body instanceof Error) throw body;
    return { ok: true, status: 200, json: async () => body };
  };
}
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };

test("a trimmed stretch that fails partway is read again without holding a sample twice", async (t) => {
  t.mock.method(console, "error", () => {});
  const h = fresh();
  take(h, src(), 500, 999);
  const later = src({ first: at(1200) });   // the ring trimmed ids 1000..1199 since
  daemon((q, n) => {
    if (n === 2) return new Error("offline");
    return Number(q.get("id_to")) === 1199
      ? { rows: range(1100, 1199), from_id: 1100, more: true }
      : { rows: range(1000, 1099), from_id: 1000, more: false };
  });
  H.fillHistory(h, () => later, () => {});
  await settle();
  assert.equal(H.historyNote(h), "history not loaded");
  h.retryAt = 0;
  H.fillHistory(h, () => later, () => {});
  await settle();
  assert.deepEqual(h.view.ids, idsOf(range(500, 1199)));
});

test("samples dropped behind a sliding window are read again when it widens, even back to the first", () => {
  const h = fresh();
  take(h, src({ low: T0 - 10, span: 110 }), 1, 999);   // reached the start of the capture
  const slid = src({ first: at(1300), low: T0 + 90 });
  take(h, slid, 1000, 1299);
  assert.ok(h.rows[0][0] > 1, "setup: the slide dropped the oldest samples");
  const need = H.historyNeed(h, src({ first: at(1300), low: T0 + 20 }));
  assert.equal(need?.kind, "down", "nothing older was asked for");
  assert.equal(need.params.id_to, h.rows[0][0] - 1);
});

test("a read that keeps failing waits 5 s, doubling up to a minute", async (t) => {
  t.mock.method(console, "error", () => {});
  t.mock.method(Date, "now", () => 1e12);
  const h = fresh(), s = src(), waits = [];
  daemon(() => new Error("offline"));
  for (let i = 0; i < 6; i++) {
    h.retryAt = 0;
    H.fillHistory(h, () => s, () => {});
    await settle();
    waits.push((h.retryAt - Date.now()) / 1000);
  }
  assert.deepEqual(waits, [5, 10, 20, 40, 60, 60]);
});

test("a zoom's detail that took two pages is drawn once both are in", () => {
  const h = reduced(), zoom = src({ span: 10, low: T0 + 40, high: T0 + 50 });
  take(h, zoom, 450, 504, { more: true });
  assert.equal(H.historyView(h, zoom), h.view, "half a detail must not replace the reduced view");
  assert.equal(H.historyNeed(h, zoom)?.params.id_to, 449);
  take(h, zoom, 397, 449);
  assert.equal(H.historyNeed(h, zoom), null);
  assert.deepEqual(H.historyView(h, zoom).ids, idsOf(range(397, 504)));
});

test("a detail page for a zoom the user has left is dropped", () => {
  const h = reduced();
  const left = src({ span: 10, low: T0 + 40, high: T0 + 50 });
  const now = src({ span: 10, low: T0 + 70, high: T0 + 80 });
  const stale = H.historyNeed(h, left);
  const need = H.historyNeed(h, now);
  H.takePage(h, now, stale, { rows: range(400, 500), from_id: 400, more: false });
  assert.equal(H.historyView(h, now), h.view, "the other stretch was drawn as this one's detail");
  assert.deepEqual(H.historyNeed(h, now)?.params, need.params, "and this one is still asked for");
});

test("a read that fails after a clear leaves no note", async (t) => {
  t.mock.method(console, "error", () => {});
  t.mock.timers.enable({ apis: ["Date"], now: 1e12 });   // or a slow runner's read is "loading"
  const h = fresh(), s = src();
  let fail;
  daemon(() => new Promise((ok) => { fail = () => ok(new Error("offline")); }));
  H.fillHistory(h, () => s, () => {});
  await settle();
  H.clearHistory();
  fail();
  await settle();
  assert.equal(H.historyNote(h), "");
});
