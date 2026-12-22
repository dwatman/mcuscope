// Hidden channels, hidden lanes and picked windows survive a reload (SPEC 9.2). The store is
// filled before the modules load, as a reload finds it.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };
env.store.set("mcuscope.hidden", JSON.stringify({ charts: ["p1|adhoc|b"], lanes: ["p1|b1"] }));
env.store.set("mcuscope.plotWindows", JSON.stringify({ group: 5, own: { "p1|adhoc": 300, lanes: 30 } }));

const { state } = await import(webuiUrl("state.js"));
const { charts, plotIngest, clearAllCharts } = await import(webuiUrl("plots.js"));
const { digitalLanes, buildDigitalHead } = await import(webuiUrl("digital.js"));
const { widestWindow, saveShown, isHidden } = await import(webuiUrl("chrome.js"));

let nextId = 0;
function ingest(raw, port = "p1") {
  const row = { id: ++nextId, ts: 1000 + nextId * 0.01, port, chan: "event", raw };
  state.maxId = row.id;
  plotIngest(row);
}
const stored = (key) => JSON.parse(env.store.get(key));
const shown = (chart) => chart.names.filter((n) => chart.show.get(n));

test("a channel hidden before the reload comes up hidden, on its own port only", () => {
  ingest("!p 1000 a=1 b=2");
  ingest("!p 1000 a=1 b=2", "p2");
  assert.deepEqual(shown(charts.get("p1|adhoc")), ["a"]);
  assert.deepEqual(shown(charts.get("p2|adhoc")), ["a", "b"]);
});

test("toggles and solos are stored, and a cleared chart comes back as it was", () => {
  clearAllCharts();
  ingest("!p 1000 a=1 b=2 c=3", "p3");
  const chart = charts.get("p3|adhoc");
  chart.chansEl.children[2].emit("click", { altKey: true, preventDefault() {} });
  const mine = () => stored("mcuscope.hidden").charts.filter((k) => k.startsWith("p3|"));
  assert.deepEqual(mine(), ["p3|adhoc|a", "p3|adhoc|b"]);
  chart.chansEl.children[0].emit("click", { preventDefault() {} });
  assert.deepEqual(mine(), ["p3|adhoc|b"]);
  clearAllCharts();
  ingest("!p 1000 a=1 b=2 c=3", "p3");
  assert.deepEqual(shown(charts.get("p3|adhoc")), ["a", "c"]);
});

test("a hidden lane comes up hidden and says so; showing it is stored", () => {
  ingest("!pd 1 f:u1:/b0,b1");
  ingest("!ps 1 100 03");
  const lane = digitalLanes.get("p1|b1");
  assert.equal(lane.show, false);
  assert.equal(lane.rowEl.classList.contains("off"), true);
  assert.equal(lane.nameEl.getAttribute("aria-pressed"), "false");
  assert.equal(digitalLanes.get("p1|b0").show, true);
  lane.nameEl.onclick({});
  assert.deepEqual(stored("mcuscope.hidden").lanes, []);
});

test("each panel takes its own stored window, else the group's; a shift-click replaces them", () => {
  clearAllCharts();
  assert.equal(widestWindow(), 300, "the history seed covers the widest remembered chart");
  ingest("!p 1000 a=1");
  ingest("!p 1000 a=1", "p2");
  assert.equal(charts.get("p1|adhoc").window, 300);
  assert.equal(charts.get("p2|adhoc").window, 5);
  buildDigitalHead();
  const lanesWin = env.byId("digitalHead").querySelector(".plot-win");
  assert.equal(lanesWin.children[1].getAttribute("aria-checked"), "true", "the lanes' own 30 s");
  charts.get("p2|adhoc").winEl.children[1].emit("click", {});
  assert.deepEqual(stored("mcuscope.plotWindows").own, { "p1|adhoc": 300, lanes: 30, "p2|adhoc": 30 });
  charts.get("p2|adhoc").winEl.children[1].emit("click", { shiftKey: true });
  assert.deepEqual(stored("mcuscope.plotWindows"), { group: 30, own: {} });
});

test("the hidden store is bounded, dropping the oldest choices", () => {
  saveShown("charts", Array.from({ length: 1500 }, (_, i) => [`p9|adhoc|n${i}`, false]));
  assert.equal(stored("mcuscope.hidden").charts.length, 1000);
  assert.equal(isHidden("charts", "p9|adhoc|n1499"), true);
  assert.equal(isHidden("charts", "p9|adhoc|n0"), false);
});

test("what another tab stored since is kept by the next write", () => {
  env.store.set("mcuscope.hidden", JSON.stringify({ charts: ["other|adhoc|x"], lanes: [] }));
  saveShown("charts", [["mine|adhoc|y", false]]);
  assert.deepEqual(stored("mcuscope.hidden").charts, ["other|adhoc|x", "mine|adhoc|y"]);
  env.store.set("mcuscope.plotWindows", JSON.stringify({ group: 30, own: { "other|adhoc": 5 } }));
  ingest("!p 1000 a=1", "p9");
  charts.get("p9|adhoc").el.querySelectorAll("button").find((b) => b.dataset.secs === "300").emit("click", {});
  assert.deepEqual(stored("mcuscope.plotWindows").own, { "other|adhoc": 5, "p9|adhoc": 300 });
});

test("a refused write keeps this page's toggles, and holds back that key alone until one works", () => {
  const ls = globalThis.localStorage, set = ls.setItem;
  const mine = () => stored("mcuscope.hidden").charts;
  ls.setItem = () => { throw new Error("quota"); };
  try {
    saveShown("charts", [["q|adhoc|1", false]]);
    saveShown("charts", [["q|adhoc|2", false]]);
  } finally { ls.setItem = set; }
  assert.deepEqual([isHidden("charts", "q|adhoc|1"), isHidden("charts", "q|adhoc|2")], [true, true]);

  env.store.set("mcuscope.plotWindows", JSON.stringify({ group: 30, own: { "other|adhoc": 5 } }));
  ingest("!p 1000 a=1", "p8");
  charts.get("p8|adhoc").el.querySelectorAll("button").find((b) => b.dataset.secs === "300").emit("click", {});
  assert.deepEqual(stored("mcuscope.plotWindows").own, { "other|adhoc": 5, "p8|adhoc": 300 },
    "the windows were never refused, so another tab's still count");

  saveShown("charts", [["q|adhoc|3", false]]);
  assert.deepEqual(mine().filter((k) => k.startsWith("q|")), ["q|adhoc|1", "q|adhoc|2", "q|adhoc|3"]);
  env.store.set("mcuscope.hidden", JSON.stringify({ charts: [...mine(), "tab2|adhoc|x"], lanes: [] }));
  saveShown("charts", [["q|adhoc|4", false]]);
  assert.ok(mine().includes("tab2|adhoc|x"), "a write that worked reads the other tab's again");
});
