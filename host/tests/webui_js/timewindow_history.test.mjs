// timewindow.js: stored samples placed before the ones the page drew, across resets and clock
// steps, and the span of a whole-session window (SPEC 9.2).

import test from "node:test";
import assert from "node:assert/strict";
import { webuiUrl } from "./dom_stub.mjs";

const TW = await import(webuiUrl("timewindow.js"));
const { SESSION_WINDOW } = await import(webuiUrl("layout.js"));
const clocks = () => ({ hostClock: TW.newHostClock(), tickClocks: TW.newTickClocks() });
const near = (a, b) => a.forEach((x, i) => assert.ok(Math.abs(x - b[i]) < 1e-2, `${a} against ${b}`));
const increasing = (xs) => xs.every((x, i) => !i || x > xs[i - 1]);

test("samples with nothing between them are placed as they are", () => {
  const p = TW.placeHistory([{ id: 1, ts: 10, tick: 1000 }, { id: 2, ts: 11, tick: 2000 }], "p", clocks(),
                            { id: 3, host: 12, tick: 3000 });
  assert.deepEqual(p, { xsHost: [10, 11], xsTick: [1000, 2000], at: [0, 1] });
});

test("a reset in the stored samples breaks there and runs the ticks on below zero", () => {
  const rows = [{ id: 1, ts: 10, tick: 70000 }, { id: 2, ts: 11, tick: 71000 }, { id: 3, ts: 13, tick: 500 }];
  const c = clocks();
  const p = TW.placeHistory(rows, "p", c, { id: 4, host: 14, tick: 1500 });
  assert.deepEqual(p.at, [0, 1, -1, 2]);
  near(p.xsTick, [-2500, -1500, -1500, 500]);
  near(p.xsHost, [10, 11, 11, 13]);
  assert.ok(increasing(p.xsTick) && increasing(p.xsHost));
  // The same samples placed again (a wider read) land in the same place.
  const again = TW.placeHistory(rows, "p", c, { id: 4, host: 14, tick: 1500 });
  assert.deepEqual(again, p);
  assert.equal(c.tickClocks.past.get("p").length, 1, "one reset, recorded once");
  assert.equal(TW.tickOffsetAt(c.tickClocks, "p", 10.5), -72500, "a line hovered there maps the same way");
  assert.equal(TW.tickOffsetAt(c.tickClocks, "p", 13.5), 0);
});

test("a wall clock stepped back in the stored samples breaks there and shifts what is older", () => {
  const rows = [{ id: 1, ts: 5000, tick: 1000 }, { id: 2, ts: 5001, tick: 2000 }, { id: 3, ts: 100, tick: 3000 }];
  const c = clocks();
  const p = TW.placeHistory(rows, "p", c, { id: 4, host: 101, tick: 4000 });
  assert.deepEqual(p.at, [0, 1, -1, 2]);
  assert.ok(increasing(p.xsHost) && p.xsHost.at(-1) === 100);
  assert.ok(Math.abs(p.xsHost[1] - p.xsHost[0] - 1) < 1e-2, "older samples keep their own spacing");
  assert.equal(TW.placeHistory(rows, "p", c, { id: 4, host: 101, tick: 4000 }).xsHost[0], p.xsHost[0]);
  assert.equal(c.hostClock.past.length, 1);
});

test("a burst sharing one stamp stays in order", () => {
  const rows = [1, 2, 3].map((id) => ({ id, ts: 10, tick: 1000 + id }));
  const p = TW.placeHistory(rows, "p", clocks(), { id: 4, host: 10, tick: 1004 });
  assert.ok(increasing([...p.xsHost, 10]));
});

test("clearing the clocks drops what stored samples taught them", () => {
  const c = clocks();
  TW.placeHistory([{ id: 1, ts: 10, tick: 70000 }], "p", c, { id: 2, host: 11, tick: 5 });
  TW.clearTickClocks(c.tickClocks);
  TW.clearHostClock(c.hostClock);
  assert.equal(TW.tickOffsetAt(c.tickClocks, "p", 10), 0);
  assert.equal(c.hostClock.past.length, 0);
});

test("a session window runs from the start of the newest session begun before its edge", () => {
  assert.equal(TW.windowSecs(30, [100], 500), 30);
  assert.equal(TW.windowSecs(SESSION_WINDOW, [100, 400], 500), 100);
  assert.equal(TW.windowSecs(SESSION_WINDOW, [100, 400], 350), 250, "a paused panel keeps the run it froze in");
  assert.equal(TW.windowSecs(SESSION_WINDOW, [], 500), 3600);
});
