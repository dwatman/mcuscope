// can.js: the cap on ids in the table, and how the table says it was reached.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
const { state } = await import(webuiUrl("state.js"));
const C = await import(webuiUrl("can.js"));
env.byId("sidebar").setAttribute("data-view", "both");
C.initCan();

let line = 0;
const frame = (id) => {
  state.maxId = ++line;
  C.canIngest({ id: line, ts: 100 + line / 1000, port: "p1", chan: "event",
                raw: `!can ${line} - ${id.toString(16)} AA` });
};

test("past the cap the id seen longest ago goes, and the count says there is a limit", (t) => {
  const warn = t.mock.method(console, "warn", () => {});
  C.clearAllCan();
  for (let id = 0; id < C.MAX_CAN_IDS; id++) frame(id);
  C.renderCan();
  assert.equal(env.byId("canCount").textContent, `${C.MAX_CAN_IDS} ids`, "at the cap nothing is missing");
  frame(0);   // the first id is live again, so id 1 is now the one unseen for longest
  frame(C.MAX_CAN_IDS);
  frame(C.MAX_CAN_IDS + 1);
  C.renderCan();
  const ids = new Set([...C.canRows.values()].map((e) => e.id));
  assert.equal(ids.size, C.MAX_CAN_IDS);
  assert.deepEqual([0, 1, 2, 3, C.MAX_CAN_IDS + 1].map((id) => ids.has(id)), [true, false, false, true, true]);
  assert.equal(env.byId("canCount").textContent, `${C.MAX_CAN_IDS} ids (limit ${C.MAX_CAN_IDS})`);
  assert.equal(warn.mock.callCount(), 1, "logged once, not per evicted id");
});
