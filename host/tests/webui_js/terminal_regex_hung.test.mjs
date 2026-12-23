// terminal.js watchRegex: the 250 ms budget is read between matches, and one match can run for
// minutes. The page hung in it, and with the pattern in localStorage every later load hung too.
// The armed patterns are noted while rows are matched; a load that finds the note treats them as
// dropped. And a pattern dropped by a live row leaves nothing filtered under a box that says the
// lines are unfiltered.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makeRow, FakeEl, tick } from "./dom_stub.mjs";
import { ALL_CHANS, newPaneModel, paneCfgFromStorage } from "../../mcuscope/webui/pane.js";

const env = installDom();
const tpl = readFileSync(new URL("../../mcuscope/webui/index.html", import.meta.url), "utf8")
  .match(/<template id="paneTpl">([\s\S]*?)<\/template>/)[1];
const tplRoot = new FakeEl("div");
for (const m of tpl.matchAll(/<(\w+)[^>]*\bclass="([^"]+)"/g)) {
  const el = new FakeEl(m[1]);
  el.className = m[2];
  tplRoot.appendChild(el);
}
env.byId("paneTpl").content.appendChild(tplRoot);
globalThis.fetch = async () => ({ ok: true, status: 200, headers: { get: () => null },
                                  json: async () => ({ lines: [], truncated: false }) });

const HANG = "^(\\w+\\s?)+$", WATCH = "mcuscope.regexWatch.";
const notes = () => [...env.store].filter(([k]) => k.startsWith(WATCH)).map(([, v]) => JSON.parse(v));
const cfg = (regex) => ({ port: "all", channels: ALL_CHANS, data: true, regex, can: null });
env.localStorage.setItem("termState", JSON.stringify({ timeMode: "host", panes: [cfg(HANG), cfg("ok$")] }));
env.localStorage.setItem(WATCH + "dead", JSON.stringify({ at: Date.now() - 60000, srcs: [HANG] }));
// Another tab, matching at this moment: its note is not this load's to take.
env.localStorage.setItem(WATCH + "busy", JSON.stringify({ at: Date.now() + 60000, srcs: ["ok$"] }));
const { state, buffer } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
T.initTerminal();
const [hung, fine] = T.panes;

test("a pattern the last page hung in comes back unarmed, its text kept and the box saying so", () => {
  assert.equal(hung.regex, null, "armed again, this load hangs as the last one did");
  assert.equal(hung.matchInput.value, HANG);
  assert.match(hung.matchInput.title, /UNFILTERED/);
  assert.ok(fine.regex, "the other pane's pattern had no part in it");
  assert.equal(env.localStorage.getItem(WATCH + "dead"), null, "the note is spent");
  assert.ok(env.localStorage.getItem(WATCH + "busy"), "and the working tab's is left alone");
  const saved = JSON.parse(env.localStorage.getItem("termState")).panes;
  assert.deepEqual(saved.map((p) => p.slow), [true, false], "and the load after this one is safe too");
  assert.equal(paneCfgFromStorage(saved[0]).slow, true);
});

test("the note stands while rows are matched and only then, beside other tabs' notes", () => {
  env.localStorage.removeItem(WATCH + "busy");
  env.localStorage.setItem(WATCH + "other", JSON.stringify({ at: 1, srcs: ["theirs"] }));   // hung
  let during = null;
  T.watchRegex(() => { during = notes(); });
  assert.deepEqual(during.map((n) => n.srcs), [["theirs"], ["ok$"]]);
  assert.deepEqual(notes().map((n) => n.srcs), [["theirs"]], "a working tab took a hung one's note with its own");
  assert.throws(() => T.watchRegex(() => { throw new Error("x"); }));
  assert.equal(notes().length, 1, "a throw is not a hang");
});

test("a pattern dropped on a live row re-selects the rows it had hidden", async () => {
  buffer.length = 0;
  for (let id = 1; id <= 6; id++) buffer.push(makeRow(id, { raw: id % 2 ? "x ok" : "x no" }));
  state.maxId = 6;
  T.rebuild(fine);
  assert.equal(fine.rows.length, 3, "setup");
  fine.regexBudget = -1;            // the next match overruns
  buffer.push(makeRow(7, { raw: "x no" }));
  state.maxId = 7;
  T.matches(fine, buffer.at(-1));   // api.js feedPanes
  assert.equal(fine.regex, null, "setup: dropped");
  await tick(60);
  assert.deepEqual(fine.rows.map((r) => r.id), [1, 2, 3, 4, 5, 6, 7],
    "the box says the lines are unfiltered over rows still filtered");
});

test("a pane with every chip off is kept so; unknown names alone are no choice", () => {
  assert.deepEqual(paneCfgFromStorage({ channels: [] }).channels, []);
  assert.equal(newPaneModel({ channels: [] }).channels.size, 0);
  assert.deepEqual(paneCfgFromStorage({ channels: ["bogus"] }).channels, ALL_CHANS);
  assert.equal(newPaneModel({}).channels.size, ALL_CHANS.length);
});

test("a gap divider is not counted as a line, drawn or new", () => {
  buffer.length = 0;
  buffer.push(makeRow(1), { id: 5, ts: 1, port: "", chan: "gap", raw: "gap: 4 lines not loaded" }, makeRow(6));
  state.maxId = 6;
  T.rebuild(fine);
  assert.match(fine.shownEl.textContent, /^2 /);
  T.setAutoscroll(fine, false);
  buffer.push({ id: 9, ts: 1, port: "", chan: "gap", raw: "gap: 3 lines not loaded" }, makeRow(10));
  state.maxId = 10;
  T.refresh(fine);
  assert.equal(fine.pending, 1);
});
