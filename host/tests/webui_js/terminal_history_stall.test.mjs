// terminal.js loadHistory: one top hit walks at most HISTORY_HOPS pages. A walk whose filter
// empties all of them stops with the view still at the top, where no scroll event can ask
// again, and the hint told the user to scroll to the top. The footer now names what the walk
// read and offers "search older", which walks on. A pane too short to scroll, or filtered empty,
// has no scroll event at all, so it is offered the button from the pause.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makeRow, FakeEl, tick } from "./dom_stub.mjs";

const env = installDom();
// A ResizeObserver whose callback the test fires, as the browser does after a layout.
const observers = [];
globalThis.ResizeObserver = class {
  constructor(fn) { this.fn = fn; this.els = []; observers.push(this); }
  observe(el) { this.els.push(el); }
  disconnect() { this.els = []; }
};
const tpl = readFileSync(new URL("../../mcuscope/webui/index.html", import.meta.url), "utf8")
  .match(/<template id="paneTpl">([\s\S]*?)<\/template>/)[1];
const tplRoot = new FakeEl("div");
for (const m of tpl.matchAll(/<(\w+)[^>]*\bclass="([^"]+)"/g)) {
  const el = new FakeEl(m[1]);
  el.className = m[2];
  tplRoot.appendChild(el);
}
env.byId("paneTpl").content.appendChild(tplRoot);

// /lines: a full page of rows below id_to, none of which the pane's pattern matches, down to
// the capture's first row, `start`.
const asked = [];
let start = 1;
globalThis.fetch = async (url) => {
  const idTo = Number(new URL(url, "http://x").searchParams.get("id_to"));
  asked.push(idTo);
  const lines = [];
  for (let id = idTo; id > idTo - 200 && id >= start; id--) lines.push(makeRow(id, { raw: "noise" }));
  return { ok: true, status: 200, headers: { get: () => null },
           json: async () => ({ lines, truncated: lines.length === 200 }) };
};

const { state, buffer } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
const { HISTORY_HOPS, HISTORY_PAGE } = await import(webuiUrl("pane.js"));
for (let id = 100001; id <= 100010; id++) buffer.push(makeRow(id, { raw: "wanted " + id }));
state.maxId = 100010;
T.initTerminal();
const pane = T.panes[0];
const older = pane.el.querySelector(".older");

// Resumed and paused again. A live pane short of a page fetches one of its own (terminal.js
// fillPane): let it land, then drop its rows, so the buffer alone is what the pane pauses on.
async function repause() {
  T.setAutoscroll(pane, true);
  await tick(10);
  T.rebuild(pane);
  T.setAutoscroll(pane, false);
}

test("a walk its filter empties offers to search older, and that fetches the next page", async () => {
  T.applyRegex(pane, "wanted");
  T.rebuild(pane);
  pane.viewH = 5 * 18;   // the ten rows overflow it, so only the walk's miss can show the button
  T.setAutoscroll(pane, false);
  assert.equal(older.hidden, true, "positive control: nothing walked yet, no control");
  asked.length = 0;
  await T.loadHistory(pane);
  assert.equal(asked.length, HISTORY_HOPS);
  assert.equal(pane.hintEl.textContent, `no match in the last ${HISTORY_HOPS * HISTORY_PAGE} lines`);
  assert.equal(older.hidden, false);
  older.emit("click");
  await tick();
  assert.equal(asked[HISTORY_HOPS], asked[HISTORY_HOPS - 1] - HISTORY_PAGE, "the sixth page, below the fifth");
  await tick(10);
  assert.equal(pane.hintEl.textContent, `no match in the last ${2 * HISTORY_HOPS * HISTORY_PAGE} lines`);
  pane.viewH = 0;
});

test("a page that lands rows ends the offer", async () => {
  T.applyRegex(pane, "noise|wanted");
  if (pane.autoscroll) T.setAutoscroll(pane, false);
  T.rebuild(pane);   // re-filtering resets the walk
  assert.equal(pane.historyMiss, 0);
  pane.historyMiss = 1000;   // as an earlier walk left it
  await T.loadHistory(pane);
  assert.equal(pane.historyMiss, 0);
  assert.equal(older.hidden, true);
  assert.equal(pane.hintEl.textContent, "scroll to the top for older lines");
});

test("a walk that reaches the capture's start with no match offers nothing more", async () => {
  T.applyRegex(pane, "wanted");
  if (pane.autoscroll) T.setAutoscroll(pane, false);
  T.rebuild(pane);   // re-filtering resets the walk
  start = 100001 - 300;   // the capture begins 300 lines below the buffer
  try {
    await T.loadHistory(pane);
    assert.equal(pane.historyMiss, 300, "setup: the walk read the capture's start without a match");
    assert.equal(pane.hintEl.textContent, "no older lines to load");
    assert.equal(older.hidden, true, "search older offered beside \"no older lines to load\"");
  } finally {
    start = 1;
  }
});

test("a pane its rows overflow is told to scroll, one they do not is offered the button", async () => {
  T.applyRegex(pane, "wanted");
  T.setAutoscroll(pane, true);
  assert.equal(older.hidden, true, "a live pane is not offered it");
  await tick(10);
  await repause();
  assert.equal(pane.hintEl.textContent, "older lines not loaded");
  assert.equal(older.hidden, false);
  // Each row is 18 px. One spare row is the least that scrolls without landing at the bottom.
  pane.viewH = 9 * 18;
  T.render(pane);
  assert.equal(pane.hintEl.textContent, "scroll to the top for older lines");
  assert.equal(older.hidden, true);
  const at = pane.scrollEl.scrollTop;
  pane.scrollEl.scrollTop = 17;
  T.render(pane);
  assert.equal(older.hidden, false, "already at the top: no scroll event is coming");
  pane.scrollEl.scrollTop = at;
  T.render(pane);
  assert.equal(older.hidden, true);
  pane.viewH = 9 * 18 + 1;
  T.render(pane);
  assert.equal(older.hidden, false, "under one row of overflow every scroll resumes the pane");
  pane.viewH = 0;
});

test("a paused pane its filter empties finds the match older than the buffer", async () => {
  T.applyRegex(pane, "noise");
  await repause();
  assert.equal(pane.rows.length, 0, "setup: nothing loaded matches");
  assert.equal(pane.hintEl.textContent, "older lines not loaded");
  assert.equal(older.hidden, false);
  asked.length = 0;
  older.emit("click");
  await tick(10);
  assert.deepEqual(asked, [100000], "the page below the oldest buffered line");
  assert.equal(pane.rows.length, HISTORY_PAGE);
  assert.equal(older.hidden, true, "the pane scrolls now");
});

test("a scrollback that changes size on its own is measured again, until its pane closes", async () => {
  T.applyRegex(pane, "wanted");
  await repause();
  pane.viewH = 5 * 18;   // as measured while other panes made this one's toolbar wrap
  T.render(pane);
  assert.equal(older.hidden, true, "setup: the ten rows overflowed the old height");
  assert.equal(pane.hintEl.title, pane.hintEl.textContent);
  const ro = observers.find((o) => o.els.includes(pane.scrollEl));
  assert.ok(ro, "nothing watches the scrollback");
  ro.fn();
  env.runFrames();
  assert.equal(pane.viewH, pane.scrollEl.clientHeight);
  assert.equal(older.hidden, false, "decided on the height it had before");
  assert.match(older.title, /^older lines not loaded: /, "a narrow pane has no room for the hint itself");
  env.byId("addPaneBtn").emit("click");
  const added = T.panes[1];
  const ro2 = observers.find((o) => o.els.includes(added.scrollEl));
  assert.ok(ro2);
  added.el.querySelector(".closepane").emit("click");
  assert.deepEqual(ro2.els, [], "a closed pane is still watched");
});

test("a live render never reads scrollTop before its own write, which would force a layout", () => {
  T.setAutoscroll(pane, true);
  pane.viewH = 5 * 18;   // the rows overflow it, so only the live check stands before the read
  const log = [];
  let top = pane.scrollEl.scrollTop;
  Object.defineProperty(pane.scrollEl, "scrollTop", { configurable: true,
    get() { log.push("read"); return top; }, set(v) { log.push("write"); top = v; } });
  try {
    T.render(pane);
  } finally {
    Object.defineProperty(pane.scrollEl, "scrollTop", { configurable: true, writable: true, value: top });
  }
  assert.equal(log[0], "write", log.join(","));
});
