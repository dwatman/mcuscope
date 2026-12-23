// api.js runBackfill on a page load: the terminal shows its first lines before the charts' history
// arrives. That is one request per plot channel, and with 32 of them the lines, long since
// fetched, stayed off the screen for 3 s.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

const env = installDom();
let release;
const held = new Promise((r) => { release = r; });
const page = [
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

test("the lines show while the plot history is still out, and nothing lands twice", async () => {
  const pane = makePane();
  panes.push(pane);
  connectWs();
  const sock = env.sockets.at(-1);
  sock.onopen();
  sock.onmessage({ data: JSON.stringify([makeRow(5)]) });
  for (let i = 0; i < 10; i++) await tick(0);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2, 3, 4], "the terminal waited for the charts");
  assert.equal(canRows.size, 0, "setup: the seeds are still out");

  release();
  for (let i = 0; i < 10; i++) await tick(0);
  await tick(60);   // the flush
  assert.deepEqual(buffer.map((r) => r.id), [1, 2, 3, 4, 5]);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2, 3, 4, 5]);
  assert.deepEqual(charts.get("p1|adhoc").ys.get("a"), [2], "the page's samples still reach the charts");
  assert.equal([...canRows.values()][0].count, 1);
});
