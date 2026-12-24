// plots.js and digital.js: new samples in a wide window wait until they move the picture by a
// pixel, and a chart scrolled out of sight is not drawn. What a user does is drawn at once, and the
// readouts keep up with the newest sample whatever the picture does.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = () => new Promise(() => {});   // the stored history never comes
let seen = null;
const watched = new Set();
globalThis.IntersectionObserver = class {
  constructor(fn) { seen = fn; }
  observe(el) { watched.add(el); }
  unobserve(el) { watched.delete(el); }
};
const { state } = await import(webuiUrl("state.js"));
const P = await import(webuiUrl("plots.js"));
const { digitalLanes, redrawDigital } = await import(webuiUrl("digital.js"));
P.initPlots();

let clock = 1000;
performance.now = () => clock;
let id = 0;
function sample(v) {
  id += 1;
  state.maxId = id;
  P.plotIngest({ id, ts: 1000 + id / 10, port: "p1", chan: "event", raw: `!p ${id * 100} a=${v}` });
}
sample(1);
const chart = P.charts.get("p1|adhoc");
chart.canvasEl.clientWidth = 300;
P.redrawPlots();
chart.uplot.setSize = (s) => Object.assign(chart.uplot, s);
let draws = 0;
const real = chart.uplot.setData.bind(chart.uplot);
chart.uplot.setData = (d) => { draws += 1; real(d); };
const pass = (ms) => { clock += ms; draws = 0; P.redrawPlots(); return draws; };
const shown = () => chart.valEls.get("a").textContent;
sample(1);
pass(5000);

test("a 5 s window is drawn at every tick with news, and not without", () => {
  chart.window = 5;
  sample(2);
  assert.equal(pass(200), 1);
  assert.equal(pass(200), 0);
});

test("a 5 minute window waits for its pixel, its readout does not", () => {
  chart.window = 300;
  sample(3);
  assert.equal(pass(200), 0, "redrawn for a fifth of a pixel");
  assert.equal(shown(), "3");
  sample(4);
  assert.equal(pass(200), 0);
  assert.equal(shown(), "4");
  assert.equal(pass(600), 1);
  assert.deepEqual(chart.uplot.data[1].at(-1), 4);
});

test("between draws a chip shows what a draw would, for a channel silent longer than the window", () => {
  const feed = (raw) => { id += 1; state.maxId = id; P.plotIngest({ id, ts: 5000 + id, port: "p2", chan: "event", raw }); };
  const hex = (n) => n.toString(16).toUpperCase().padStart(4, "0");
  feed("!pd 3 a:u2 b:u2");
  feed(`!ps 3 ${hex(id)} 0001,004D`);
  const c = P.charts.get("p2|s3");
  c.canvasEl.clientWidth = 300;
  c.window = 300;
  P.redrawPlots();
  c.uplot.setSize = (z) => Object.assign(c.uplot, z);
  feed("!pd 3 a:u2");
  for (let i = 0; i < 400; i++) feed(`!ps 3 ${hex(id * 1000 % 65536)} 0002`);
  pass(5000);
  const drawn = c.valEls.get("b").textContent;
  assert.notEqual(drawn, "77", "setup: out of the window");
  feed(`!ps 3 ${hex(id * 1000 % 65536)} 0003`);
  pass(200);
  assert.equal(c.valEls.get("a").textContent, "3");
  assert.equal(c.valEls.get("b").textContent, drawn);
});

test("a change of the user's is drawn at once, and a pause draws what it freezes", () => {
  chart.window = 300;
  chart.dirty = true;
  assert.equal(pass(1), 1);
  sample(5);
  assert.equal(pass(1), 0, "setup: held");
  chart.el.querySelectorAll("button").find((b) => b.textContent === "pause").emit("click");
  assert.equal(chart.paused, true, "setup");
  assert.equal(pass(1), 1);
  assert.equal(chart.uplot.data[1].at(-1), 5, "the frozen picture ends before the freeze");
  chart.el.querySelectorAll("button").find((b) => b.textContent === "resume").emit("click");
  pass(2000);
});

test("a chart out of sight is not drawn, and is when it comes back", () => {
  assert.ok(watched.has(chart.el));
  seen([{ target: chart.el, isIntersecting: false }]);
  sample(6);
  assert.equal(pass(5000), 0);
  env.byId("sidebar").clientWidth = 340;
  env.frames.length = 0;
  seen([{ target: chart.el, isIntersecting: true }]);
  draws = 0;
  env.frames.splice(0).forEach((f) => f());
  assert.equal(draws, 1);
  assert.equal(chart.uplot.data[1].at(-1), 6);
});

test("the lanes hold together too, their readouts current", () => {
  const feed = (raw) => {
    id += 1;
    state.maxId = id;
    P.plotIngest({ id, ts: 1000 + id / 10, port: "p1", chan: "event", raw });
  };
  const lane = (v) => feed(`!ps 1 ${(id * 100).toString(16).toUpperCase()} ${v}`);
  feed("!pd 1 st:u1:/on");
  lane("00");
  const l = [...digitalLanes.values()][0];
  l.canvas.clientWidth = 300;
  const go = (ms) => { clock += ms; return redrawDigital(); };
  env.byId("digitalHead").querySelectorAll("button").find((b) => b.textContent === "5m").emit("click");
  lane("00");
  assert.equal(go(5000), true, "setup");
  lane("01");
  assert.equal(go(200), false);
  assert.equal(l.valEl.textContent, "1", "the readout waited with the picture");
  assert.equal(go(1000), true);
  lane("00");
  assert.equal(go(500), false);
  l.dirty = true;                       // its colour, say
  assert.equal(go(1), true);
  lane("01");
  assert.equal(go(480), true, "a lane drawn on its own started the hold again");
});

test("a cleared chart is no longer watched", () => {
  const el = chart.el;
  P.clearAllCharts();
  assert.equal(watched.has(el), false);
});
