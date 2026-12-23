// terminal.js: the DATA chip. A pane opens without the plot and CAN data lines, says how many it
// leaves out, asks the capture for a page of its own where the shared buffer held mostly those,
// and never shows its chip on while the EVT chip hides the same lines.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makeRow, FakeEl, tick } from "./dom_stub.mjs";

const env = installDom();
const tpl = readFileSync(new URL("../../mcuscope/webui/index.html", import.meta.url), "utf8")
  .match(/<template id="paneTpl">([\s\S]*?)<\/template>/)[1];
const tplRoot = new FakeEl("div");
for (const m of tpl.matchAll(/<(\w+)[^>]*\bclass="([^"]+)"([^>]*)/g)) {
  const el = new FakeEl(m[1]);
  el.className = m[2];
  const ch = /data-ch="(\w+)"/.exec(m[3]);
  if (ch) el.dataset.ch = ch[1];
  tplRoot.appendChild(el);
}
env.byId("paneTpl").content.appendChild(tplRoot);

// /lines: text rows below the buffer down to id 1. `hold` keeps answers waiting until release().
const asked = [], waiting = [];
let hold = false, serve = () => [];
globalThis.fetch = async (url) => {
  const q = new URL(url, "http://x").searchParams;
  asked.push(Object.fromEntries(q));
  if (hold) await new Promise((r) => waiting.push(r));
  const lines = serve(q);
  return { ok: true, status: 200, headers: { get: () => null },
           json: async () => ({ lines, truncated: lines.length === Number(q.get("limit")) }) };
};
const release = () => { hold = false; waiting.splice(0).forEach((r) => r()); };

const { state, buffer, pushBuffer } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
T.initTerminal();

const chip = (pane, ch) => pane.el.querySelectorAll(".chk").find((c) => c.dataset.ch === ch);
const press = (pane, ch) => chip(pane, ch).emit("click");
const on = (pane, ch) => chip(pane, ch).getAttribute("aria-pressed") === "true";
const hiddenNote = (pane) => (pane.dataEl.hidden ? null : pane.dataEl.textContent);
const saved = () => JSON.parse(env.store.get("termState")).panes[0];
const older = (q) => {
  const out = [];
  for (let id = Math.min(1000, Number(q.get("id_to"))); id > 0 && out.length < Number(q.get("limit")); id--) {
    out.push(makeRow(id, { raw: "old text " + id }));
  }
  return out;
};

// A busy board in the shared buffer: nine samples to each line of text, ids 1001 to 1100.
async function busy() {
  while (T.panes.length > 1) T.panes.at(-1).el.querySelector(".closepane").emit("click");
  await tick(5);
  serve = () => [];
  buffer.length = 0;
  for (let id = 1001; id <= 1100; id++) {
    pushBuffer(id % 10 ? makeRow(id, { chan: "event", raw: `!p v=${id}` }) : makeRow(id, { raw: "text " + id }));
  }
  state.maxId = 1100;
  const pane = T.panes[0];
  if (!pane.autoscroll) T.setAutoscroll(pane, true);
  for (const ch of ["debug", "event"]) if (!on(pane, ch)) press(pane, ch);
  if (on(pane, "data")) press(pane, "data");
  await tick(5);
  T.rebuild(pane);
  asked.length = 0;
  return pane;
}

test("a first pane hides data lines and counts them; pressing DATA shows every line", async () => {
  assert.equal(on(T.panes[0], "data"), false, "the default of a page that stored nothing");
  const pane = await busy();
  assert.equal(pane.rows.length, 10);
  assert.ok(pane.rows.every((r) => r.chan === "debug"));
  assert.equal(pane.shownEl.textContent, "10 lines");
  assert.equal(hiddenNote(pane), "90 data lines hidden");
  press(pane, "data");
  assert.equal(on(pane, "data"), true);
  assert.equal(pane.rows.length, 100);
  assert.equal(hiddenNote(pane), null);
  assert.equal(saved().data, true, "the choice is remembered");
  press(pane, "data");
  assert.equal(pane.rows.length, 10);
  assert.equal(saved().data, false);
});

test("live samples are counted as they come, and other event lines still show", async () => {
  const pane = await busy();
  for (const [id, raw] of [[1101, "!can 5 - 100 01"], [1102, "!e notice"], [1103, "!ps 0 1 01"]]) {
    const row = makeRow(id, { chan: "event", raw });
    pushBuffer(row);
    if (T.matches(pane, row)) pane.queue.push(row);
  }
  T.scheduleFlush();
  await tick(60);
  assert.equal(pane.rows.at(-1).raw, "!e notice");
  assert.equal(hiddenNote(pane), "92 data lines hidden");
});

test("the count is of the pane's own port, past its clear point, and none with EVT off", async () => {
  const pane = await busy();
  pushBuffer(makeRow(1101, { port: "p2", chan: "event", raw: "!p w=1" }));
  pane.port = "p2";
  T.rebuild(pane);
  assert.equal(hiddenNote(pane), "1 data line hidden");
  pane.port = "all";
  pane.clearId = 1100;
  T.rebuild(pane);
  assert.equal(hiddenNote(pane), "1 data line hidden");
  pane.clearId = 0;
  press(pane, "event");
  assert.equal(hiddenNote(pane), null, "the EVT chip already says so");
});

test("EVT off turns DATA off, and DATA on turns EVT on", async () => {
  const pane = await busy();
  press(pane, "data");
  press(pane, "event");
  assert.deepEqual([on(pane, "event"), on(pane, "data")], [false, false]);
  press(pane, "event");
  assert.deepEqual([on(pane, "event"), on(pane, "data")], [true, false]);
  press(pane, "event");
  press(pane, "data");
  assert.deepEqual([on(pane, "event"), on(pane, "data")], [true, true]);
});

test("a pane the buffer left short loads one page of its own, without data lines", async () => {
  const pane = await busy();
  serve = older;
  await T.refill(pane);
  assert.deepEqual(asked, [{ order: "desc", limit: "200", id_to: "1009", data: "0" }],
    "below the oldest line it shows");
  assert.equal(pane.rows.length, 210);
  assert.equal(pane.autoscroll, true, "the view stays live");
  press(pane, "data");
  await tick(5);
  assert.equal(asked.length, 1, "a pane that shows everything has the buffer");
});

test("a paused pane is left alone, and a fill overtaken by a filter change is done again", async () => {
  const pane = await busy();
  T.setAutoscroll(pane, false);
  await T.refill(pane);
  assert.deepEqual(asked, []);
  T.setAutoscroll(pane, true);
  await tick(5);
  asked.length = 0;
  serve = older;
  hold = true;
  const filled = T.refill(pane);
  await tick(5);
  press(pane, "cmd");   // while the page is out
  release();
  await filled;
  assert.equal(asked.length, 2);
  assert.match(asked[1].chan || "", /\w/, "the second page carries the new filter");
  assert.equal(pane.rows.filter((r) => r.id <= 1000).length, 200, "one page's rows, not two");
  press(pane, "cmd");
  await tick(5);
});

test("a live pane that fills to its row limit can load older lines again", async () => {
  const pane = await busy();
  pane.historyNext = 500; pane.historyDone = true; pane.historySpent = true;
  pane.queue.push(...Array.from({ length: T.VIEW_MAX }, (_, i) => makeRow(2000 + i)));
  T.scheduleFlush();
  await tick(60);
  assert.equal(pane.rows.length, T.VIEW_MAX, "setup: the oldest rows were dropped");
  assert.deepEqual([pane.historyNext, pane.historyDone, pane.historySpent], [null, false, false]);
});

test("a new pane copies the chip", async () => {
  const pane = await busy();
  press(pane, "data");
  env.byId("addPaneBtn").emit("click");
  assert.equal(on(T.panes.at(-1), "data"), true);
  press(pane, "data");
  env.byId("addPaneBtn").emit("click");
  assert.equal(on(T.panes.at(-1), "data"), true, "a clone of the last pane, not the first");
});

test("scrolling up and back down keeps the older text the pane had", async () => {
  const pane = await busy();
  serve = older;
  await T.refill(pane);
  assert.equal(pane.rows.length, 210, "setup");
  T.setAutoscroll(pane, false);
  pushBuffer(makeRow(1101, { raw: "while paused" }));
  state.maxId = 1101;
  T.setAutoscroll(pane, true);
  assert.equal(pane.rows.length, 211);
  assert.equal(pane.rows.at(-1).raw, "while paused");
});

const text = (from, n) => {
  for (let id = from; id < from + n; id++) { pushBuffer(makeRow(id)); state.maxId = id; }
};

test("a resume that finds the pane already live adds nothing twice", async () => {
  const pane = await busy();
  T.setAutoscroll(pane, false);
  text(1101, 5);
  T.setAutoscroll(pane, true);
  assert.equal(pane.rows.length, 15);
  T.setAutoscroll(pane, true);   // resume-all, or the end of a chart zoom
  T.setAutoscroll(pane, true);
  assert.equal(pane.rows.length, 15);
});

test("history rows a full pane drops count no more against its limit", async () => {
  const pane = await busy();
  serve = older;
  await T.refill(pane);
  assert.equal(pane.historyLoaded, 200, "setup");
  pane.queue.push(...Array.from({ length: T.VIEW_MAX }, (_, i) => makeRow(2000 + i)));
  T.scheduleFlush();
  await tick(60);
  assert.equal(pane.historyLoaded, 0);
});

test("the footer counts the lines that came in past the freeze once the pane resumes", async () => {
  const pane = await busy();
  T.applyRegex(pane, "text|line");
  T.rebuild(pane);
  pane.fedId = 1050;   // a flood: the buffer is ahead of what the pane was fed
  T.setAutoscroll(pane, false);
  T.rebuild(pane);
  assert.equal(pane.rows.length, 5, "setup");
  T.setAutoscroll(pane, true);
  assert.equal(pane.shownEl.textContent, "10 / 10 lines");
  assert.equal(hiddenNote(pane), "90 data lines hidden");
  T.applyRegex(pane, "");
});

test("a pattern dropped as too slow while paused leaves no filtered rows after the resume", async () => {
  const pane = await busy();
  T.applyRegex(pane, "0$");
  T.rebuild(pane);
  T.setAutoscroll(pane, false);
  pane.regex = null; pane.regexDropped = true;   // as spendRegex leaves it
  text(1101, 3);
  T.setAutoscroll(pane, true);
  assert.deepEqual(pane.rows.map((r) => r.id).slice(-4), [1100, 1101, 1102, 1103]);
  assert.equal(pane.regexDropped, false, "selected afresh");
});
