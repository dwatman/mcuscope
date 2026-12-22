// api.js: a first connect fills the CAN table from /can/ids, so an id slower than the first page
// of lines is listed after a reload (SPEC 9.1).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
const ids = [
  { port: "p1", bus: 1, can_id: 0x100, ext: false, count: 50, period_ms: 100, last_id: 899, last_ts: 1059,
    rtr: false, dlc: 1, data_hex: "01" },
  { port: "p1", bus: 1, can_id: 0x7f0, ext: false, count: 5, period_ms: 40000, last_id: 700, last_ts: 1030,
    rtr: false, dlc: 2, data_hex: "BEEF" },
];
const page = [
  { id: 901, ts: 1060, port: "p1", chan: "event", raw: "!can 60000 - 100 02" },
  { id: 900, ts: 1060, port: "p1", chan: "debug", raw: "hello" },
];
let asked = [];
let truncated = true;
let hold = null;
let fail = false;
globalThis.fetch = async (url) => {
  const u = String(url);
  let body = {};
  if (u.startsWith("/can/ids")) {
    asked.push(new URLSearchParams(u.split("?")[1]));
    if (hold) await hold;
    if (fail) return { ok: false, status: 500, json: async () => ({ error: "boom" }) };
    body = { ids, truncated: false };
  } else if (u.startsWith("/lines?match=")) body = { lines: [] };
  else if (u.startsWith("/lines")) body = { lines: page, truncated };
  else if (u.startsWith("/plot/channels")) body = { channels: [] };
  return { ok: true, status: 200, headers: { get: () => null }, json: async () => body };
};

const { state } = await import(webuiUrl("state.js"));
const C = await import(webuiUrl("can.js"));
const { connectWs } = await import(webuiUrl("api.js"));
C.initCan();

async function settle() { for (let i = 0; i < 12; i++) await tick(0); }
async function freshPage() {
  asked = [];
  C.clearAllCan();
  state.maxId = 0;
  connectWs();
  env.sockets.at(-1).onopen();
  await settle();
}
const row = (key) => C.canRows.get(key);

test("ids from before the first page are listed, and its own frames continue them", async () => {
  await freshPage();
  assert.equal(asked.length, 1);
  assert.deepEqual([asked[0].get("id_to"), asked[0].get("last_ms"), asked[0].get("limit")], ["899", "300000", "256"]);
  const slow = row("p1|1|s2032");
  assert.deepEqual([slow.hex, slow.count, slow.period, slow.lastTs], ["BEEF", 5, 40000, 1030]);
  const fast = row("p1|1|s256");
  assert.deepEqual([fast.count, fast.hex, fast.lastId], [51, "02", 901], "seeded, then the page's frame");
  assert.equal(C.canPeriodic(slow), false, "no age is coloured from a period this page never measured");
});

test("a page that holds the whole capture asks for nothing more", async () => {
  truncated = false;
  await freshPage();
  truncated = true;
  assert.equal(asked.length, 0);
  assert.deepEqual([...C.canRows.keys()], ["p1|1|s256"]);
});

test("a clear clicked while the ids are on their way covers them", async () => {
  let release;
  hold = new Promise((r) => { release = r; });
  await freshPage();
  C.clearAllCan();
  hold = null;
  release();
  await settle();
  assert.equal(C.canRows.size, 0);
});

test("a refused seed leaves the page's own frames", async () => {
  const real = console.error;
  console.error = () => {};
  fail = true;
  try { await freshPage(); } finally { fail = false; console.error = real; }
  assert.deepEqual([...C.canRows.keys()], ["p1|1|s256"]);
});
