// api.js: a socket another one replaced (a token save, an auth retry) has no more say. Its frames,
// its close and its backfill all belong to a connection the page has left. Also what the
// handshake URL carries, since a new token is the usual reason for the replacement.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick, makePane, makeRow } from "./dom_stub.mjs";

const env = installDom();

let backfill = async () => ({ lines: [] });
globalThis.fetch = async (url) => {
  const u = new URL(String(url), "http://127.0.0.1:8558");
  const q = u.searchParams;
  let body = {};
  // The backfill's own read is the one /lines request with no filter; the seeds name a channel.
  if (u.pathname === "/lines") body = q.has("chan") || q.has("match") ? { lines: [] } : await backfill();
  else if (u.pathname === "/plot/channels") body = { channels: [] };
  return { ok: true, status: 200, json: async () => body };
};

const { state, buffer, setToken } = await import(webuiUrl("state.js"));
const { panes } = await import(webuiUrl("terminal.js"));
const { reconnectStream } = await import(webuiUrl("api.js"));

const settle = async () => { for (let i = 0; i < 12; i++) await tick(); };
const frame = (sock, ...rows) => sock.onmessage({ data: JSON.stringify(rows) });
const ids = () => buffer.map((r) => r.id);

// A socket replacing whatever an earlier test left, over an empty page.
function connect() {
  reconnectStream();
  return env.sockets.at(-1);
}
function fresh() {
  setToken(null);
  backfill = async () => ({ lines: [] });
  buffer.length = 0;
  state.maxId = 0;
  panes.length = 0;
  panes.push(makePane({ autoscroll: true }));
  return connect();
}

test("the handshake carries the token as a query parameter, and none without a token", () => {
  assert.equal(new URL(fresh().url).search, "");
  setToken("a&b c");
  assert.equal(new URL(connect().url).searchParams.get("token"), "a&b c");
  setToken(null);
});

test("a frame still arriving on the replaced socket is dropped", async () => {
  const old = fresh();
  old.onopen();
  await settle();
  frame(old, makeRow(1));
  assert.deepEqual(ids(), [1], "setup: the live socket feeds the page");
  const live = connect();
  live.onopen();
  await settle();
  frame(old, makeRow(500));
  frame(live, makeRow(2));
  assert.deepEqual(ids(), [1, 2]);
});

test("the replaced socket's close schedules no reconnect", async () => {
  const old = fresh();
  old.onopen();
  await settle();
  connect().onopen();
  await settle();
  const armed = [];
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms) => { armed.push(ms); return 0; };
  try {
    if (old.onclose) old.onclose({});   // the browser reports the close after the replacement
  } finally { globalThis.setTimeout = real; }
  assert.deepEqual(armed, [], "a reconnect would replace the healthy socket");
  assert.equal(document.body.classList.contains("stream-down"), false, "nor does the page read offline");
});

test("the replaced socket's backfill leaves the rows held for the new one", async () => {
  const old = fresh();
  const answers = [];
  backfill = () => new Promise((ok) => answers.push(ok));
  old.onopen();
  const live = connect();
  live.onopen();
  await settle();
  assert.equal(answers.length, 2, "setup: both backfills are out");
  frame(live, makeRow(11));
  answers[0]({ lines: [] });
  await settle();
  frame(live, makeRow(12));
  answers[1]({ lines: [makeRow(10), makeRow(9)] });
  await settle();
  assert.deepEqual(ids(), [9, 10, 11, 12], "rows 9 and 10 are lost if 11 was drained before them");
});
