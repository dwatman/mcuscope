// terminal.js: copying from a pane. A selection over lines gives each as one line of `mcu lines`
// text; the browser's own text put every cell (time, port, channel, message) on a line of its own.
// A selection inside one message, and a double-click, give the message without colour codes.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makeRow, FakeEl, tick } from "./dom_stub.mjs";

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

const { state, buffer, pushBuffer } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
const { copyLine } = await import(webuiUrl("pane.js"));
for (let id = 1; id <= 4; id++) pushBuffer(makeRow(id, { raw: `\x1b[31mline ${id}\x1b[0m` }));
state.maxId = 4;
T.initTerminal();
const pane = T.panes[0];

// A selection from the start of line `from` to line `to`: `texts` is what the range holds of each
// row, by index, so a row the drag only touched the edge of has "".
globalThis.Range = { START_TO_START: 0, END_TO_END: 2 };
let selection = null;
env.document.getSelection = () => selection;
env.document.createRange = () => {
  let el = null;
  return { selectNodeContents(e) { el = e; }, setStart() {}, setEnd() {}, toString: () => selection.texts.get(el) ?? "" };
};
function select(texts, container = pane.vlist, start = pane.vlist) {
  const els = pane.vlist.children;
  selection = { isCollapsed: false, rangeCount: 1, texts: new Map(Object.entries(texts).map(([i, t]) => [els[i], t])),
    getRangeAt: () => ({ commonAncestorContainer: container, startContainer: start, endContainer: container, intersectsNode: (e) => selection.texts.has(e),
                         compareBoundaryPoints: () => 0 }) };
}
function copy() {
  const got = { text: null, prevented: false };
  env.document.emit("copy", { target: pane.scrollEl, clipboardData: { setData: (t, v) => { assert.equal(t, "text/plain"); got.text = v; } },
                               preventDefault() { got.prevented = true; } });
  return got;
}

test("each selected row is copied whole, one line each, with no colour codes", () => {
  select({ 0: "ne 1", 1: "line 2", 2: "" });
  const got = copy();
  assert.equal(got.text, [1, 2].map((id) => copyLine(buffer[id - 1], false) + "\n").join(""));
  assert.ok(!got.text.includes("\x1b"));
  assert.ok(got.prevented, "or the browser writes its own text over it");
});

test("the port is in the copy while the pane shows it", () => {
  T.setKnownPorts(["p1", "p2"]);
  select({ 0: "line 1" });
  assert.match(copy().text, / \[p1\]  debug\| line 1\n$/);
  T.setKnownPorts(["p1"]);
});

test("words inside one message, and an empty selection, are left to the browser", () => {
  const msg = pane.vlist.children[0].children.find((c) => c.className === "msg");
  select({ 0: "ne" }, msg);
  assert.deepEqual(copy(), { text: null, prevented: false });
  selection.isCollapsed = true;
  assert.deepEqual(copy(), { text: null, prevented: false });
});

test("words of a marker, or a selection reaching into another pane, are the browser's too", () => {
  const cell = pane.vlist.children[0].children[0].appendChild(new FakeEl("span"));
  select({ 0: "x" }, cell);
  assert.equal(copy().text, null, "any one cell, not the message alone");
  select({ 0: "line 1", 1: "line 2" }, new FakeEl("div"));
  assert.equal(copy().text.split("\n").length, 3, "a drag released over the footer is still this pane's rows");
  const page = new FakeEl("body");
  select({ 0: "line 1", 1: "line 2" }, page, page);
  assert.equal(copy().text, null, "select-all is the whole page, not the rows drawn");
  select({ 0: "line 1", 1: "line 2" }, new FakeEl("div"));
  env.byId("addPaneBtn").emit("click");
  const other = T.panes.at(-1);
  selection.texts.set(other.vlist.children[0], "line 1");
  assert.deepEqual(copy(), { text: null, prevented: false }, "half of it would be lost without a word");
  other.el.querySelector(".closepane").emit("click");
});

test("a double-click copies the message without its colour codes", async () => {
  let clip = null;
  Object.defineProperty(globalThis, "navigator", { configurable: true,
    value: { clipboard: { writeText: async (t) => { clip = t; } } } });
  pane.vlist.emit("dblclick", { target: pane.vlist.children[2].children[0] });
  pane.scrollEl.emit("dblclick", { target: pane.vlist.children[2].children[0] });
  await tick();
  assert.equal(clip, "line 3");
});
