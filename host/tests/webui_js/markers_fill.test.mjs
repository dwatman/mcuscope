// markers.js: the markers a window reaching past the page's own loads from the store, and where a
// firmware marker newer than every sample goes (SPEC 9.2).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

installDom();
let fetches = [];
let reply = async () => ({ lines: [] });
globalThis.fetch = async (url) => {
  fetches.push(new URL(String(url), "http://127.0.0.1:8558").searchParams);
  const body = await reply();
  return { ok: true, status: 200, json: async () => body };
};

const M = await import(webuiUrl("markers.js"));
const { newHostClock, newTickClocks } = await import(webuiUrl("timewindow.js"));

const marker = (id, ts) => ({ id, ts, port: "", dir: "-", chan: "marker", raw: "note " + id });
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };
const none = () => {};

function fresh() {
  M.clearMarkers();
  fetches = [];
  reply = async () => ({ lines: [] });
}
// Hold the next answers back; the returned function gives one.
function held() {
  let give;
  reply = () => new Promise((ok) => { give = ok; });
  return (lines) => give({ lines });
}

test("one request is out at a time, and a stretch already held is not asked for again", async () => {
  fresh();
  const give = held();
  const both = [M.fillMarkers(100, 0, none), M.fillMarkers(100, 0, none)];
  await settle();
  assert.equal(fetches.length, 1);
  give([marker(1, 120)]);
  await Promise.all(both);
  reply = async () => ({ lines: [] });
  await M.fillMarkers(150, 0, none);
  assert.equal(fetches.length, 1, "150 lies inside what was read from 100 on");
  await M.fillMarkers(50, 0, none);
  assert.equal(fetches.length, 2, "a window reaching further back does ask");
});

test("a failed read is not repeated by the next redraw", async (t) => {
  t.mock.method(console, "error", () => {});
  let now = 1e12;
  t.mock.method(Date, "now", () => now);
  fresh();
  reply = async () => { throw new Error("offline"); };
  await M.fillMarkers(100, 0, none);
  await M.fillMarkers(100, 0, none);
  assert.equal(fetches.length, 1);
  now += 10000;
  await M.fillMarkers(100, 0, none);
  assert.equal(fetches.length, 2, "ten seconds on it is tried again");
});

test("an answer from before a clear brings no marker back", async () => {
  fresh();
  const give = held();
  let changed = 0;
  const p = M.fillMarkers(100, 0, () => changed++);
  await settle();
  M.clearMarkers();
  give([marker(1, 120)]);
  await p;
  assert.deepEqual(M.heldMarkers(), []);
  assert.equal(changed, 0);
});

test("a read asks only for lines above the clear point", async () => {
  fresh();
  await M.fillMarkers(10, 777, none);
  assert.equal(fetches[0].get("since_id"), "777");
  assert.equal(fetches[0].get("since_ts"), "10");
});

test("a firmware marker newer than every sample sits at its own tick unless its clock restarted", () => {
  const near = M.sampleNeighbours([100, 101], [5000, 6000]);
  const place = (raw) => M.placeMarker({ id: 9, ts: 101.5, port: "p1", dir: "rx", chan: "marker", raw },
    "p1", near, "tick", { hostClock: newHostClock(), tickClocks: newTickClocks() });
  assert.deepEqual(place("!m @6490 armed"), { x: 6490, est: false });
  assert.deepEqual(place("!m @12 boot"), { x: 6500, est: true }, "nothing says yet where a new clock starts");
});
