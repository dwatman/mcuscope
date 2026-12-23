// terminal.js jumps: "show around this" on a line, the "go to" box, paging both ways from where
// they land, and the way back. The panes are built by the real createPane from index.html's own
// <template>, over a fake /lines that answers the bounds and filters it is asked for.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makeRow, FakeEl, tick } from "./dom_stub.mjs";
import { ALL_CHANS, HISTORY_PAGE, HISTORY_HOPS } from "../../mcuscope/webui/pane.js";

const env = installDom();
const tpl = readFileSync(new URL("../../mcuscope/webui/index.html", import.meta.url), "utf8")
  .match(/<template id="paneTpl">([\s\S]*?)<\/template>/)[1];
const tplRoot = new FakeEl("div");
for (const m of tpl.matchAll(/<(\w+)[^>]*\bclass="([^"]+)"[^>]*>/g)) {
  const el = new FakeEl(m[1]);
  el.className = m[2];
  const chan = /\bdata-chan="([^"]+)"/.exec(m[0]);
  if (chan) el.dataset.chan = chan[1];
  tplRoot.appendChild(el);
}
env.byId("paneTpl").content.appendChild(tplRoot);

// The capture: ids 1..dbMax, a "needle" every 1000th line, every other line on the resp channel.
let dbMax = 10000;
const captured = (id) => makeRow(id, { raw: id % 1000 ? "line " + id : "needle " + id, chan: id % 2 ? "resp" : "debug" });
let queries = [], fail = false, hold = null;
globalThis.fetch = async (url) => {
  if (!url.startsWith("/lines")) return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({}) };
  const q = new URL(url, "http://x").searchParams;
  queries.push(q);
  if (hold) await hold;
  if (fail) return { ok: false, status: 500, headers: { get: () => null }, json: async () => ({ error: "disk gone" }) };
  const lo = Number(q.get("since_id") || 0) + 1, hi = Math.min(Number(q.get("id_to") || dbMax), dbMax);
  const limit = Number(q.get("limit")), re = q.has("match") ? new RegExp(q.get("match")) : null;
  const chans = q.getAll("chan"), since = Number(q.get("since_ts") || -Infinity);
  const lines = [], asc = q.get("order") === "asc";
  for (let i = 0; i <= hi - lo && lines.length <= limit; i++) {
    const row = captured(asc ? lo + i : hi - i);
    if (row.ts <= since || (re && !re.test(row.raw)) || (chans.length && !chans.includes(row.chan))) continue;
    lines.push(row);
  }
  return { ok: true, status: 200, headers: { get: () => null },
           json: async () => ({ lines: lines.slice(0, limit), truncated: lines.length > limit }) };
};

const { state, buffer, hooks } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
const errors = [];
hooks.reportError = (m) => errors.push(m);
state.knownAliases = ["p1"];
T.initTerminal();

// One pane over the last 1000 captured lines, live, under `cfg`'s filters.
function setup({ regex = "", channels = ALL_CHANS, max = 10000 } = {}) {
  dbMax = max; queries = []; fail = false; hold = null; errors.length = 0;
  buffer.length = 0;
  for (let id = max - 999; id <= max; id++) buffer.push(captured(id));
  state.maxId = max;
  const pane = T.panes[0];
  T.resetHistory(pane);
  pane.autoscroll = true; pane.clearId = 0; pane.frozenRows = null; pane.queue.length = 0;
  pane.canFilter = null; pane.canFilterPort = null; pane.canFilterPrev = null;
  pane.port = "all"; pane.data = true; pane.channels = new Set(channels);
  pane.matchInput.value = regex;
  T.applyRegex(pane, regex);
  T.rebuild(pane);
  return pane;
}
const ids = (pane) => pane.rows.map((r) => r.id);
const span = (pane) => [pane.rows[0].id, pane.rows.at(-1).id];
const contiguous = (pane) => pane.rows.every((r, i) => !i || r.id === pane.rows[i - 1].id + 1);
const stored = () => JSON.parse(env.localStorage.getItem("termState")).panes[0];

test("show around this shows the unfiltered neighbours of a filtered hit, and pages both ways", async () => {
  const pane = setup({ regex: "needle" });
  T.setAutoscroll(pane, false);
  const row = await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(row.id, 5000);
  assert.equal(pane.markId, 5000, "and it is marked");
  const marked = pane.vlist.children.filter((ln) => ln.classList.contains("sought"));
  assert.deepEqual(marked.map((ln) => ln.__row.id), [5000], "that line and no other");
  assert.equal(pane.scrollEl.scrollTop, (HISTORY_PAGE + 0.5) * 18 - 150, "in the middle of a 300 px view");
  assert.equal(pane.matchInput.value, "", "the regex is off, and the box says so");
  assert.deepEqual(span(pane), [5000 - HISTORY_PAGE, 5000 + HISTORY_PAGE - 1]);
  assert.ok(contiguous(pane), "every neighbour, no hole");

  await T.loadHistory(pane);
  assert.equal(pane.rows[0].id, 5000 - 2 * HISTORY_PAGE);
  await T.loadNewer(pane);
  assert.equal(pane.rows.at(-1).id, 5000 + 2 * HISTORY_PAGE - 1);
  assert.ok(contiguous(pane), "the pages join");
});

test("back returns to the filtered view as it was, and a live pane goes live again", async () => {
  const pane = setup({ regex: "needle", channels: ["debug"] });
  T.setAutoscroll(pane, false);
  pane.scrollEl.scrollTop = 36;
  const before = ids(pane);
  await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(pane.channels.size, ALL_CHANS.length);
  assert.equal(pane.backBtn.hidden, false);
  pane.backBtn.emit("click");
  assert.deepEqual(ids(pane), before);
  assert.equal(pane.scrollEl.scrollTop, 36);
  assert.equal(pane.regexSrc, "needle");
  assert.equal(pane.matchInput.value, "needle");
  assert.deepEqual([...pane.channels], ["debug"]);
  assert.equal(pane.markId, null);
  assert.equal(pane.backBtn.hidden, true);
  assert.equal(pane.autoscroll, false, "it was paused");

  T.setAutoscroll(pane, true);
  await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(pane.autoscroll, false, "a jump pauses");
  T.seekBack(pane);
  assert.equal(pane.autoscroll, true, "and back undoes that too");
});

test("back undoes a filter set during the jump, while latest keeps it", async () => {
  for (const [leave, regex] of [[(p) => T.seekBack(p), "needle"], [(p) => T.setAutoscroll(p, true), "line 99"]]) {
    const pane = setup({ regex: "needle" });
    await T.seekPane(pane, { id: 5000 }, true);
    pane.matchInput.value = "line 99";
    T.applyRegex(pane, "line 99");
    T.rebuild(pane);
    await tick();
    leave(pane);
    assert.equal(pane.seek, null);
    assert.equal(pane.markId, null);
    assert.equal(pane.regexSrc, regex);
    assert.ok(pane.rows.every((r) => r.raw.startsWith(regex)));
  }
});

test("a filter change in a jump asks the capture again around the same line", async () => {
  const pane = setup();
  await T.seekPane(pane, { id: 5000 });
  T.applyRegex(pane, "needle");
  T.rebuild(pane);
  await tick();
  assert.deepEqual(ids(pane).slice(0, 3), [1000, 2000, 3000]);
  assert.equal(pane.markId, 5000);
});

test("a jump's filters are not what the page stores", async () => {
  const pane = setup({ regex: "needle", channels: ["debug"] });
  await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(stored().regex, "needle");
  assert.deepEqual(stored().channels, ["debug"]);
});

test("a time lands on the first line at or after it, under the pane's own filters", async () => {
  const pane = setup();
  assert.equal((await T.seekPane(pane, { ts: captured(5000).ts })).id, 5000, "the exact time is included");
  assert.equal((await T.seekPane(pane, { ts: captured(5000).ts + 0.0005 })).id, 5001);
  T.applyRegex(pane, "needle");
  assert.equal((await T.seekPane(pane, { ts: captured(5001).ts })).id, 6000, "the next line the filter lets through");
  assert.equal(pane.regexSrc, "needle", "only show-around takes filters off");
  assert.equal((await T.seekPane(pane, { ts: 9e9 })).id, 10000, "past the end: the last one");
  assert.equal((await T.seekPane(pane, { ts: 1 })).id, 1000, "before the start: the first");
});

test("the go-to box moves every pane and is left with where they landed", async () => {
  const pane = setup();
  const box = env.byId("gotoTime");
  T.setAutoscroll(pane, true);
  box.value = "#5000";
  await T.goTo(box);
  for (const p of T.panes) assert.equal(p.markId, 5000);
  assert.match(box.value, /^1970-01-0\d \d\d:\d\d:\d\d\.\d{3}$/);
  box.value = "soon";
  await T.goTo(box);
  assert.ok(box.classList.contains("invalid"));
  assert.equal(pane.markId, 5000, "a refused entry moves nothing");
  box.value = "#6000";
  await T.goTo(box);
  assert.ok(!box.classList.contains("invalid"));
});

test("the bottom of a jump loads newer lines and never resumes the pane", async () => {
  const pane = setup();
  await T.seekPane(pane, { id: 5000 });
  const sc = pane.scrollEl;
  pane.selfScroll = false;
  sc.scrollHeight = pane.rows.length * 18;
  sc.scrollTop = sc.scrollHeight - sc.clientHeight;
  sc.emit("scroll");
  await tick();
  assert.equal(pane.autoscroll, false);
  assert.equal(pane.rows.at(-1).id, 5000 + 2 * HISTORY_PAGE - 1);
});

test("paging down stops at the line the pane was paused on", async () => {
  const pane = setup();
  T.setAutoscroll(pane, false);
  dbMax = 10500; state.maxId = 10500;
  await T.seekPane(pane, { id: 9900 });
  while (pane.seek.newerNext !== null) await T.loadNewer(pane);
  assert.equal(pane.rows.at(-1).id, 10000);
});

test("a jump past the pause moves the pause to now, and back keeps the lines between", async () => {
  const pane = setup();
  T.setAutoscroll(pane, false);
  for (let id = 10001; id <= 10500; id++) buffer.push(captured(id));
  dbMax = 10500; state.maxId = 10500;
  assert.equal((await T.seekPane(pane, { id: 10400 })).id, 10400);
  assert.equal(pane.frozenId, 10500);
  T.seekBack(pane);
  assert.deepEqual(span(pane), [9001, 10500]);
  assert.ok(contiguous(pane), "nothing is missing between the two pauses");
  assert.equal(pane.pending, 0);
});

// A stream that went on after the pause: 500 more lines in the capture and the shared buffer.
function arrive() {
  for (let id = 10001; id <= 10500; id++) buffer.push(captured(id));
  dbMax = 10500; state.maxId = 10500;
}

test("moving the pause in a second jump keeps the lines the pane had loaded, and its place", async () => {
  const pane = setup({ regex: "needle" });
  T.setAutoscroll(pane, false);
  await T.loadHistory(pane);
  assert.deepEqual(span(pane), [1000, 10000], "paged down to the start of the capture");
  pane.scrollEl.scrollTop = 36;
  await T.seekPane(pane, { id: 400 });
  arrive();
  await T.seekPane(pane, { id: 10400 });
  assert.equal(pane.frozenId, 10500);
  T.seekBack(pane);
  assert.deepEqual(span(pane), [1000, 10000]);
  assert.equal(pane.scrollEl.scrollTop, 36);
});

test("a time decides whether the pause moves: only one past the newest line drawn does it", async () => {
  const pane = setup();
  T.setAutoscroll(pane, false);
  arrive();
  await T.seekPane(pane, { ts: captured(9990).ts });
  assert.equal(pane.frozenId, 10000);
  assert.equal(pane.pending, 500, "what arrived since is still counted as new");
  assert.equal((await T.seekPane(pane, { ts: captured(10200).ts })).id, 10200);
  assert.equal(pane.frozenId, 10500);
});

test("a jump back in time from a cleared pane leaves its pause alone", async () => {
  const pane = setup();
  pane.clearId = 10000;
  T.rebuild(pane);
  T.setAutoscroll(pane, false);
  arrive();
  await T.seekPane(pane, { ts: captured(5000).ts });
  assert.equal(pane.frozenId, 10000);
  T.seekBack(pane);
  assert.equal(pane.rows.length, 0);
  assert.equal(pane.pending, 500);
});

test("the lines counted as new follow the filters shown", async () => {
  const pane = setup({ channels: ["debug"] });
  T.setAutoscroll(pane, false);
  arrive();
  await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(pane.pending, 500);
  T.seekBack(pane);
  assert.equal(pane.pending, 250);
});

test("a daemon that refuses the pattern still lands on the first match after the time", async () => {
  const pane = setup();
  T.applyRegex(pane, "line (4990|5600)$");
  const real = globalThis.fetch;
  globalThis.fetch = (url) => (url.includes("match=")
    ? Promise.resolve({ ok: false, status: 400, headers: { get: () => null }, json: async () => ({ error: "bad match regex" }) })
    : real(url));
  try {
    assert.equal((await T.seekPane(pane, { id: 5000 })).id, 5600);
    assert.deepEqual(ids(pane), [4990, 5600]);
    assert.equal(pane.newerBtn.hidden, false, "two rows do not scroll: the button is the only way down");
  } finally { globalThis.fetch = real; }
});

test("a walk down that matches nothing stops, says so, and goes on when asked", async () => {
  const pane = setup({ max: 10000 });
  T.applyRegex(pane, "line 5001$");
  pane.regexSrc = "line 5001$";
  // The daemon filters too, so pages the pane empties need a pattern it refuses: drop `match`.
  const real = globalThis.fetch;
  globalThis.fetch = (url) => (url.includes("match=")
    ? Promise.resolve({ ok: false, status: 400, headers: { get: () => null }, json: async () => ({ error: "bad match regex" }) })
    : real(url));
  try {
    await T.seekPane(pane, { id: 5001 });
    assert.deepEqual(ids(pane), [5001]);
    await T.loadNewer(pane);
    assert.equal(pane.seek.newerMiss, HISTORY_HOPS * HISTORY_PAGE);
    assert.equal(pane.newerBtn.hidden, false);
    const from = pane.seek.newerNext;
    pane.newerBtn.emit("click");
    await tick();
    assert.equal(pane.seek.newerNext, from + HISTORY_HOPS * HISTORY_PAGE);
  } finally { globalThis.fetch = real; }
});

test("a jump reaches lines from before a clear, and back does not bring them", async () => {
  const pane = setup();
  pane.clearId = 9500;
  T.rebuild(pane);
  T.setAutoscroll(pane, false);
  await T.seekPane(pane, { id: 9400 });
  await T.loadHistory(pane);
  assert.equal(pane.markId, 9400);
  assert.ok(pane.rows[0].id < 9400 - HISTORY_PAGE);
  T.seekBack(pane);
  assert.equal(pane.rows[0].id, 9501);
});

test("clearing a pane in a jump ends it and puts its filters back", async () => {
  const pane = setup({ regex: "needle" });
  await T.seekPane(pane, { id: 5000 }, true);
  pane.el.querySelector(".clear").emit("click");
  assert.equal(pane.seek, null);
  assert.equal(pane.rows.length, 0);
  assert.equal(pane.regexSrc, "needle");
});

test("an answer for a jump the pane has left is dropped", async () => {
  const pane = setup();
  let release;
  hold = new Promise((r) => { release = r; });
  const p = T.seekPane(pane, { id: 5000 });
  await tick();
  T.seekBack(pane);
  const before = ids(pane);
  release(); hold = null;
  assert.equal(await p, null);
  assert.deepEqual(ids(pane), before);
  assert.equal(pane.seek, null);
});

test("a jump that fails says so and leaves the pane where it was", async () => {
  const pane = setup({ regex: "needle" });
  T.setAutoscroll(pane, false);
  const before = ids(pane);
  fail = true;
  assert.equal(await T.seekPane(pane, { id: 5000 }, true), null);
  assert.deepEqual(ids(pane), before);
  assert.equal(pane.regexSrc, "needle");
  assert.match(errors[0], /^jump failed: .*disk gone/);
});

test("a failed jump puts a live pane back live, and a jumping one back in its place", async () => {
  const pane = setup();
  fail = true;
  await T.seekPane(pane, { id: 5000 });
  assert.equal(pane.autoscroll, true);

  T.setAutoscroll(pane, false);
  pane.scrollEl.scrollTop = 1800;
  fail = false;
  await T.seekPane(pane, { id: 5000 });
  fail = true;
  await T.seekPane(pane, { id: 6000 });
  assert.equal(pane.seek, null);
  assert.equal(pane.scrollEl.scrollTop, 1800);
});

test("a late answer does not write over what was typed in the go-to box since", async () => {
  setup();
  const box = env.byId("gotoTime");
  let release;
  hold = new Promise((r) => { release = r; });
  box.value = "#5000";
  const p = T.goTo(box);
  box.value = "14:0";
  release(); hold = null;
  await p;
  assert.equal(box.value, "14:0");
});

test("pause-all during a jump is kept by back", async () => {
  const pane = setup();
  await T.seekPane(pane, { id: 5000 });
  await T.seekPane(pane, { id: 6000 });
  T.setAutoscroll(pane, false);   // what pause-all calls on every pane
  T.seekBack(pane);
  assert.equal(pane.autoscroll, false);
});

test("DATA ticked during a jump is kept on resume", async () => {
  const pane = setup({ channels: ["debug"] });
  pane.data = false;
  await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(pane.dataEl.hidden, false, "the data lines left out between the neighbours are announced");
  pane.data = true;
  T.setAutoscroll(pane, true);
  assert.equal(pane.data, true);
  assert.deepEqual([...pane.channels].sort(), ["debug", "event"]);
});

test("a pattern typed just before a jump is in force on the way back", async () => {
  const pane = setup();
  pane.matchInput.value = "needle";
  pane.matchInput.emit("input");
  await T.seekPane(pane, { id: 5000 });
  T.seekBack(pane);
  assert.ok(pane.rows.length && pane.rows.every((r) => r.raw.startsWith("needle")));
});

test("a port picked during a jump is undone by back", async () => {
  const pane = setup();
  await T.seekPane(pane, { id: 5000 });
  pane.port = "p1";
  T.rebuild(pane);
  await tick();
  T.seekBack(pane);
  assert.equal(pane.port, "all");
});

test("a CAN id click ends the jump, and unfilter does when it has something to undo", async () => {
  const pane = setup({ regex: "needle" });
  await T.seekPane(pane, { id: 5000 }, true);
  T.filterPaneTo("^!can");
  assert.equal(pane.seek, null);
  assert.equal(pane.canFilterPrev.regex, "needle", "what unfilter returns to is the pane's own");

  await T.seekPane(pane, { id: 5000 }, true);
  T.filterPaneTo("");
  assert.equal(pane.seek, null);
  assert.equal(pane.regexSrc, "needle");

  T.filterPaneTo("^!can");
  await T.seekPane(pane, { id: 5000 }, true);
  T.applyRegex(pane, "line 5");
  T.rebuild(pane);
  await tick();
  T.filterPaneTo("");
  assert.notEqual(pane.seek, null, "the user's own pattern stands, and the jump with it");
  assert.equal(pane.regexSrc, "line 5");
});

test("a repaint from the shared buffer leaves a jump's rows alone, cleared ones too", async () => {
  const pane = setup();
  pane.clearId = 9500;
  T.rebuild(pane);
  await T.seekPane(pane, { id: 5000 });
  const before = ids(pane);
  T.refresh(pane);
  assert.deepEqual(ids(pane), before);
});

test("a clear stores the filters it puts back", async () => {
  const pane = setup({ regex: "needle" });
  for (const clear of [() => pane.el.querySelector(".clear").emit("click"), () => env.byId("clearAllBtn").emit("click")]) {
    pane.clearId = 0;
    await T.seekPane(pane, { id: 5000 }, true);
    T.applyRegex(pane, "mine");
    clear();
    assert.equal(pane.seek, null);
    assert.equal(stored().regex, "mine");
    T.applyRegex(pane, "needle");
  }
});

test("a pane added during a jump gets the pane's own filters", async () => {
  const pane = setup({ regex: "needle", channels: ["debug"] });
  await T.seekPane(pane, { id: 5000 }, true);
  const n = T.panes.length;
  env.byId("addPaneBtn").emit("click");
  const added = T.panes[n];
  assert.equal(added.regexSrc, "needle");
  assert.deepEqual([...added.channels], ["debug"]);
  added.el.querySelector(".closepane").emit("click");
  assert.equal(T.panes.length, n);
});

test("Enter in the go-to box and a click on show around both jump", async () => {
  const pane = setup({ regex: "needle" });
  const box = env.byId("gotoTime");
  box.value = "#5000";
  box.emit("keydown", { key: "Enter", preventDefault() {} });
  await tick();
  assert.equal(pane.markId, 5000);
  assert.equal(pane.regexSrc, "needle");
  const ln = pane.vlist.children.find((l) => l.__row && l.__row.id === 6000);
  pane.scrollEl.emit("mousemove", { target: ln, clientX: 0, clientY: 0 });
  pane.aroundBtn.emit("click");
  await tick();
  assert.equal(pane.markId, 6000);
  assert.equal(pane.regexSrc, "");
});

test("a page down that answers after the jump is left is dropped", async () => {
  const pane = setup();
  T.setAutoscroll(pane, false);
  const before = ids(pane);
  await T.seekPane(pane, { id: 5000 });
  let release;
  hold = new Promise((r) => { release = r; });
  const p = T.loadNewer(pane);
  await tick();
  T.seekBack(pane);
  release(); hold = null;
  await p;
  assert.deepEqual(ids(pane), before);
});

test("an answer for one jump does not land in the next", async () => {
  const pane = setup();
  let release;
  const slow = new Promise((r) => { release = r; });
  hold = slow;
  const first = T.seekPane(pane, { id: 3000 });
  await tick();
  hold = null;
  await T.seekPane(pane, { id: 5000 });
  hold = slow;
  const down = T.loadNewer(pane);
  await tick();
  hold = null;
  await T.seekPane(pane, { id: 7000 });
  release();
  await Promise.all([first, down]);
  assert.equal(pane.markId, 7000);
  assert.deepEqual(span(pane), [7000 - HISTORY_PAGE, 7000 + HISTORY_PAGE - 1]);
});

test("back never joins lines across a stretch the page no longer holds", async () => {
  const pane = setup();
  T.setAutoscroll(pane, false);
  buffer.length = 0;   // the ring turned over during the pause
  for (let id = 11001; id <= 12000; id++) buffer.push(captured(id));
  dbMax = 12000; state.maxId = 12000;
  await T.seekPane(pane, { id: 11500 });
  T.seekBack(pane);
  assert.deepEqual(span(pane), [11001, 12000]);
  assert.ok(contiguous(pane));
});

test("the pages of a jump and of the pane's history keep their tick estimates when the pause moves", async () => {
  const pane = setup();
  T.setAutoscroll(pane, false);
  const { map } = pane.frozenAnchors;
  map.set("p1", [{ id: 8000, ts: 1008, tick: 77 }]);   // as a history page leaves one
  arrive();
  await T.seekPane(pane, { id: 10400 });
  assert.deepEqual((pane.frozenAnchors.map.get("p1") || []).map((x) => x.tick), [77]);
});

test("the footer of a jump counts its own lines, not the page's", async () => {
  const pane = setup({ regex: "needle" });
  await T.seekPane(pane, { id: 5000 });
  assert.equal(pane.shownEl.textContent, "10 lines");
});

test("the hover button is offered on a captured line of a pane that leaves lines out, and nowhere else", () => {
  const pane = setup({ regex: "needle" });
  const over = (row) => {
    const ln = new FakeEl("div");
    ln.className = "ln"; ln.__row = row;
    pane.scrollEl.emit("mousemove", { target: ln, clientX: 0, clientY: 0 });
    return pane.aroundBtn.parentNode === ln;
  };
  assert.equal(over(captured(5000)), true);
  assert.equal(over({ ...captured(5000), chan: "gap" }), false, "a divider is not a line");
  T.applyRegex(pane, "");
  assert.equal(over(captured(5000)), false, "nothing is hidden around it");
  pane.channels = new Set(["debug"]);
  assert.equal(over(captured(5000)), true);
  pane.scrollEl.emit("mouseleave");
  assert.equal(pane.aroundBtn.parentNode, null);
});

test("the go-to box puts back the filters show around took off", async () => {
  const pane = setup({ regex: "needle", channels: ["debug"] });
  await T.seekPane(pane, { id: 5000 }, true);
  assert.equal(pane.matchInput.value, "");
  const box = env.byId("gotoTime");
  box.value = "#2500";
  await T.goTo(box);
  assert.equal(pane.matchInput.value, "needle", "each pane goes there under its own filters");
  assert.deepEqual([...pane.channels], ["debug"]);
  assert.equal(pane.markId, 3000, "the first line after it that they let through");
  T.seekBack(pane);
  assert.equal(pane.matchInput.value, "needle");
});

test("a fill nobody asked for fails in silence, a page the user asked for does not", async () => {
  const pane = setup({ regex: "needle" });
  fail = true;
  await T.fillPane(pane);
  assert.ok(queries.length, "it did ask");
  assert.deepEqual(errors, []);
  T.setAutoscroll(pane, false);
  await T.loadHistory(pane);
  assert.equal(errors.length, 1);
});
