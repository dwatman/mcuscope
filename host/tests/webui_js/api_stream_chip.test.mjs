// api.js setStreamOnline: a page whose very first handshake fails says so. The flag began as
// "offline", so that first failure changed nothing: the pills read live over an empty terminal
// for as long as the stream stayed refused (a proxy that passes HTTP and not WebSocket).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ lines: [] }) });
await import(webuiUrl("terminal.js"));
const { connectWs } = await import(webuiUrl("api.js"));

test("the first handshake failing shows the stream chip, and an open one hides it", () => {
  const warn = env.byId("streamWarn");
  warn.hidden = true;   // as index.html ships it
  connectWs();
  env.sockets.at(-1).onclose({});
  assert.equal(warn.hidden, false);
  assert.ok(document.body.classList.contains("stream-down"), "the pills still read live");
  connectWs();
  env.sockets.at(-1).onopen();
  assert.equal(warn.hidden, true);
  assert.equal(document.body.classList.contains("stream-down"), false);
});
