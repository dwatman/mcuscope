// can.js: the wall-clock tick refreshes the age column in place; the table is rebuilt only
// when a frame landed (canDirty), and only when the row SET changed at that.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };

const { canIngest, canBreak, renderCan, clearAllCan, initCan, canRows, canAgeClass, canPeriodic } = await import(webuiUrl("can.js"));

env.byId("sidebar").setAttribute("data-view", "both");   // the tick idles while CAN is hidden
env.byId("sidebar").clientWidth = 300;                    // and while the sidebar has no width
const before = env.intervals.length;
initCan();
const timer = env.intervals.slice(before).find((t) => t.ms === 200);
// The ages alone move on every fifth tick.
const fiveTicks = () => { for (let i = 0; i < 5; i++) timer.fn(); };

test("the CAN tick runs 5 times a second", () => {
  assert.ok(timer, `no 200 ms interval registered: ${env.intervals.slice(before).map((t) => t.ms)}`);
});

test("an idle tick updates the age cells without rebuilding the table", () => {
  clearAllCan();
  canIngest({ id: 1, ts: 1000, port: "p1", chan: "event", raw: "!can 100 - 123 DEADBEEF" });
  renderCan();
  const wrap = env.byId("canWrap");
  const table = wrap.children[0];
  const ageCell = wrap.querySelectorAll("td").at(-1);
  // A count changed in the model behind the table's back (no frame, so no canDirty): only
  // a full render would write it, so its absence in the cells proves the tick aged only.
  const entry = canRows.values().next().value;
  entry.count = 777;
  const t0 = performance.now.bind(performance);
  performance.now = () => t0() + 5000;   // five seconds later, no frame in between
  try {
    fiveTicks();
  } finally {
    performance.now = t0;
  }
  assert.equal(wrap.children[0], table, "the table was rebuilt on an idle tick");
  // The count is drawn only in the row's hover (can.js), never in a cell's text.
  const row = wrap.querySelectorAll("tr").at(-1);
  assert.ok(!String(row.title).includes("777"), "an idle tick re-rendered the rows, not just the ages");
  assert.match(ageCell.textContent, /^5\.\ds$/, ageCell.textContent);
  assert.equal(ageCell.className, "age-fresh", "one frame is no period to have missed");
  // The positive control: a render does write 777 where the assertion above looks.
  renderCan();
  assert.match(String(wrap.querySelectorAll("tr").at(-1).title), /^777 frames/);
});

test("a tick after a frame renders the frame", () => {
  const wrap = env.byId("canWrap");
  canIngest({ id: 2, ts: 1000.5, port: "p1", chan: "event", raw: "!can 100 - 123 CAFE" });
  timer.fn();
  const data = wrap.querySelectorAll("td").find((td) => td.className.includes("data"));
  assert.equal(data.textContent, "CA FE");
});

// ---- staleness is measured in the row's own periods ------------------------------------

test("a 10 Hz id goes stale after 5 missed periods and red after 10", () => {
  assert.equal(canAgeClass(0.499, 100), "age-fresh");
  assert.equal(canAgeClass(0.5, 100), "age-stale");
  assert.equal(canAgeClass(0.999, 100), "age-stale");
  assert.equal(canAgeClass(1.0, 100), "age-dead");
});

test("a 1 kHz id is held to the 250 ms and 500 ms delivery-jitter floor, not a 1 s one", () => {
  assert.equal(canAgeClass(0.249, 1), "age-fresh");
  assert.equal(canAgeClass(0.25, 1), "age-stale");
  assert.equal(canAgeClass(0.499, 1), "age-stale");
  assert.equal(canAgeClass(0.5, 1), "age-dead");
});

test("a once-a-minute id stays fresh between frames, stale past 5 periods, red past 10", () => {
  assert.equal(canAgeClass(59, 60000), "age-fresh");
  assert.equal(canAgeClass(299.9, 60000), "age-fresh", "a slow id cycled stale every 3 s between its frames");
  assert.equal(canAgeClass(300, 60000), "age-stale");
  assert.equal(canAgeClass(599.9, 60000), "age-stale");
  assert.equal(canAgeClass(600, 60000), "age-dead");
});

test("an id with no period, or an irregular one, is never coloured", () => {
  assert.equal(canAgeClass(1e6, null), "age-fresh");
  assert.equal(canAgeClass(1e6, 100, false), "age-fresh");
});

// Feed one id at the given gaps (ms) and report whether it counts as periodic.
function periodicAfter(gapsMs) {
  clearAllCan();
  let ts = 5000;
  canIngest({ id: 1, ts, port: "p1", chan: "event", raw: "!can 0 - 321 00" });
  gapsMs.forEach((g, i) => {
    ts += g / 1000;
    canIngest({ id: 2 + i, ts, port: "p1", chan: "event", raw: `!can ${Math.round((ts - 5000) * 1000)} - 321 00` });
  });
  return canPeriodic(canRows.values().next().value);
}

test("periodic needs three steady gaps; irregular gaps never qualify", () => {
  assert.equal(periodicAfter([]), false, "one frame");
  assert.equal(periodicAfter([100, 100]), false, "two gaps are too few to call it periodic");
  assert.equal(periodicAfter([100, 100, 100]), true);
  assert.equal(periodicAfter([100, 101, 99, 100, 102]), true, "ordinary timestamp jitter");
  assert.equal(periodicAfter([10, 300, 20, 500, 50, 400]), false, "an event-driven id");
  assert.equal(periodicAfter([100, 100, 100, 200, 100]), true, "one missed frame is not irregular");
});

test("the rendered age cell takes the period's class as the tick ages it", () => {
  clearAllCan();
  const wrap = env.byId("canWrap");
  for (let i = 0; i < 20; i++) {   // a 1 kHz id
    canIngest({ id: 10 + i, ts: 2000 + i / 1000, port: "p1", chan: "event", raw: `!can ${1000 + i} - 7FF 00` });
  }
  canIngest({ id: 40, ts: 2000.019, port: "p1", chan: "event", raw: "!can 1 - 700 00" });   // one frame, no period
  [1999.0, 1999.01, 1999.3, 1999.32, 1999.8, 1999.85, 2000.01].forEach((ts, i) =>   // irregular
    canIngest({ id: 50 + i, ts, port: "p1", chan: "event", raw: "!can 1 - 600 00" }));
  renderCan();
  const ageClasses = () => wrap.querySelectorAll("tr").slice(1).map((tr) => [tr.children[0].textContent, tr.children.at(-1).className]);
  assert.deepEqual(ageClasses(), [["600", "age-fresh"], ["700", "age-fresh"], ["7FF", "age-fresh"]]);
  const t0 = performance.now.bind(performance);
  performance.now = () => t0() + 2500;
  try {
    fiveTicks();
  } finally {
    performance.now = t0;
  }
  assert.deepEqual(ageClasses(), [["600", "age-fresh"], ["700", "age-fresh"], ["7FF", "age-dead"]],
    "2.5 s is ten periods and more for 7FF; 600 is irregular and 700 sent one frame, so neither has a period to miss");
});

// ---- the period under batched delivery ------------------------------------------------

function fed(frames) {   // [tick, host ts] of one id
  clearAllCan();
  frames.forEach(([t, ts], i) =>
    canIngest({ id: i + 1, ts, port: "p1", chan: "event", raw: `!can ${t} - 123 00` }));
  return canRows.values().next().value;
}

test("frames delivered in batches keep the period of their ticks, and count as periodic", () => {
  // Every 5 ms on the bus, read every 16 ms: the host's stamps read 0, 0, 16.
  const e = fed(Array.from({ length: 60 }, (_, i) => [1000 + i * 5, 50 + Math.ceil(i * 5 / 16) * 0.016]));
  assert.ok(Math.abs(e.period - 5) < 0.01, `period ${e.period}`);
  assert.equal(canPeriodic(e), true, "500 missed periods would never have coloured its age");
});

test("the tick's gap holds across its wrap, and gives way to the host's after a reset", () => {
  const wrap = fed(Array.from({ length: 10 }, (_, i) => [(4294967200 + i * 20) % 2 ** 32, 50 + i * 0.02]));
  assert.ok(Math.abs(wrap.period - 20) < 0.01, `period ${wrap.period} across the wrap`);
  const reset = fed([[500000, 50], [500100, 50.1], [40, 50.2], [140, 50.3]]);
  assert.ok(Math.abs(reset.period - 100) < 1, `period ${reset.period} across the reset`);
  assert.equal(reset.gaps, 3);
  const stuck = fed([[7, 50], [7, 50.1], [7, 50.2], [7, 50.3]]);
  assert.ok(Math.abs(stuck.period - 100) < 1, "a board with no clock behind its ticks");
});

test("frames held up by a stall and delivered at once keep the period of their ticks", () => {
  // Every 7 s; the capture is locked from 71 s to 92 s and hands over what waited with one stamp.
  const at = [50, 57, 64, 71, 92, 92, 92, 99, 106];
  const e = fed(at.map((ts, i) => [900000 + i * 7000, ts]));
  assert.ok(Math.abs(e.period - 7000) < 1, `period ${e.period}`);
  assert.ok(e.jitter < 1, `jitter ${e.jitter}`);
});

test("a stall that held up a single frame is taken back by the next one", () => {
  // Every 60 s, the frame due at 170 s came at 200 s.
  const e = fed([50, 110, 200, 230, 290].map((ts, i) => [900000 + i * 60000, ts]));
  assert.ok(Math.abs(e.period - 60000) < 1, `period ${e.period}`);
  assert.equal(e.gaps, 4);
});

test("a stall at an id's first gap leaves no trace in its period", () => {
  const e = fed([50, 80, 80, 80, 90].map((ts, i) => [900000 + i * 10000, ts]));
  assert.ok(Math.abs(e.period - 10000) < 1, `period ${e.period}`);
});

test("a stall is paid back once: frames sooner than that, or after one on time, go by the host", () => {
  const base = [[900000, 50], [907000, 57], [914000, 80]];   // late by 16 s
  const spent = fed([...base, [921000, 80], [928000, 80], [935000, 80]]);   // two frames pay 14 s
  assert.deepEqual([spent.gaps, Math.round(spent.period)], [5, 4900]);
  const settled = fed([...base, [921000, 87], [928000, 87]]);
  assert.ok(Math.abs(settled.period - (11800 * 0.7 + 2100) * 0.7) < 1, `period ${settled.period}`);
});

test("a silence with a hole in the page's lines behind it is not taken for a stall", () => {
  fed([[900000, 50], [907000, 57], [914000, 80]]);   // late by 16 s
  canBreak();
  const e = canRows.values().next().value;
  canIngest({ id: 10, ts: 90, port: "p1", chan: "event", raw: "!can 924000 - 123 00" });
  const was = e.period;
  canIngest({ id: 11, ts: 90, port: "p1", chan: "event", raw: "!can 931000 - 123 00" });
  assert.equal(e.period, was, "its gap is not known");
});

test("a board whose ticks run fast keeps the host's period, a hole in the page's lines included", () => {
  const frames = Array.from({ length: 80 }, (_, i) => [5000 + i * 1650, 50 + i]);   // every second
  assert.ok(Math.abs(fed(frames).period - 1000) < 1);
  fed(frames.slice(0, 1));
  canBreak();
  const e = canRows.values().next().value;
  frames.slice(1).forEach(([t, ts], i) => canIngest({ id: 10 + i, ts, port: "p1", chan: "event", raw: `!can ${t} - 123 00` }));
  assert.ok(Math.abs(e.period - 1000) < 1, `period ${e.period}`);
});

test("a board whose clock stops while it sleeps keeps the host's period", () => {
  // Awake for 20 frames, then its tick counts 100 ms of every 10 s.
  const awake = Array.from({ length: 20 }, (_, i) => [5000 + i * 100, 50 + i * 0.1]);
  const e = fed([...awake, ...Array.from({ length: 30 }, (_, i) => [7000 + i * 100, 62 + i * 10])]);
  assert.ok(Math.abs(e.period - 10000) < 50, `period ${e.period}`);
});

test("a board that resets again and again keeps the host's period", () => {
  // Three seconds apart, each at tick 100 to 102.
  const e = fed(Array.from({ length: 30 }, (_, i) => [100 + i % 3, 50 + i * 3]));
  assert.ok(Math.abs(e.period - 3000) < 50, `period ${e.period}`);
});

test("a reset during a stall gives no gap from the ticks across it", () => {
  const e = fed([[900000, 50], [907000, 57], [914000, 80], [500, 80.1], [7500, 87.1]]);
  assert.ok(e.period < 20000, `period ${e.period}`);
});
