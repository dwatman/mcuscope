// digital.js: the live right edge is the newest sample, not the newest transition.
//
// Lanes are transition-reduced (a held level stores no vertex), and digitalRightEdge() used to
// take the edge from each lane's last vertex. A stream whose digital fields never changed (a
// charger sitting in IDLE emitting !ps at 10 Hz) therefore drew one sample and never scrolled:
// every redraw covered the same window, ending at the first sample's time. The freeze anchor
// took the same max and pinned a pause at that stale time.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
const { state } = await import(webuiUrl("state.js"));
const { fmtTime } = await import(webuiUrl("timewindow.js"));
const dg = await import(webuiUrl("digital.js"));

const ch = { kind: "enum", name: "npb", labels: [[0, "IDLE"], [4, "CHARGING"]] };

// One lane held at IDLE for five samples, host 1000..1004 and tick 10..14.
function constantSignal() {
  dg.clearAllDigital();
  for (let i = 0; i < 5; i++) dg.digitalIngest("p1", [["npb", 0, ch]], { host: 1000 + i, tick: 10 + i });
}

test("a constant signal still advances the right edge with every sample", () => {
  constantSignal();
  const lane = dg.digitalLanes.get("p1|npb");
  assert.equal(lane.vs.length, 1, "transition reduction: one vertex for a held level");
  assert.equal(dg.digitalRightEdge(), 1004, "the window must end at the newest sample, not the vertex");
  state.timeMode = "tick";
  assert.equal(dg.digitalRightEdge(), 14);
  state.timeMode = "host";
  assert.equal(lane.dirty, true, "and the lane repaints, so the window scrolls");
});

test("the seed and the live stream interleaving out of order cannot move the edge backwards", () => {
  constantSignal();
  dg.digitalIngest("p1", [["npb", 0, ch]], { host: 900, tick: 5 });
  assert.equal(dg.digitalRightEdge(), 1004);
});

test("pause pins the edge at the newest sample; clear-all forgets it", () => {
  constantSignal();
  dg.setDigitalPaused(true);
  dg.digitalIngest("p1", [["npb", 0, ch]], { host: 2000, tick: 20 });
  assert.equal(dg.digitalRightEdge(), 1004, "paused: the edge does not follow new samples");
  dg.setDigitalPaused(false);
  assert.equal(dg.digitalRightEdge(), 2000, "resume: catches up to the newest sample");
  dg.clearAllDigital();
  assert.equal(dg.digitalRightEdge(), null);
});

test("the cursor carries the time under it, formatted as the analog legend does", () => {
  dg.clearAllDigital();
  dg.digitalIngest("p1", [["npb", 0, ch]], { host: 1000, tick: 10 });
  dg.digitalIngest("p1", [["npb", 4, ch]], { host: 1020, tick: 30 });
  const lane = dg.digitalLanes.get("p1|npb");
  lane.canvas.clientWidth = 300;
  env.byId("digitalWrap").clientWidth = 430;   // 130 px gutter
  state.anchorTs = 1000;
  state.timeMode = "rel";
  const cur = env.byId("dCursor");
  dg.setDigitalCursorAt(1020);
  assert.equal(cur.hidden, false);
  assert.equal(cur.dataset.t, "20.000 s");
  assert.equal(cur.dataset.t, fmtTime(state, 1020), "one formatter for both cursors");
  assert.equal(cur.classList.contains("flip"), true, "right half: the tag sits left of the line");
  dg.setDigitalCursorAt(1000);
  assert.equal(cur.dataset.t, "0.000 s");
  assert.equal(cur.classList.contains("flip"), false);
  state.timeMode = "host";
  state.anchorTs = null;
});

// It used to jump to the nearest transition at any distance and read the lanes there, so a pointer
// on ARMED could read RUN, labelled with the transition's time.
test("the cursor and the readouts stay at the time pointed at, not at the nearest transition", () => {
  dg.clearAllDigital();
  dg.digitalIngest("p1", [["npb", 0, ch]], { host: 1000, tick: 10 });
  dg.digitalIngest("p1", [["npb", 4, ch]], { host: 1020, tick: 30 });
  dg.digitalIngest("p1", [["npb", 4, ch]], { host: 1025, tick: 35 });
  const lane = dg.digitalLanes.get("p1|npb");
  lane.canvas.clientWidth = 300;
  env.byId("digitalWrap").clientWidth = 430;   // the 30 s window is 995..1025, 10 px a second
  state.anchorTs = 1000;
  state.timeMode = "rel";
  try {
    for (const [t, want, px] of [[1019, "IDLE", 370], [1019.9, "IDLE", 379], [1020, "CHARGING", 380],
                                 [1024, "CHARGING", 420], [997, "", 150]]) {
      dg.setDigitalCursorAt(t);
      assert.equal(lane.valEl.textContent, want, `at ${t}`);
      assert.equal(env.byId("dCursor").dataset.t, fmtTime(state, t));
      assert.ok(Math.abs(parseFloat(env.byId("dCursor").style.left) - px) < 0.01, `at ${t}`);
    }
  } finally { state.timeMode = "host"; state.anchorTs = null; }
});

// The break is a null vertex at the last sample's own time, so the line printed just before a
// reset read blank.
test("the last sample before a reset still reads its level, and only what follows is blank", () => {
  dg.clearAllDigital();
  for (let i = 0; i < 3; i++) dg.digitalIngest("p1", [["npb", 4, ch]], { host: 1000 + i, tick: 9000 + i * 1000 });
  dg.digitalIngest("p1", [["npb", 0, ch]], { host: 1010, tick: 0 });
  const lane = dg.digitalLanes.get("p1|npb");
  const at = (t) => { dg.setDigitalCursorAt(t); return lane.valEl.textContent; };
  assert.deepEqual([at(1001), at(1002), at(1003), at(1010)], ["CHARGING", "CHARGING", "", "IDLE"]);
});
