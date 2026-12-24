// terminal.js: the pane filter and the rebuild-from-buffer projection.
//
// A pane is a filtered projection of the one shared buffer, so `matches` decides what every
// pane shows and `rebuild` is what re-derives it after a filter change, a resume, or a
// backfill. The timestamp column (fmtTs) is read back off the rendered rows.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };

const { state, buffer, noteRowTick } = await import(webuiUrl("state.js"));
const { scheduleResizeRedraw } = await import(webuiUrl("plots.js"));
await import(webuiUrl("can.js"));   // publishes the !can tick lineTick reads
const { matches, rebuild, render, updateJump, VIEW_MAX, panes, scheduleFlush,
        applyRegex, refillRegexBudget, REGEX_BUDGET_MS } =
  await import(webuiUrl("terminal.js"));

const row = (over) => makeRow(1, over);

test("matches applies the port, channel and regex filters", () => {
  const pane = makePane();
  assert.equal(matches(pane, row({ port: "p1" })), true);
  assert.equal(matches(pane, row({ port: "p9" })), true, "port 'all' takes every port");

  pane.port = "p1";
  assert.equal(matches(pane, row({ port: "p1" })), true);
  assert.equal(matches(pane, row({ port: "p9" })), false);
  // The daemon's own rows (a session boundary, `mcu mark` with no port), as `port=p1` reads them.
  assert.equal(matches(pane, row({ port: "", chan: "marker" })), true);
  assert.equal(matches(pane, row({ port: "", chan: "sys" })), true);
  pane.channels.delete("marker");
  assert.equal(matches(pane, row({ port: "", chan: "marker" })), false, "the channel filter still applies");

  pane.port = "all";
  pane.channels = new Set(["resp", "event"]);
  assert.equal(matches(pane, row({ chan: "resp" })), true);
  assert.equal(matches(pane, row({ chan: "debug" })), false);

  pane.channels = new Set(["debug"]);
  pane.regex = /^ready/;
  assert.equal(matches(pane, row({ raw: "ready to go" })), true);
  assert.equal(matches(pane, row({ raw: "not ready" })), false);
  pane.regex = null;
  assert.equal(matches(pane, row({ raw: "not ready" })), true);
});

test("rebuild re-derives the pane from the shared buffer", () => {
  buffer.length = 0;
  for (let i = 1; i <= 10; i++) {
    buffer.push(makeRow(i, { port: i % 2 ? "p1" : "p2", chan: i > 8 ? "resp" : "debug" }));
  }
  const pane = makePane({ port: "p1" });
  rebuild(pane);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 3, 5, 7, 9]);

  pane.regex = /line (3|9)/;
  rebuild(pane);
  assert.deepEqual(pane.rows.map((r) => r.id), [3, 9]);

  pane.regex = null;
  pane.clearId = 5;
  rebuild(pane);
  assert.deepEqual(pane.rows.map((r) => r.id), [7, 9], "rows up to clearId stay cleared");
});

test("rebuild trims to VIEW_MAX and clears the pending count", () => {
  buffer.length = 0;
  for (let i = 1; i <= VIEW_MAX + 250; i++) buffer.push(makeRow(i));
  const pane = makePane({ pending: 42 });
  rebuild(pane);
  assert.equal(pane.rows.length, VIEW_MAX);
  assert.equal(pane.rows[0].id, 251, "the trim must drop the oldest rows");
  assert.equal(pane.rows.at(-1).id, VIEW_MAX + 250);
  assert.equal(pane.pending, 0, "the backlog is folded into rows, so the counter resets");
});

test("rebuild does not resume a paused pane", () => {
  buffer.length = 0;
  buffer.push(makeRow(1));
  const pane = makePane({ autoscroll: false });
  rebuild(pane);
  assert.equal(pane.autoscroll, false, "re-filtering must never un-pause a pane");
  assert.equal(pane.selfScroll, false, "nothing moved the offset, so no scroll event comes to clear a mark");
});

test("the jump button counts what arrived while paused", () => {
  const pane = makePane({ autoscroll: false, pending: 0 });
  updateJump(pane);
  assert.equal(pane.jumpBtn.textContent, "↓ latest");
  pane.pending = 7;
  updateJump(pane);
  assert.equal(pane.jumpBtn.textContent, "↓ 7 new");
});

// Read the rendered rows back: each is a .ln div of [ts, port-tag, tag, msg] spans.
function renderRows(pane) {
  render(pane);
  return pane.vlist.children.map((ln) => ({
    cls: ln.className,
    parts: ln.children.map((s) => s.textContent),
  }));
}

test("the timestamp column follows the shared time mode", () => {
  buffer.length = 0;
  const pane = makePane();
  pane.rows = [
    makeRow(1, { ts: 1000, chan: "event", raw: "!can 500 - 100 -" }),
    makeRow(2, { ts: 1002.25, chan: "debug", raw: "plain line" }),
  ];
  state.anchorTs = 1000;
  state.anchorTick = 500;

  state.timeMode = "rel";
  assert.deepEqual(renderRows(pane).map((r) => r.parts[0]), ["0.000s", "2.250s"]);

  state.timeMode = "tick";
  assert.deepEqual(renderRows(pane).map((r) => r.parts[0]), ["0", "~-"],
    "a line with no tick and no anchor reads '~-', not as zero");
  noteRowTick(pane.rows[0]);
  assert.deepEqual(renderRows(pane).map((r) => r.parts[0]), ["0", "~2250"],
    "with its port's tick line as anchor it reads that tick plus the host gap, marked '~'");

  state.timeMode = "host";
  const d = new Date(1002.25 * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  assert.equal(renderRows(pane)[1].parts[0],
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.250`);
  state.timeMode = "host";
});

test("a row renders its port, channel tag and text, and an ERR response is flagged", () => {
  const pane = makePane();
  pane.rows = [
    makeRow(1, { chan: "resp", raw: "<1 ERR 3 bad args" }),
    makeRow(2, { chan: "resp", raw: "<2 OK" }),
    makeRow(3, { chan: "marker", raw: "!m @99 boot done" }),
  ];
  state.knownAliases = ["p1", "p2"];   // the port tag only tells two or more ports apart
  const out = renderRows(pane);
  state.knownAliases = [];
  assert.equal(out[0].cls, "ln resp err");
  assert.deepEqual(out[0].parts.slice(1), ["p1", "resp", "<1 ERR 3 bad args"]);
  assert.equal(out[1].cls, "ln resp", "an OK response is not an error");
  assert.equal(out[2].cls, "ln marker");
  assert.equal(out[2].parts[1], "marker: boot done", "the wire prefix belongs in the tick column");
});

test("render only builds the visible window", () => {
  const pane = makePane();
  pane.rows = Array.from({ length: 2000 }, (_, i) => makeRow(i + 1));
  render(pane);
  assert.ok(pane.vlist.children.length < 100,
    `virtualizer built ${pane.vlist.children.length} rows for a 300px pane`);
  assert.equal(pane.winLast, 2000, "an autoscrolling pane renders the newest rows");
  assert.equal(pane.shownEl.textContent, "2000 lines");
  assert.equal(pane.vlist.style.paddingTop, `${pane.winFirst * 18}px`);
  assert.equal(pane.vlist.style.paddingBottom, "0px");
});

// The daemon caps the pattern length AND passes timeout= to `regex`; the web UI is the third
// client of this grammar and had only the cap. A 6-character pattern passes the cap and
// backtracks for tens of seconds per line, per keystroke, freezing the box that would undo it.
// JS has no regex timeout, so the budget below is the guard: a bounded hiccup, then the
// pattern is dropped, said so, and never run again.
const EVIL = "(a+)+$";
const EVIL_LINE = "a".repeat(26) + "b";   // ~1 s per test() against EVIL, well past the budget

test("a pattern that blows the matching budget is dropped, and the pane says so", () => {
  buffer.length = 0;
  for (let i = 1; i <= 20; i++) buffer.push(makeRow(i, { raw: EVIL_LINE }));
  const pane = makePane();
  applyRegex(pane, EVIL);
  assert.ok(pane.regex, "the pattern is inside MAX_MATCH_LEN, so it does arm");

  // Counted, not timed: how long one evil match takes is the runner's business (26 s on the
  // Windows CI leg against ~1 s here, which failed a `spent < 20 s` bound that was measuring
  // the machine). What the guard promises is that the buffer is not matched through - one
  // row's hiccup, then the pattern is gone.
  let evilMatches = 0;
  const realTest = RegExp.prototype.test;
  RegExp.prototype.test = function (s) {
    if (this.source === EVIL) evilMatches++;
    return realTest.call(this, s);
  };
  try {
    rebuild(pane);
  } finally {
    RegExp.prototype.test = realTest;
  }

  assert.equal(evilMatches, 1, `the whole buffer was still matched (${evilMatches} rows)`);
  assert.equal(pane.regex, null, "the pattern must be dropped, not left to freeze the tab");
  assert.equal(pane.matchInput.classList.contains("invalid"), true);
  assert.match(pane.matchInput.title, /UNFILTERED/,
    "an unfiltered view must never be shown as though it were the filtered one");
  assert.equal(pane.rows.length, 20,
    "the dropped pattern must leave a whole view, not a half-filtered one");
});

test("a dropped pattern is never armed again", () => {
  const pane = makePane();
  applyRegex(pane, EVIL);
  refillRegexBudget(pane);
  matches(pane, makeRow(1, { raw: EVIL_LINE }));   // one live row: one episode, one hiccup
  assert.equal(pane.regex, null);

  applyRegex(pane, EVIL);
  assert.equal(pane.regex, null, "re-typing the same pattern must not re-run it");
  assert.equal(pane.matchInput.classList.contains("invalid"), true);

  applyRegex(pane, "^line");
  assert.ok(pane.regex, "a different pattern still arms");
  assert.equal(pane.matchInput.classList.contains("invalid"), false);
  assert.equal(pane.regexBudget, REGEX_BUDGET_MS, "arming refills the budget");
});

test("an ordinary pattern's per-row cost cannot accumulate into a false drop", () => {
  const pane = makePane();
  applyRegex(pane, "^line");
  for (let i = 0; i < 50000; i++) {
    refillRegexBudget(pane);                 // api.js does this per live row
    matches(pane, makeRow(i, { raw: "line " + i }));
  }
  assert.ok(pane.regex, "a cheap pattern must survive any number of rows");
  assert.equal(pane.matchInput.classList.contains("invalid"), false);
});

// A rebuild re-derives rows from the shared buffer, which already holds anything still sitting
// in the pane's queue. Leaving the queue alone let the next flush append those rows a second
// time, so a backfill landing mid-stream duplicated lines in the terminal.
test("rebuild drops queued rows the new row set already contains", async () => {
  buffer.length = 0;
  for (let i = 1; i <= 5; i++) buffer.push(makeRow(i));
  const pane = makePane();
  panes.push(pane);
  pane.queue.push(buffer[3], buffer[4]);   // queued by the live path, not yet flushed

  rebuild(pane);
  assert.equal(pane.queue.length, 0, "the rebuild folded these rows in already");

  scheduleFlush();
  await tick(60);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2, 3, 4, 5],
    "a flush after a rebuild must not append the queued rows twice");
});

// A flush that merely slides the autoscroll window forward reuses the rows already rendered:
// the whole screenful was rebuilt (replaceChildren) about 30 times a second, which is the most
// expensive thing the terminal does at a high line rate. Anything else - a scroll jump, a
// rebuild, a time-mode change - still rebuilds, because those rows need different markup.
test("a forward flush appends the new rows instead of rebuilding the window", async () => {
  buffer.length = 0;
  const pane = makePane();
  panes.push(pane);
  pane.rows = Array.from({ length: 100 }, (_, i) => makeRow(i + 1));
  render(pane);
  const before = [...pane.vlist.children];
  const firstBefore = pane.winFirst;
  const newest = before.at(-1);
  assert.equal(newest.__row.id, 100);

  const added = Array.from({ length: 5 }, (_, i) => makeRow(101 + i));
  for (const r of added) pane.queue.push(r);
  scheduleFlush();
  await tick(60);

  const after = [...pane.vlist.children];
  assert.equal(after.length, before.length, "the window size is unchanged");
  assert.equal(pane.winFirst, firstBefore + 5, "the window slid forward by the five new rows");
  assert.equal(after[0].__row.id, pane.rows[pane.winFirst].id);
  assert.equal(after.at(-1).__row.id, 105);
  assert.equal(after.at(-1).children.at(-1).textContent, "line 105");
  assert.equal(after[after.indexOf(newest)], newest, "the retained rows must be the SAME elements");
  assert.ok(after.indexOf(newest) >= 0, "row 100 was rebuilt instead of being kept");
  assert.equal(pane.vlist.style.paddingTop, `${pane.winFirst * 18}px`);
  assert.equal(pane.vlist.style.paddingBottom, "0px");
  assert.deepEqual(after.map((el) => el.__row.id),
                   pane.rows.slice(pane.winFirst, pane.winLast).map((r) => r.id),
                   "the rendered window must match the row window exactly");
  panes.splice(panes.indexOf(pane), 1);
});

// The fast path must never survive a change to what a rendered row looks like.
test("a time-mode change rebuilds the window rather than reusing it", () => {
  const pane = makePane();
  pane.rows = Array.from({ length: 40 }, (_, i) => makeRow(i + 1, { ts: 1000 + i }));
  state.timeMode = "host";
  render(pane);
  const before = [...pane.vlist.children];
  state.timeMode = "rel";
  state.anchorTs = 1000;
  render(pane);
  const after = [...pane.vlist.children];
  assert.notEqual(after.at(-1), before.at(-1), "the rows carry a different timestamp column now");
  assert.match(after.at(-1).children[0].textContent, /s$/);
  state.timeMode = "host";
});


test("a resize-driven redraw drops the cached pane height", () => {
  // pane.viewH was invalidated on window.resize alone, but the sidebar divider drag and a
  // wrapping toolbar change pane height with no resize event: the stale-small cache then
  // rendered too few rows and left a blank strip under the last one.
  const pane = makePane();
  pane.viewH = 240;
  panes.push(pane);
  try {
    scheduleResizeRedraw();
    env.frames.splice(0).forEach((fn) => fn());
    assert.equal(pane.viewH, 0, "the cached scrollback height survived a resize redraw");
  } finally {
    panes.splice(panes.indexOf(pane), 1);
  }
});

// The identity check in shiftWindow exists for exactly this case, and the happy slide above
// cannot see it: a VIEW_MAX trim renumbers the whole row array, so index bookkeeping alone
// says "the window did not move" while every element now stands for a different row.
test("a flush across a VIEW_MAX trim must not leave the old rows on screen", async () => {
  buffer.length = 0;
  const pane = makePane();
  panes.push(pane);
  pane.rows = Array.from({ length: VIEW_MAX }, (_, i) => makeRow(i + 1));
  render(pane);
  const firstBefore = pane.winFirst;

  for (let i = 0; i < 5; i++) pane.queue.push(makeRow(VIEW_MAX + 1 + i));
  scheduleFlush();
  await tick(60);

  assert.equal(pane.rows.length, VIEW_MAX, "the trim must have fired, or this proves nothing");
  assert.equal(pane.rows.at(-1).id, VIEW_MAX + 5);
  assert.equal(pane.winFirst, firstBefore,
    "the trim keeps the row count, so the window indices do not move at all");
  const shown = [...pane.vlist.children];
  assert.deepEqual(shown.map((el) => el.__row.id),
                   pane.rows.slice(pane.winFirst, pane.winLast).map((r) => r.id),
                   "the rendered window is five rows stale: it was reused without checking");
  assert.equal(shown.at(-1).children.at(-1).textContent, `line ${VIEW_MAX + 5}`);
  panes.splice(panes.indexOf(pane), 1);
});
