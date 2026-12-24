// api.js `unseeded`: a page load shows its lines before the charts' history is in. A socket replaced
// in between ended that load, and the next backfill, finding lines on the page, took itself for a
// reconnect: the charts and the CAN table went without the first page and the history for good.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

const env = installDom();
let held = null;   // what the charts' history waits for
let page = [];
const firstPage = () => [
  makeRow(1), makeRow(2, { chan: "event", raw: "!p 2 a=2" }),
  makeRow(3, { chan: "event", raw: "!can 3 - 100 AA" }), makeRow(4),
];
globalThis.fetch = async (url) => {
  const u = new URL(String(url), "http://x");
  let body = {};
  if (u.pathname === "/plot/channels") { await held; body = { channels: [] }; }
  else if (u.pathname === "/lines") {
    const since = +(u.searchParams.get("since_id") || 0);
    body = { lines: u.searchParams.get("match") || u.searchParams.get("chan") ? [] : page.filter((r) => r.id > since).reverse() };
  }
  return { ok: true, status: 200, json: async () => body };
};
const { buffer } = await import(webuiUrl("state.js"));
const { panes } = await import(webuiUrl("terminal.js"));
const { charts } = await import(webuiUrl("plots.js"));
const { canRows } = await import(webuiUrl("can.js"));
const { connectWs } = await import(webuiUrl("api.js"));

test("a socket replaced while the history is out leaves the first page to the next backfill", async () => {
  page = firstPage();
  let release;
  held = new Promise((r) => { release = r; });
  panes.push(makePane());
  connectWs();
  env.sockets.at(-1).onopen();
  for (let i = 0; i < 10; i++) await tick(0);
  assert.deepEqual(buffer.map((r) => r.id), [1, 2, 3, 4], "setup: shown");
  assert.equal(canRows.size, 0, "setup: the seeds are still out");
  connectWs();   // the link dropped
  page.push(makeRow(5, { chan: "event", raw: "!p 5 a=5" }));
  env.sockets.at(-1).onopen();
  release();
  for (let i = 0; i < 20; i++) await tick(0);
  assert.deepEqual(buffer.map((r) => r.id), [1, 2, 3, 4, 5]);
  assert.deepEqual(charts.get("p1|adhoc").ys.get("a"), [2, 5], "the first page's sample never reached its chart");
  assert.equal([...canRows.values()][0]?.count, 1, "nor its frame the CAN table");
});

test("a capture replaced while the first load is cut is noticed by the next backfill", async () => {
  // The first socket named its capture in a frame that was staged and dropped with it.
  const { state } = await import(webuiUrl("state.js"));
  page = firstPage(); held = null;
  state.maxId = 0; buffer.length = 0; charts.clear(); canRows.clear();
  let capture = "A";
  const real = globalThis.fetch;
  let open;
  const out = new Promise((r) => { open = r; });
  globalThis.fetch = async (url, opt) => {
    if (String(url).startsWith("/status")) return { ok: true, status: 200, json: async () => ({ capture, ports: [] }) };
    if (String(url).startsWith("/plot/channels")) await out;
    return real(url, opt);
  };
  try {
    connectWs();
    env.sockets.at(-1).onopen();
    env.sockets.at(-1).onmessage({ data: JSON.stringify([{ capture: "A" }]) });
    for (let i = 0; i < 10; i++) await tick(0);
    assert.equal(state.maxId, 4, "setup");
    capture = "B";
    page.length = 0;
    page.push(makeRow(1, { raw: "new 1" }), makeRow(2, { chan: "event", raw: "!p 2 a=20" }));
    connectWs();
    env.sockets.at(-1).onopen();
    open();
    for (let i = 0; i < 40; i++) await tick(0);
    assert.deepEqual(buffer.map((r) => r.raw), ["new 1", "!p 2 a=20"], "the dead capture's lines stayed");
    assert.deepEqual(charts.get("p1|adhoc").ys.get("a"), [20]);
    assert.equal(canRows.size, 0);
  } finally { globalThis.fetch = real; }
});
