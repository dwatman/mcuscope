// timewindow.js thinSteps and redrawHold: what a live chart costs to draw. The stepped path had
// every sample in it, thousands of segments in a few hundred columns, and a 5 minute window was
// redrawn five times for each pixel it moved.

import test from "node:test";
import assert from "node:assert/strict";
import { redrawHold, thinSteps } from "../../mcuscope/webui/timewindow.js";

const recorder = () => ({ at: [], moveTo(x, y) { this.at.push(["M", x, y]); }, lineTo(x, y) { this.at.push(["L", x, y]); } });
const id = (v) => v;
const steps = (xs, ys) => thinSteps(recorder(), xs, ys, 0, xs.length - 1, id, id).at;

// The pixels a path covers: every column's span of levels, as a stroke along it paints them.
function cover(at) {
  const cols = new Map();
  const mark = (x, a, b) => {
    const c = cols.get(x) || [Infinity, -Infinity];
    cols.set(x, [Math.min(c[0], a, b), Math.max(c[1], a, b)]);
  };
  let pen = null;
  for (const [op, x, y] of at) {
    if (op === "L") {
      assert.ok(x === pen[0] || y === pen[1], "a slanted segment: the level is held, not joined");
      for (let c = pen[0]; c <= x; c++) mark(c, pen[1], y);
    } else mark(x, y, y);
    pen = [x, y];
  }
  return [...cols].sort((a, b) => a[0] - b[0]);
}

// Every sample drawn, as the plain stepped path does.
function plain(xs, ys) {
  const at = [];
  let last = null;
  xs.forEach((x, i) => {
    const px = Math.round(x), y = ys[i];
    if (last !== null) at.push(["L", px, last]);
    if (y !== null) at.push([last === null ? "M" : "L", px, y]);
    last = y;
  });
  return at;
}

test("each value is held until the next sample", () => {
  assert.deepEqual(steps([0, 5, 9], [1, 4, 2]), [["M", 0, 1], ["L", 5, 1], ["L", 5, 4], ["L", 9, 4], ["L", 9, 2], ["L", 9, 2]]);
});

test("a thinned path covers the pixels the whole one does, gaps and all", () => {
  let seed = 7;
  const rnd = () => (seed = (seed * 48271) % 2147483647) / 2147483647;
  for (let round = 0; round < 60; round++) {
    const n = 5 + Math.floor(rnd() * 2000), xs = [], ys = [];
    for (let i = 0; i < n; i++) {
      xs.push((i * 120) / n);
      ys.push(rnd() < 0.02 ? null : Math.round(50 + 40 * Math.sin(i / 30) + rnd() * 10));
    }
    const at = steps(xs, ys);
    assert.deepEqual(cover(at), cover(plain(xs, ys)), `round ${round}, ${n} samples`);
  }
});

test("the path's length goes by the columns, not by the samples", () => {
  const n = 50000, xs = Array.from({ length: n }, (_, i) => (i * 300) / n);
  const at = steps(xs, xs.map((_, i) => (i * 37) % 100));
  assert.ok(at.length <= 301 * 5, `${at.length} points for 301 columns`);
});

test("a picture is held for the time its window takes to move a pixel, a second at most", () => {
  assert.equal(redrawHold(5, 340), 0);
  assert.equal(redrawHold(30, 340), 0, "under a tick or two of the timer: drawn each time");
  assert.equal(Math.round(redrawHold(300, 600)), 450);
  assert.equal(redrawHold(3600, 340), 950);
  assert.equal(redrawHold(300, 0), 950, "no width yet");
});
