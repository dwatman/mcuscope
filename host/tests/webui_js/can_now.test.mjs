// can.js: which moment the table shows: the daemon's clock while live, the pause while frozen.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
const { state } = await import(webuiUrl("state.js"));
const C = await import(webuiUrl("can.js"));
const { pauseAll } = await import(webuiUrl("freeze.js"));
env.byId("sidebar").setAttribute("data-view", "both");
C.initCan();

const frame = (line, ts, id) => {
  state.maxId = line;
  C.canIngest({ id: line, ts, port: "p1", chan: "event", raw: `!can ${line} - ${id} AA` });
};

test("a daemon clock ahead of the last frame ages the rows by the difference", (t) => {
  t.mock.method(performance, "now", () => 1000);
  for (const ahead of [5, 10]) {
    C.clearAllCan();
    frame(1, 5000, "100");
    C.noteDaemonNow(5000 + ahead);
    const [e] = C.canRows.values();
    assert.equal(C.canNow() - e.lastTs, ahead, "silence since the frame must show as its age");
  }
});

test("pausing everything again leaves a table that is already paused as it was", () => {
  C.clearAllCan();
  const count = () => env.byId("canCount").textContent;
  frame(50, 6000, "100");
  pauseAll(true);
  try {
    assert.equal(count(), "1 id");
    frame(60, 6001, "200");
    pauseAll(true);
    assert.equal(count(), "1 id", "the second pause took in what arrived after the first");
  } finally { pauseAll(false); }
  assert.equal(count(), "2 ids");
});
