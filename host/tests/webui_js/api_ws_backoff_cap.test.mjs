// api.js: how long the page waits between reconnects while the daemon stays away.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ lines: [] }) });
const { reconnectStream } = await import(webuiUrl("api.js"));

test("the reconnect delay doubles up to 15 s and stays there", () => {
  const delays = [];
  let due = null;
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms) => { delays.push(ms); due = fn; return 0; };
  try {
    reconnectStream();
    for (let i = 0; i < 7; i++) {
      env.sockets.at(-1).onclose({});   // refused before it opened
      due();
    }
  } finally { globalThis.setTimeout = real; }
  assert.deepEqual(delays, [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
});
