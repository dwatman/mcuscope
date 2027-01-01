// The high-rate shed (api.js tickRate): what trips it, and what a pane shows while it holds.
//
// The rate is rows over the larger of the window's wall time and the capture-time span of its
// rows, so a backlog delivered at once after a stalled page reads as the rate it was captured
// at. While shedding, a live pane takes in the shared buffer's new rows once per window; a paused
// pane stays frozen.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

const env = installDom();

globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ lines: [] }) });

const { state, buffer } = await import(webuiUrl("state.js"));
const { panes, setAutoscroll } = await import(webuiUrl("terminal.js"));
// api.js registers exactly one interval at module scope (the rate window); the stub captures
// timers rather than arming them, so the window is closed on demand.
const before = env.intervals.length;
const { connectWs } = await import(webuiUrl("api.js"));
const rateTick = env.intervals.slice(before)[0].fn;
const warn = document.getElementById("rateWarn");

let sock = null;
let nextId = 1;
let clock = 1000;   // capture time, s
let live = null;
let paused = null;

// `count` rows captured `stepS` seconds apart, delivered in one frame.
function feed(count, stepS, over = () => ({})) {
  const rows = [];
  for (let i = 0; i < count; i++) rows.push(makeRow(nextId, { ts: (clock += stepS), ...over(nextId++) }));
  sock.onmessage({ data: JSON.stringify(rows) });
}

// The newest row the pane has taken in: rendered, or queued for the next flush (the stub holds
// the flush timer, so below the shed fed rows wait in the queue).
const lastShown = (pane) => (pane.queue.at(-1) ?? pane.rows.at(-1))?.id;

async function stream() {
  buffer.length = 0;
  state.maxId = 0;
  nextId = 1;
  clock = 1000;
  panes.length = 0;
  live = makePane({ autoscroll: true });
  paused = makePane({ autoscroll: false });
  panes.push(live, paused);
  connectWs();
  sock = env.sockets.at(-1);
  sock.onopen();
  await tick(0);
  rateTick();   // a quiet window: any shed an earlier test left latched lets go
  rateTick();   // and open a fresh one
}

test("a dense burst trips the shed and names it in the badge", async () => {
  await stream();
  feed(3000, 0.0001);   // 3000 rows captured within 0.3 s
  rateTick();
  assert.equal(warn.hidden, false, "a real flood must shed");
  assert.equal(warn.textContent, "display rate limited");
});

test("a backlog captured over 3 s and delivered at once does not trip it", async () => {
  await stream();
  feed(3000, 0.001);    // 1000 lines/s for 3 s, arriving in one frame after a stall
  rateTick();
  assert.equal(warn.hidden, true, "the stall's catch-up read as a flood by arrival time");
  assert.equal(lastShown(live), 3000, "the live pane was not fed");
});

test("while shed, a live pane shows the newest line at each window, not between", async () => {
  await stream();
  feed(3000, 0.0001);
  rateTick();
  assert.equal(warn.hidden, false, "setup: the shed did not trip");
  assert.equal(lastShown(live), 3000, "the window that tripped the shed shows its newest line");
  feed(3000, 0.0001);
  assert.equal(lastShown(live), 3000, "rows reached the pane between windows: nothing was shed");
  rateTick();
  assert.equal(warn.hidden, false, "setup: the flood is still on");
  assert.equal(lastShown(live), 6000, "the live pane went blank instead of showing the newest line");
});

test("while shed, a paused pane stays frozen", async () => {
  await stream();
  feed(10, 0.01);
  rateTick();
  const frozen = paused.rows.length;
  feed(3000, 0.0001);
  rateTick();
  assert.equal(warn.hidden, false, "setup: the shed did not trip");
  const count = paused.pending;
  feed(3000, 0.0001);
  rateTick();
  assert.equal(paused.rows.length, frozen, "the once-a-second refresh moved a paused pane");
  assert.equal(paused.pending, count, "the once-a-second refresh rebuilt a paused pane");
  assert.equal(paused.autoscroll, false);
});

test("a quiet window releases the shed and refills every pane", async () => {
  await stream();
  feed(3000, 0.0001);
  rateTick();
  feed(500, 0.0001);
  rateTick();
  assert.equal(warn.hidden, false, "setup: the shed did not hold");
  rateTick();   // nothing arrived
  assert.equal(warn.hidden, true, "the shed latched on after the flood stopped");
  assert.equal(lastShown(live), 3500);
});

test("rows counted before the tab hid do not stretch the first window after it returns", async () => {
  await stream();
  feed(10, 0.01);                // counted, then the tab hides before the window closes
  document.hidden = true;
  clock += 600;                  // ten minutes hidden
  document.hidden = false;
  document.emit("visibilitychange");
  feed(3000, 0.0001);
  rateTick();
  assert.equal(warn.hidden, false, "the pre-hide rows' capture time diluted a real flood");
});

test("a frame carrying non-row elements still measures and delivers its rows", async () => {
  await stream();
  const rows = [];
  for (let i = 0; i < 3000; i++) rows.push(makeRow(nextId++, { ts: (clock += 0.0001) }));
  sock.onmessage({ data: JSON.stringify([null, { gap: 3 }, ...rows]) });
  assert.ok(buffer.length >= 3000, "an element without a ts threw and lost the frame");
  rateTick();
  assert.equal(warn.hidden, false, "the rows beside the gap object were not measured");
});

test("while shed, a pane keeps the lines it loaded from the capture, each once and in order", async () => {
  await stream();
  live.data = false;
  panes.push(makePane());   // one that shows the samples, which is what sheds
  feed(10, 0.01);
  rateTick();
  live.rows.unshift(makeRow(-2), makeRow(-1));   // a page terminal.js fillPane loaded
  // One line of text to every hundred samples, which push the oldest text out of the buffer.
  const busy = (id) => (id % 100 ? { chan: "event", raw: "!p v=1" } : {});
  for (let w = 0; w < 3; w++) { feed(3000, 0.0001, busy); rateTick(); }
  assert.equal(warn.hidden, false, "setup: the shed did not trip");
  const ids = [...live.rows, ...live.queue].map((r) => r.id);
  assert.deepEqual(ids.slice(0, 3), [-2, -1, 1]);
  assert.ok(buffer[0].id > 1, "setup: the buffer was trimmed");
  assert.equal(ids.length, 2 + 10 + 90);
  assert.equal(ids.at(-1), 9000);
  assert.ok(ids.every((id, i) => !i || id > ids[i - 1]));
});

test("a second that outruns the buffer shows the newest lines with no hole in them", async () => {
  await stream();
  feed(3000, 0.0001);
  rateTick();
  feed(20000, 0.00001);
  rateTick();
  const ids = live.rows.map((r) => r.id);
  assert.equal(ids.at(-1), 23000);
  assert.equal(ids.at(-1) - ids[0], ids.length - 1);
});

test("a flood's end and a reconnect leave a paused pane's rows alone, and a live one's text", async () => {
  await stream();
  live.data = paused.data = false;
  panes.push(makePane());   // one that shows the samples, which is what sheds
  feed(10, 0.01);
  for (const p of [live, paused]) p.rows = [makeRow(0.2), makeRow(0.5), ...buffer];   // text older than the buffer
  live.queue.length = 0;
  paused.frozenId = 10;
  paused.frozenRows = [...buffer];
  const busy = (id) => (id % 100 ? { chan: "event", raw: "!p v=1" } : {});
  for (let w = 0; w < 3; w++) { feed(3000, 0.0001, busy); rateTick(); }
  assert.equal(warn.hidden, false, "setup: the shed did not trip");
  const before = [...paused.rows];
  rateTick();   // the flood ends
  assert.equal(warn.hidden, true);
  connectWs();
  env.sockets.at(-1).onopen();   // and the stream reconnects
  await tick(5);
  assert.deepEqual(paused.rows, before);
  assert.equal(paused.pending, buffer.filter((r) => r.chan === "debug").length, "the text the buffer holds past the freeze");
  assert.deepEqual(live.rows.slice(0, 3).map((r) => r.id), [0.2, 0.5, 1]);
  setAutoscroll(paused, true);   // the buffer no longer reaches the freeze: start over from it
  assert.equal(paused.rows[0].id > 10, true);
  assert.equal(paused.rows.at(-1).id, live.rows.at(-1).id);
});

test("lines every pane hides do not trip the shed, and a shown one is fed at once", async () => {
  await stream();
  live.data = paused.data = false;
  const busy = (id) => (id % 1000 ? { chan: "event", raw: "!p v=1" } : {});
  feed(9000, 0.0001, busy);
  rateTick();
  assert.equal(warn.hidden, true, "a quiet pane was held to one update a second");
  assert.match(document.getElementById("lineRate").textContent, /^rx \d{4,}\/s$/, "the readout lost the lines");
  feed(1000, 0.0001, busy);
  assert.equal(lastShown(live), 10000);
  assert.equal(paused.pending, 10);
});

test("the shed lets go once the flood is hidden, while it goes on", async () => {
  await stream();
  const busy = () => ({ chan: "event", raw: "!p v=1" });
  feed(3000, 0.0001, busy);
  rateTick();
  assert.equal(warn.hidden, false, "setup: the shed did not trip");
  live.data = false;
  feed(3000, 0.0001, busy);
  rateTick();
  assert.equal(warn.hidden, true);
});

test("a paused pane's lines do not trip it: nothing of them is drawn", async () => {
  await stream();
  live.data = false;
  feed(3000, 0.0001, () => ({ chan: "event", raw: "!p v=1" }));
  rateTick();
  assert.equal(warn.hidden, true);
  assert.equal(paused.pending, 3000);
});

test("a pane with a pattern counts every line it must match, paused or not, and holds steady", async () => {
  await stream();
  const busy = () => ({ chan: "event", raw: "!p v=1" });
  live.data = false;
  paused.regexSrc = "x";
  paused.regex = /x/;
  for (let w = 0; w < 4; w++) {
    feed(3000, 0.0001, busy);
    rateTick();
    assert.equal(warn.hidden, false, `window ${w}: the shed let go under load`);
  }
  paused.data = false;   // its filters now hide them, so there is nothing to match
  feed(3000, 0.0001, busy);
  rateTick();
  assert.equal(warn.hidden, true);
});

test("the backlog a resumed or reconnected pane takes in is not a rate", async () => {
  await stream();
  setAutoscroll(live, false);
  for (let w = 0; w < 5; w++) { feed(1000, 0.001); rateTick(); }
  setAutoscroll(live, true);
  feed(1000, 0.001);
  rateTick();
  assert.equal(lastShown(live), 6000);
  assert.equal(warn.hidden, true, "resuming tripped the shed, which then holds above 800 lines/s");
  connectWs();
  sock = env.sockets.at(-1);
  sock.onopen();
  feed(4000, 0.001);
  await tick(5);
  rateTick();
  assert.equal(warn.hidden, true);
});

test("rows held through a slow page load are not a rate once they are released", async () => {
  await stream();
  const quick = globalThis.fetch;
  let release;
  const slow = new Promise((r) => { release = r; });
  globalThis.fetch = async (...a) => { await slow; return quick(...a); };
  try {
    connectWs();
    sock = env.sockets.at(-1);
    sock.onopen();
    for (let w = 0; w < 4; w++) { feed(1000, 0.001); rateTick(); }   // staged, a second at a time
  } finally { release(); globalThis.fetch = quick; }
  await tick(20);
  rateTick();
  assert.equal(lastShown(live), 4000);
  assert.equal(warn.hidden, true);
});
