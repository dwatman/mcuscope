// markers.js: where a marker sits among a surface's samples (SPEC 9.2), which markers share a
// line, and the text a line shows.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

installDom();
const M = await import(webuiUrl("markers.js"));
const { newHostClock, newTickClocks, continueTick, continueHost } = await import(webuiUrl("timewindow.js"));

const host = (id, ts, raw = "note", port = "") => ({ id, ts, port, dir: "-", chan: "marker", raw });
const fw = (id, ts, raw, port = "p1") => ({ id, ts, port, dir: "rx", chan: "marker", raw });

// Samples [id, ts, tick] ingested as a chart ingests them, and a placer over them.
function surface(samples, port = "p1") {
  const hostClock = newHostClock(), tickClocks = newTickClocks(), xsHost = [], xsTick = [];
  let prev = null;
  for (const [id, ts, tick] of samples) {
    const h = continueHost(hostClock, id, ts);
    prev = continueTick(tickClocks, port, prev, tick, h);
    xsHost.push(h); xsTick.push(prev.x);
  }
  const near = M.sampleNeighbours(xsHost, xsTick);
  return { hostClock, xsTick,
           at: (row, mode = "tick") => M.placeMarker(row, port, near, mode, { hostClock, tickClocks }) };
}
const STEADY = [[1, 100, 5000], [3, 101, 6000], [5, 103, 8200]];

test("host and relative time place every marker by receive time, as exact", () => {
  const s = surface(STEADY);
  for (const mode of ["host", "rel", "delta"]) {
    assert.deepEqual(s.at(host(2, 100.4), mode), { x: 100.4, est: false });
    assert.deepEqual(s.at(fw(2, 100.4, "!m @5390 boot"), mode), { x: 100.4, est: false });
  }
});

test("a firmware marker sits at its own tick on its own port", () => {
  assert.deepEqual(surface(STEADY).at(fw(2, 100.4, "!m @5390 boot")), { x: 5390, est: false });
});

test("a marker with no tick is estimated between the samples either side of it", () => {
  const s = surface(STEADY);
  assert.deepEqual(s.at(host(2, 100.25)), { x: 5250, est: true });
  // 2200 ms of tick over 2 s of host time: interpolated, not the host gap added on.
  assert.deepEqual(s.at(fw(4, 102, "!m no clock")), { x: 7100, est: true });
  assert.deepEqual(s.at(host(4, 101)), { x: 6000, est: true }, "at a sample's own time");
});

test("another board's tick is not used: it is estimated like a marker with none", () => {
  assert.deepEqual(surface(STEADY).at(fw(2, 100.5, "!m @999999 other", "p2")), { x: 5500, est: true });
});

test("host text that reads like a firmware marker carries no tick", () => {
  const row = host(2, 100.5, "!m @5 hi", "p1");
  assert.deepEqual(surface(STEADY).at(row), { x: 5500, est: true });
  assert.equal(M.markerText(row), "!m @5 hi");
  assert.equal(M.markerText(fw(2, 1, "!m @5 hi")), "hi");
});

test("nothing is placed before the first sample; past the last it runs on by the host gap", () => {
  const s = surface(STEADY);
  assert.equal(s.at(host(0, 99)), null);
  assert.equal(s.at(host(0, 99), "host"), null);
  assert.equal(surface([]).at(host(1, 99)), null);
  assert.deepEqual(s.at(host(6, 103.5)), { x: 8700, est: true });
});

test("a boot marker takes the new clock's offset though it precedes the first sample after the reset", () => {
  const s = surface([[1, 100, 50000], [2, 101, 51000], [5, 103, 300]]);
  const boot = s.at(fw(3, 102.75, "!m @50 boot"));
  assert.equal(boot.est, false);
  assert.equal(boot.x, s.xsTick[2] - 250, "250 ms before the first sample of the new clock");
  assert.deepEqual(s.at(fw(2, 101.5, "!m @51490 last words")), { x: 51490, est: false },
    "one from before the reset keeps the old clock");
});

test("last words read in one burst with the first sample after the reset keep the old clock", () => {
  const s = surface([[1, 100, 50000], [2, 101, 51000], [4, 101.5, 20]]);
  assert.deepEqual(s.at(fw(3, 101.5, "!m @51490 fault")), { x: 51490, est: false });
});

test("a boot marker with no sample after it yet is estimated, not thrown to the old clock's start", () => {
  const s = surface([[1, 100, 50000], [2, 101, 51000]]);
  assert.deepEqual(s.at(fw(3, 102, "!m @50 boot")), { x: 52000, est: true });
});

test("a marker first after a backward host clock step opens the step, and is drawn past it", () => {
  M.clearMarkers();
  const s = surface([[1, 1000, 5000], [2, 1001, 6000]]);
  M.markerIngest(host(3, 501), s.hostClock);
  assert.deepEqual(s.at(host(3, 501), "host"), { x: 1001, est: false });
});

test("rows are held once each in id order, and the newest MARKER_CAP survive", () => {
  M.clearMarkers();
  const clock = newHostClock();
  assert.equal(M.markerIngest(host(20, 2), clock), true);
  assert.equal(M.seedMarkers([host(10, 1), host(20, 2), { id: 5, ts: 1, chan: "event", raw: "!p 1 a=1" }, null]), true);
  assert.deepEqual(M.heldMarkers().map((r) => r.id), [10, 20]);
  assert.equal(M.markerIngest(host(20, 2), clock), false, "the backfill's copy is a duplicate");
  for (let i = 0; i < M.MARKER_CAP + M.MARKER_SLACK; i++) M.markerIngest(host(100 + i, 3 + i), clock);
  const held = M.heldMarkers();
  assert.ok(held.length <= M.MARKER_CAP + M.MARKER_SLACK, `${held.length} held`);
  assert.equal(held.at(-1).id, 99 + M.MARKER_CAP + M.MARKER_SLACK);
  M.clearMarkers();
  assert.equal(M.heldMarkers().length, 0);
});

test("only markers inside the window draw, and close ones share a line that is solid if any is exact", () => {
  const list = [host(1, 0), host(2, 10), host(3, 10.1), host(4, 50), host(5, 101)];
  const place = (r) => (r.id === 4 ? null : { x: r.ts, est: r.id !== 3 });
  const lines = M.markerLines(list, place, { xmin: 5, xmax: 100, toPx: (x) => x * 10 });
  assert.equal(lines.length, 1);
  assert.equal(lines[0].px, 101, "at the exact marker, not the estimate beside it");
  assert.equal(lines[0].est, false);
  assert.deepEqual(lines[0].marks.map((m) => m.row.id), [2, 3]);
  const apart = M.markerLines(list.slice(1, 3), (r) => ({ x: r.ts, est: true }), { xmin: 5, xmax: 100, toPx: (x) => x * 30 });
  assert.equal(apart.length, 2);
});

test("a line's text marks estimates with ~ and counts what it does not list", () => {
  const mark = (id, est) => ({ row: host(id, 0, "m" + id), est });
  assert.equal(M.lineTag({ marks: [mark(1, true), mark(2, false)] }), "~ m1\nm2");
  assert.equal(M.lineTag({ marks: [1, 2, 3, 4, 5].map((i) => mark(i, false)) }), "m1\nm2\nm3\n+2 more");
});

test("the pointer picks the nearest line within reach", () => {
  const a = { px: 10 }, b = { px: 16 };
  assert.equal(M.lineNear([a, b], 12), a);
  assert.equal(M.lineNear([a, b], 14), b);
  assert.equal(M.lineNear([a, b], 40), null);
  assert.equal(M.lineNear(undefined, 1), null);
});

test("an estimate is dashed and an exact line solid", () => {
  const dashes = [];
  const g = { save() {}, restore() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, fill() {},
              setLineDash: (d) => dashes.push(d.length > 0) };
  M.drawMarkerLines(g, [{ px: 1, est: true }, { px: 9, est: false }], { top: 0, bottom: 10, color: "#fff" });
  assert.deepEqual(dashes, [true, false]);
});
