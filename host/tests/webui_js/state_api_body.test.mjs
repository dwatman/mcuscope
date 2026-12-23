// state.js api(): how a request body goes out.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

installDom();
const { api, setToken } = await import(webuiUrl("state.js"));

test("a request body is declared as JSON, with and without a token", async () => {
  const sent = [];
  globalThis.fetch = async (path, opt) => {
    sent.push(opt);
    return { ok: true, status: 200, json: async () => ({}) };
  };
  setToken(null);
  await api("POST", "/send", { line: "x" });
  setToken("sekrit");
  await api("POST", "/send", { line: "x" });
  await api("GET", "/status");
  setToken(null);
  assert.deepEqual(sent.map((o) => o.headers), [
    { "Content-Type": "application/json" },   // the daemon refuses a body it is not told is JSON
    { "Content-Type": "application/json", Authorization: "Bearer sekrit" },
    { Authorization: "Bearer sekrit" },
  ]);
  assert.deepEqual(sent.map((o) => o.body), ['{"line":"x"}', '{"line":"x"}', undefined]);
});
