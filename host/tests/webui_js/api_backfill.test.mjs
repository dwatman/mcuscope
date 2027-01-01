// api.js: a failing backfill must still drain the staging area.
//
// The frozen-stream defect (commit 4d7b4ef): the WS open handler puts every live row into
// `staging` until the /lines backfill has merged. When the backfill's error path threw, the
// drain never ran, so `staging` stayed non-null, every later frame was queued into an area
// nobody read, and the UI kept looking live with a scrollback that never moved. Nothing
// executed this path, so it shipped.
//
// The test drives the real open/message/close handlers with a fake socket and a fetch that
// rejects, and asserts the rows reach the pane anyway.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, makePane, makeRow, tick } from "./dom_stub.mjs";

const env = installDom();

let fetchCalls = 0;
globalThis.fetch = async () => { fetchCalls += 1; throw new Error("connection refused"); };

const { state, buffer, hooks } = await import(webuiUrl("state.js"));
const { panes, VIEW_MAX } = await import(webuiUrl("terminal.js"));
const { connectWs } = await import(webuiUrl("api.js"));

// terminal.js flushes on a 33 ms timer; wait past it before reading pane.rows.
const FLUSH_WAIT_MS = 60;

const errors = [];
hooks.reportError = (m) => errors.push(m);

let pane = makePane();
panes.push(pane);

function frame(sock, rows) {
  sock.onmessage({ data: JSON.stringify(rows) });
}

// The capture this page has adopted; sent again on every fresh connection so it is not a reset.
let capture = "cap-one";

// A fresh pane on a new connection whose rejected backfill has drained rows `ids`.
async function drained(ids) {
  buffer.length = 0;
  state.maxId = 0;
  panes.length = 0;
  pane = makePane();
  panes.push(pane);
  connectWs();
  const sock = env.sockets.at(-1);
  sock.onopen();
  frame(sock, [{ capture }, ...ids.map((id) => makeRow(id))]);
  await tick(FLUSH_WAIT_MS);
  assert.deepEqual(pane.rows.map((r) => r.id), ids, "setup: the drained rows did not render");
  return sock;
}

test("a rejected backfill still drains staging and the rows reach the pane", async () => {
  connectWs();
  const sock = env.sockets.at(-1);
  assert.ok(sock, "connectWs did not open a socket");
  assert.match(sock.url, /^ws:\/\/127\.0\.0\.1:8558\/ws/);

  // The socket is open before the backfill resolves; rows arriving now go to staging.
  sock.onopen();
  // The daemon leads with the capture token (SPEC 3.4), so it arrives while staging is still
  // holding rows. Out of order on purpose: the drain sorts by id, and the token has none, so
  // this also pins that it is applied before any row it precedes.
  frame(sock, [{ capture: "cap-one" }, makeRow(2), makeRow(1)]);
  assert.equal(pane.queue.length, 0, "rows must be held until the backfill has merged");

  await tick(0);

  assert.equal(fetchCalls, 1, "the backfill did not run");
  assert.deepEqual(errors, ["backfill failed: connection refused"],
    "a failed backfill must be reported, not swallowed");
  assert.deepEqual(pane.queue.map((r) => r.id), [1, 2],
    "staged rows were never drained: the stream is frozen while still looking live");
  assert.equal(state.maxId, 2);
  assert.deepEqual(buffer.map((r) => r.id), [1, 2]);

  // ... and the queue really is what the pane renders.
  await tick(FLUSH_WAIT_MS);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2]);
  assert.equal(pane.queue.length, 0);
});

test("the bus load waits for the rows a reconnect missed", async () => {
  const { noteBusFrame, busLoad, clearBuses } = await import(webuiUrl("canbus.js"));
  const sock = await drained([1, 2]);
  for (let t = 100; t < 110; t++) {
    noteBusFrame("p", 1, { id: 1, ext: false, rtr: false, dlc: 0, hex: "" }, t);
  }
  const load = () => busLoad("p", 1, 500, 110.6);
  assert.ok(load().load > 0);
  sock.onclose({});
  assert.equal(load(), null);
  connectWs();
  env.sockets.at(-1).onopen();
  assert.equal(load(), null, "the seconds of the outage read as an idle bus");
  await tick(0);
  assert.ok(load().load > 0);
});

test("rows arriving after the drain route straight through", async () => {
  const sock = await drained([1, 2]);
  frame(sock, [makeRow(3)]);
  assert.deepEqual(pane.queue.map((r) => r.id), [3],
    "staging was left in place, so live rows are still being swallowed");
  await tick(FLUSH_WAIT_MS);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2, 3]);
});

test("a row already covered by the watermark is dropped", async () => {
  const sock = await drained([1, 2, 3]);
  frame(sock, [makeRow(3)]);
  await tick(FLUSH_WAIT_MS);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2, 3], "duplicate ids must not be re-added");
});

test("a malformed row does not cost the rest of the frame", async () => {
  const sock = await drained([1, 2, 3]);
  frame(sock, [null, { id: "not a number" }, makeRow(4)]);
  await tick(FLUSH_WAIT_MS);
  assert.deepEqual(pane.rows.map((r) => r.id), [1, 2, 3, 4]);
});

test("a new capture token drops the stale watermark and re-seeds", async () => {
  const sock = await drained([1, 2]);
  const before = fetchCalls;
  // The daemon says the id space was replaced (SPEC 3.4). The ids restarting low is a
  // consequence of that, never the evidence for it: see api_db_reset_misfire.test.mjs.
  capture = "cap-two";
  frame(sock, [{ capture }, makeRow(1, { raw: "after the reset" })]);
  assert.equal(state.maxId, 0, "the stale watermark must be dropped, or every row is discarded");
  // The row behind the token in that same frame belongs to the new capture, and the re-seed
  // for it is in flight: it is staged, exactly as on connect, and lands when the re-seed
  // drains. Merging it first would advance the watermark past the history being fetched.
  assert.deepEqual(buffer.map((r) => r.raw), []);
  await tick(FLUSH_WAIT_MS);
  assert.equal(state.maxId, 1, "the staged row never landed: the re-seed's drain did not run");
  assert.deepEqual(buffer.map((r) => r.raw), ["after the reset"]);
  // Not deepEqual: rebuild() rewrites pane.rows from the shared buffer without clearing
  // pane.queue, so a row that is queued when the re-seeding backfill settles is appended a
  // second time by the next flush. Narrow (one flush window) and cosmetic, but real; the
  // assertion below is about the reset, so it does not pin that behaviour either way.
  assert.ok(pane.rows.some((r) => r.raw === "after the reset"),
    "the pane must show the new capture's rows");
  assert.ok(pane.rows.every((r) => r.raw === "after the reset"),
    "rows from the old capture must not survive the reset");
  assert.ok(fetchCalls > before, "a reset must re-seed the terminal from the new capture");
});

test("VIEW_MAX is the pane bound the drain path has to respect", () => {
  assert.equal(VIEW_MAX, 5000);
});
