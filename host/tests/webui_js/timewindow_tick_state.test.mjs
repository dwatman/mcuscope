// timewindow.js: the cursor's tick reading, and what each port's tick bookkeeping may grow to.

import test from "node:test";
import assert from "node:assert/strict";
import { webuiUrl } from "./dom_stub.mjs";

const { fmtTime, newTickAnchors, noteTickAnchor, newTickClocks, continueTick } =
  await import(webuiUrl("timewindow.js"));

test("a cursor under MCU tick reads milliseconds from the shared zero", () => {
  assert.equal(fmtTime({ timeMode: "tick", anchorTs: 7, anchorTick: 1000 }, 1250.4), "250 ms");
  assert.equal(fmtTime({ timeMode: "tick", anchorTs: 7, anchorTick: null }, 1250), "1250 ms");
  assert.equal(fmtTime({ timeMode: "tick", anchorTs: 7, anchorTick: 1000 }, null), "--");
});

test("a line whose tick is already noted is not noted twice", () => {
  // A history page brings lines the live stream already delivered.
  const anchors = newTickAnchors();
  const lines = [[1, 0, 0], [5, 10, 10000], [9, 20, 20000]];
  for (const pass of [0, 1]) {
    for (const [id, ts, tick] of lines) noteTickAnchor(anchors, "p1", id, ts, tick);
    assert.deepEqual(anchors.get("p1").map((a) => a.id), [1, 5, 9], `pass ${pass}`);
  }
});

test("a board that resets without end keeps a bounded list of restarts, the newest", () => {
  const clocks = newTickClocks();
  let prev = null, restarts = 0;
  for (let i = 0; i < 3000; i++) {
    prev = continueTick(clocks, "p1", prev, i % 2 ? 0 : 5000, i * 5);
    if (prev.restart) restarts += 1;
  }
  assert.equal(restarts, 1500, "setup: every boot is a restart");
  const list = clocks.get("p1");
  assert.equal(list.length, 1000);
  assert.equal(list.at(-1), prev.epoch, "the one in force must be among them");
});
