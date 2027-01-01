// api.js: rows the page never got (a shed notice, a reconnect too long to load) can hold an id's
// newest frame. The CAN table asks /can/ids for them, or a slow id keeps an old age and payload
// until its next frame (SPEC 9.1).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();

// The holes' requests wait on a 1 s timer: hold those back and fire them by hand.
const pending = [];
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => {
  if (ms !== 1000 || fn.name !== "fillHole") return realSetTimeout(fn, ms, ...args);
  return pending.push(fn);
};

let ids = [];
let asked = [];
let answer = null;   // (params) -> {status, body} in place of `ids`
let hold = null;
let pages = null;
globalThis.fetch = async (url) => {
  const u = new URL(String(url), "http://x");
  let body = {};
  if (u.pathname === "/can/ids") {
    asked.push(Object.fromEntries(u.searchParams));
    if (hold) await hold;
    if (answer) {
      const a = answer(u.searchParams);
      return { ok: a.status === 200, status: a.status, json: async () => a.body };
    }
    body = { ids, truncated: false };
  } else if (u.pathname === "/lines" && u.searchParams.get("match")) body = { lines: [] };
  else if (u.pathname === "/lines" && pages && u.searchParams.has("since_id")) {
    const q = u.searchParams;
    body = pages(+q.get("since_id"), q.has("id_to") ? +q.get("id_to") : null, +q.get("limit"));
  } else if (u.pathname === "/lines") body = { lines: [] };
  else if (u.pathname === "/plot/channels") body = { channels: [] };
  return { ok: true, status: 200, json: async () => body };
};

const { state, buffer } = await import(webuiUrl("state.js"));
const C = await import(webuiUrl("can.js"));
const { connectWs } = await import(webuiUrl("api.js"));
C.initCan();

const settle = async (n = 8) => { for (let i = 0; i < n; i++) await tick(0); };
const fire = async () => { for (const fn of pending.splice(0)) fn(); await settle(); };
const send = (...rows) => env.sockets.at(-1).onmessage({ data: JSON.stringify(rows) });
const can = (id, ts, hex, data, tickMs = Math.round(ts * 1000), port = "p1") =>
  ({ id, ts, port, chan: "event", raw: `!can ${tickMs} - ${hex} ${data}` });
const listed = (can_id, last_id, last_ts, data_hex, more = {}) => ({
  port: "p1", bus: 1, can_id, ext: false, count: 3, period_ms: 40000, last_id, last_ts,
  rtr: false, dlc: data_hex.length / 2, data_hex, ...more });
const row = (id) => C.canRows.get("p1|1|s" + id);

async function connect() {
  connectWs();
  env.sockets.at(-1).onopen();
  await settle();
}
async function open() {
  C.setCanPaused(false);
  C.clearAllCan();
  for (const fn of pending.splice(0)) fn();   // what an earlier test left
  await settle();
  buffer.length = 0; state.maxId = 0;
  ids = []; asked = []; answer = null; hold = null; pages = null;
  await connect();
}

test("an id whose newest frame was shed gets that frame's age and data", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA00"), can(2, 1000.1, "100", "01"));
  send({ gap: 500 }, can(503, 1034, "100", "02"));
  ids = [listed(0x7f0, 300, 1033, "AA01"), listed(0x100, 502, 1033.9, "77")];
  await fire();
  assert.deepEqual(asked, [{ since_id: "2", id_to: "502", limit: "256" }]);
  const slow = row(0x7f0);
  assert.deepEqual([slow.lastTs, slow.hex, slow.lastId], [1033, "AA01", 300]);
  assert.equal(slow.moved, 0b10, "the byte that moved lights, as for any other frame");
  assert.deepEqual([row(0x100).hex, row(0x100).lastId, row(0x100).lastTs], ["02", 503, 1034],
    "the live frame after the hole is newer than any in it");
  assert.equal(slow.count, 1, "the count stays the frames this page received");
});

test("the missed frames do not move the age clock or read as the host clock stepping back", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 1060, "100", "01"));
  ids = [listed(0x7f0, 5, 1030, "AB")];
  await fire();
  assert.equal(row(0x100).lastTs, 1060);
  const age = C.canNow() - row(0x7f0).lastTs;
  // 60 would be the age of its own older frame; a slow machine adds a second or two to the 30.
  assert.ok(age >= 30 && age < 59, `age ${age}`);
});

test("an id first seen in a hole is listed", async () => {
  await open();
  send(can(1, 1000, "100", "01"));
  send({ gap: 9 }, can(11, 1001, "100", "02"));
  ids = [listed(0x300, 5, 1000.5, "BEEF")];
  await fire();
  assert.deepEqual([row(0x300).hex, row(0x300).count, row(0x300).period], ["BEEF", 3, 40000]);
});

test("a hole is not taken for a period", async () => {
  await open();
  send(...[0, 1, 2, 3, 4].map((i) => can(i + 1, 1000 + i / 10, "100", "01")));
  assert.ok(Math.abs(row(0x100).period - 100) < 1, "setup");
  send({ gap: 90 }, can(100, 1009, "100", "01"), can(101, 1009.1, "100", "01"));
  assert.ok(Math.abs(row(0x100).period - 100) < 1, `period ${row(0x100).period}`);
  assert.equal(C.canPeriodic(row(0x100)), true, "still judged by its own period");
});

test("holes of a flood are asked for as one span, one request at a time", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 1001, "100", "01"));
  send({ gap: 9 }, can(21, 1002, "100", "01"));
  assert.equal(pending.length, 1);
  let release;
  hold = new Promise((r) => { release = r; });
  await fire();
  send({ gap: 9 }, can(31, 1003, "100", "01"));
  assert.equal(pending.length, 0, "the next waits for the answer");
  hold = null; release(); await settle();
  await fire();
  assert.deepEqual(asked.map((q) => [q.since_id, q.id_to]), [["1", "20"], ["21", "30"]]);
  assert.equal(pending.length, 0, "and nothing is asked for once the holes stop");
});

test("a clear covers the holes before it, asked for or not", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 1001, "100", "01"));
  ids = [listed(0x7f0, 5, 1000.5, "AB")];
  C.clearAllCan();
  await fire();
  assert.equal(asked.length, 0);
  send({ gap: 9 }, can(21, 1002, "100", "01"));
  let release;
  hold = new Promise((r) => { release = r; });
  await fire();
  C.clearAllCan();
  hold = null; release(); await settle();
  assert.equal(C.canRows.size, 0);
});

test("a span too long to count is asked for again by its last minutes", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 5000, "100", "01"));
  answer = (q) => (q.has("last_ms")
    ? { status: 200, body: { ids: [listed(0x7f0, 9, 4999, "AB")] } }
    : { status: 400, body: { error: "counting the CAN ids took over 10 s" } });
  const real = console.error;
  console.error = () => {};
  try { await fire(); } finally { console.error = real; }
  assert.deepEqual(asked.map((q) => q.last_ms), [undefined, "300000"]);
  assert.equal(row(0x7f0).lastTs, 4999);
});

test("a hole that could not be read is asked for with the next one", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 1001, "100", "01"));
  answer = () => ({ status: 503, body: { error: "busy" } });
  const real = console.error;
  console.error = () => {};
  try { await fire(); } finally { console.error = real; }
  assert.equal(pending.length, 0, "a daemon that refuses is not asked over and over");
  answer = null; asked = [];
  send({ gap: 9 }, can(21, 1002, "100", "01"));
  await fire();
  assert.deepEqual(asked.map((q) => [q.since_id, q.id_to]), [["1", "20"]]);
});

test("only a refusal to count so many frames narrows the span", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 1001, "100", "01"));
  answer = () => ({ status: 503, body: { error: "busy" } });
  const real = console.error;
  console.error = () => {};
  try { await fire(); } finally { console.error = real; }
  assert.deepEqual(asked.map((q) => q.last_ms), [undefined], "the older part of the hole would be lost");
});

test("a hole that could not be read is asked for after a reconnect that missed nothing", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  send({ gap: 9 }, can(11, 1001, "100", "01"));
  answer = () => ({ status: 503, body: { error: "busy" } });
  const real = console.error;
  console.error = () => {};
  try { await fire(); } finally { console.error = real; }
  answer = null; asked = [];
  ids = [listed(0x7f0, 5, 1000.5, "AB")];
  await connect();
  await fire();
  assert.deepEqual(asked.map((q) => [q.since_id, q.id_to]), [["1", "10"]]);
  assert.equal(row(0x7f0).hex, "AB");
});

test("a reconnect too long to load asks for the ids it left out", async () => {
  await open();
  send(can(1, 1000, "7F0", "AA"));
  pages = (sinceId, idTo, limit) => {
    const top = idTo === null ? 8001 : idTo;
    const lines = [];
    for (let id = top; id > sinceId && lines.length < limit; id--) {
      lines.push({ id, ts: 1000 + id / 1000, port: "p1", chan: "debug", raw: "x" });
    }
    return { lines, truncated: lines.at(-1).id > sinceId + 1 };
  };
  ids = [listed(0x7f0, 500, 1000.5, "AB")];
  connectWs();
  env.sockets.at(-1).onopen();
  await settle(30);
  await fire();
  const divider = buffer.find((r) => r.chan === "gap");
  assert.ok(divider, "setup: nothing was left out");
  assert.deepEqual(asked, [{ since_id: "1", id_to: String(divider.id), limit: "256" }]);
  assert.equal(row(0x7f0).hex, "AB");
});

test("a full table takes no id older than the ones it holds", async () => {
  await open();
  const n = C.MAX_CAN_IDS;
  send(...Array.from({ length: n }, (_, i) => can(i + 1, 1000 + i / 100, (0x100 + i).toString(16), "01")));
  send({ gap: 9 }, can(n + 10, 1010, "100", "02"));
  ids = [listed(0x700, n + 2, 999, "01"), listed(0x701, n + 3, 1009, "01")];
  await fire();
  assert.equal(C.canRows.size, n);
  assert.equal(row(0x700), undefined);
  assert.equal(row(0x701).hex, "01");
});

test("a full table keeps a held id's history when the same answer brings a new id", async () => {
  await open();
  const n = C.MAX_CAN_IDS;
  send(can(1, 999, "100", "01"), can(2, 1000, "100", "01"));
  send(...Array.from({ length: n - 1 }, (_, i) => can(i + 3, 1001 + i / 100, (0x101 + i).toString(16), "01")));
  send({ gap: 9 }, can(n + 20, 1010, "101", "02"));
  ids = [listed(0x700, n + 5, 1008, "01"), listed(0x100, n + 6, 1009, "03")];
  await fire();
  assert.deepEqual([row(0x100).hex, row(0x100).count, row(0x100).gaps], ["03", 2, 1]);
  assert.equal(row(0x700).hex, "01");
  assert.equal(C.canRows.size, n);
});

test("the bus load is a lower bound after a reconnect", async () => {
  const { busLoad, clearBuses } = await import(webuiUrl("canbus.js"));
  clearBuses();
  await connect();
  const now = Math.floor(C.liveNow());
  const first = state.maxId + 1;
  for (let i = 0; i < 20; i++) send(can(first + i, now + i, "100", "DE"));
  const at = C.liveNow();
  await connect();
  assert.equal(busLoad("p1", 1, 500, at + 1).atLeast, true);
  assert.equal(busLoad("p1", 1, 500, at + 9).atLeast, false);
});
