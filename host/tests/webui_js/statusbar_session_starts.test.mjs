// statusbar.js: each session's start, off /status, is what a chart's session window runs from,
// and a poll that failed is an answer too: the history seed waits for one (api.js).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

installDom();
let session = null, down = false;
globalThis.fetch = async () => {
  if (down) throw new Error("offline");
  return { ok: true, status: 200, json: async () => ({ version: "0.6.0", uptime_s: 1, ports: [], session }) };
};
const { state } = await import(webuiUrl("state.js"));
const { refreshStatus } = await import(webuiUrl("statusbar.js"));
async function poll() { refreshStatus(true); for (let i = 0; i < 6; i++) await tick(0); }

test("session starts are kept in order, once each, the automatic ones too", async () => {
  state.sessionStarts = [];
  for (const [id, started_ts, auto] of [[1, 100, true], [2, 200, false], [2, 200, false], [3, 300, true]]) {
    session = { id, name: "s" + id, started_ts, auto };
    await poll();
  }
  assert.deepEqual(state.sessionStarts, [100, 200, 300]);
  session = null;
  await poll();
  assert.deepEqual(state.sessionStarts, [100, 200, 300], "an ended run keeps its start");
});

test("a failed poll counts as an answer", async () => {
  state.sessionKnown = false;
  down = true;
  await poll();
  down = false;
  assert.equal(state.sessionKnown, true);
});
