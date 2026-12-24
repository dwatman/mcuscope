// api.js runBackfill on a reconnect to another capture. The stream's own identity token rides its
// first frame, which a silent target puts up to 20 s away. Until it came, the old watermark was
// filled from the new capture's ids: two captures in one pane, with a divider between them for
// lines that never existed. The backfill asks /status first.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

const env = installDom();
let capture = "one", stored = [], asked = [];
globalThis.fetch = async (url) => {
  const u = new URL(String(url), "http://x"), q = u.searchParams;
  asked.push(u.pathname + u.search);
  let body = {};
  if (u.pathname === "/status") body = { capture, ports: [] };
  else if (u.pathname === "/lines" && !q.get("match") && !q.get("chan")) {
    const since = +(q.get("since_id") || 0), top = +(q.get("id_to") || Infinity);
    const hit = stored.filter((r) => r.id > since && r.id <= top).reverse();
    body = { lines: hit.slice(0, +q.get("limit")), truncated: hit.length > +q.get("limit") };
  } else if (u.pathname === "/lines") body = { lines: [] };
  else if (u.pathname === "/plot/channels") body = { channels: [] };
  return { ok: true, status: 200, json: async () => body };
};
const { state, buffer } = await import(webuiUrl("state.js"));
const { panes } = await import(webuiUrl("terminal.js"));
const { connectWs } = await import(webuiUrl("api.js"));
const settle = async () => { for (let i = 0; i < 25; i++) await tick(0); };
const rows = (from, to, tag) => Array.from({ length: to - from + 1 },
  (_, i) => makeRow(from + i, { raw: `${tag} ${from + i}` }));

function open() {
  connectWs();
  const sock = env.sockets.at(-1);
  sock.onopen();
  return sock;
}

// One fresh pane, the page holding lines 1 to `n` of capture `name`.
async function load(name, n) {
  panes.length = 0; panes.push(makePane());
  capture = name; stored = rows(1, n, "new");
  open().onmessage({ data: JSON.stringify([{ capture: name }]) });
  await settle();
  assert.equal(state.maxId, n, "setup");
}

test("a reconnect to a new capture drops the old rows at once, target silent", async () => {
  panes.length = 0; panes.push(makePane());
  stored = rows(1, 50, "old");
  open().onmessage({ data: JSON.stringify([{ capture: "one" }]) });
  await settle();
  assert.equal(state.maxId, 50, "setup");

  capture = "two"; stored = rows(1, 900, "new");   // its ids run past the old watermark
  const sock = open();
  await settle();
  assert.deepEqual([...new Set(buffer.map((r) => r.raw.split(" ")[0]))], ["new"]);
  assert.equal(buffer.some((r) => r.chan === "gap"), false, "a divider for lines that never were");
  assert.equal(buffer[0].id, 701, "a fresh capture seeds its newest 200");

  // The token arrives later and names the capture already taken; the live rows run on.
  sock.onmessage({ data: JSON.stringify([{ capture: "two" }, makeRow(901, { raw: "new 901" })]) });
  assert.equal(buffer.length, 201, "the late token wiped the page again");
  assert.equal(state.maxId, 901);
});

test("rows staged while the new capture is seeded are kept, once each", async () => {
  capture = "three"; stored = rows(1, 30, "new");
  const sock = open();
  sock.onmessage({ data: JSON.stringify([{ capture: "three" }, stored[29], makeRow(31, { raw: "new 31" })]) });
  stored = rows(1, 31, "new");
  await settle();
  assert.deepEqual(buffer.map((r) => r.id), rows(1, 31, "new").map((r) => r.id));
});

test("the same capture is backfilled from the watermark, as ever", async () => {
  await load("three", 31);
  stored = rows(1, 40, "new"); asked = [];
  open();
  await settle();
  assert.deepEqual(buffer.map((r) => r.id), rows(1, 40, "new").map((r) => r.id));
  assert.ok(asked.some((a) => a.startsWith("/lines?since_id=31&")), asked.join("\n"));
});

test("a row that comes while the new capture's first page is out waits for it", async () => {
  capture = "four"; stored = rows(1, 30, "new");
  let release;
  const out = new Promise((r) => { release = r; });
  const real = globalThis.fetch;
  globalThis.fetch = async (url, opt) => {
    if (String(url).startsWith("/lines?order=desc")) await out;
    return real(url, opt);
  };
  try {
    const sock = open();
    sock.onmessage({ data: JSON.stringify([{ capture: "three" }]) });
    await settle();
    sock.onmessage({ data: JSON.stringify([makeRow(31, { raw: "new 31" })]) });
    await settle();
    assert.equal(buffer.length, 0, "drained by the backfill the reset replaced: line 31 is the watermark, 1 to 30 are lost");
    release();
    await settle();
    assert.deepEqual(buffer.map((r) => r.id), rows(1, 31, "new").map((r) => r.id));
  } finally { globalThis.fetch = real; }
});

test("rows staged while /status is out do not hide the new capture's history", async () => {
  await load("four", 31);
  const pane = panes[0];
  const { charts } = await import(webuiUrl("plots.js"));
  capture = "five";
  stored = rows(1, 30, "new");
  stored[4] = makeRow(5, { chan: "event", raw: "!p 5 a=7" });
  let release;
  const out = new Promise((r) => { release = r; });
  const real = globalThis.fetch;
  globalThis.fetch = async (url, opt) => {
    if (String(url).startsWith("/status")) await out;
    return real(url, opt);
  };
  try {
    const sock = open();
    sock.onmessage({ data: JSON.stringify([{ capture: "five" }, ...stored.slice(20)]) });
    await settle();
    release();
    await settle();
  } finally { globalThis.fetch = real; }
  assert.equal(pane.clearId, 0, "the reset's own wipe was taken for the user's clear");
  assert.deepEqual(pane.rows.map((r) => r.id), rows(1, 30, "new").map((r) => r.id));
  assert.deepEqual(charts.get("p1|adhoc")?.ys.get("a"), [7], "the charts hid what the panes did");
});
