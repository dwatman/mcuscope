// terminal.js: a selection over lines that have scrolled out of the page. Only a screenful of rows
// is in the DOM and a browser selection dies with the elements it ends in, so a drag that scrolled
// the list copied only what was on screen at the end of it, or nothing.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makeRow, FakeEl } from "./dom_stub.mjs";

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

const { state, pushBuffer } = await import(webuiUrl("state.js"));
const T = await import(webuiUrl("terminal.js"));
for (let id = 1; id <= 400; id++) pushBuffer(makeRow(id, { raw: `line ${id}` }));
state.maxId = 400;
T.initTerminal();
const pane = T.panes[0];
const H = 18;

// The page's selection, from the line element `from` to `to`. `edge` is an end the drag only
// reached the start of, so the range holds none of its text.
globalThis.Range = { START_TO_START: 0, END_TO_END: 2 };
let selection = null;
env.document.getSelection = () => selection;
env.document.createRange = () => {
  let el = null;
  return { selectNodeContents(e) { el = e; }, setStart() {}, setEnd() {},
           toString: () => ([selection.edge].flat().includes(el) ? "" : el.textContent) };
};
function select(from, to, edge = null) {
  const cell = (ln) => ln.children[0];
  const inside = (el) => {
    const kids = pane.vlist.children, at = kids.indexOf(el);
    return at >= kids.indexOf(from) && at <= kids.indexOf(to);
  };
  selection = { isCollapsed: false, rangeCount: 1, edge, anchorNode: cell(from), focusNode: cell(to),
    getRangeAt: () => ({ commonAncestorContainer: pane.vlist, startContainer: cell(from), endContainer: cell(to),
                         intersectsNode: inside, compareBoundaryPoints: () => 0 }) };
}
function copied() {
  let text = null;
  env.document.emit("copy", { target: pane.scrollEl, preventDefault() {},
                              clipboardData: { setData: (_t, v) => { text = v; } } });
  return text;
}
const ids = (text) => [...text.matchAll(/line (\d+)$/gm)].map((m) => Number(m[1]));
const span = (a, b) => Array.from({ length: b - a + 1 }, (_, i) => a + i);
const drawn = (id) => pane.vlist.children.find((el) => el.__row.id === id);
const inOrder = () => pane.vlist.children.every((el, i, a) => !i || a[i - 1].__row.id < el.__row.id);

function scrollTo(line) {
  pane.scrollEl.scrollTop = (line - 1) * H;
  T.panes.forEach((p) => p === pane && T.render(p));
}

function paused() {
  selection = null;
  T.setAutoscroll(pane, false);
}

test("a drag that scrolls the list keeps the line it started on, and copies every line between", () => {
  paused();
  scrollTo(100);
  const start = drawn(105);
  select(start, drawn(110));
  scrollTo(300);
  assert.equal(drawn(105), start, "the same element, or the browser's selection is gone");
  assert.ok(start.classList.contains("offview") && inOrder());
  select(start, drawn(305));
  assert.deepEqual(ids(copied()), span(105, 305));
});

test("both ends survive scrolling away before the copy, and return to their places", () => {
  paused();
  scrollTo(100);
  const start = drawn(105), end = drawn(108);
  select(start, end);
  scrollTo(10);
  assert.ok(drawn(105) === start && drawn(108) === end && inOrder());
  assert.deepEqual(ids(copied()), span(105, 108));
  scrollTo(100);
  assert.ok(drawn(105) === start && drawn(108) === end && inOrder());
  assert.equal(pane.vlist.children.filter((el) => el.classList.contains("offview")).length, 0);
  assert.equal(new Set(pane.vlist.children.map((el) => el.__row.id)).size, pane.vlist.children.length);
});

test("an end the drag only touched is not copied, wherever the list is scrolled to", () => {
  paused();
  scrollTo(100);
  const start = drawn(105), end = drawn(108);
  select(start, end, end);
  scrollTo(300);
  assert.deepEqual(ids(copied()), span(105, 107));
});

test("a row kept for a selection goes with the next draw after the selection does", () => {
  paused();
  scrollTo(100);
  select(drawn(105), drawn(108));
  scrollTo(300);
  selection = null;
  scrollTo(200);
  assert.equal(drawn(105), undefined);
});

test("a selected row is drawn again when the regex marks something in it", () => {
  paused();
  scrollTo(100);
  const start = drawn(105);
  select(start, drawn(110));
  pane.regex = /line/;
  T.render(pane);
  assert.equal(drawn(105).querySelectorAll("mark").length, 1);
  pane.regex = null;
});

test("lines trimmed from the pane since they were selected are said to be missing", () => {
  paused();
  scrollTo(100);
  const start = drawn(105);
  select(start, drawn(110));
  const all = pane.rows;
  pane.rows = all.slice(200);      // what a VIEW_MAX trim leaves: lines 201 on
  scrollTo(20);
  select(start, drawn(225));
  const text = copied();
  assert.match(text, /^.*line 105\n\(any other lines selected here are no longer in the pane\)\n.*line 201\n/);
  assert.deepEqual(ids(text), [105, ...span(201, 225)]);
  pane.rows = all;
});

test("a selection trimmed from the pane whole still copies the lines it started and ended in", () => {
  paused();
  scrollTo(100);
  const start = drawn(105), end = drawn(110);
  select(start, end);
  const all = pane.rows;
  pane.rows = all.slice(200);
  scrollTo(20);
  assert.match(copied(), /^.*line 105\n\(any other lines selected here are no longer in the pane\)\n.*line 110\n$/);
  select(start, start);
  assert.deepEqual(ids(copied()), [105]);
  pane.rows = all;
});

test("a trimmed end the drag only touched still has the lines missing after it announced", () => {
  const notice = "(any other lines selected here are no longer in the pane)";
  const all = pane.rows;
  for (const [touched, want] of [[105, [notice, "line 110"]], [110, ["line 105", notice]]]) {
    paused();
    scrollTo(100);
    const start = drawn(105), end = drawn(110);
    select(start, end, touched === 105 ? start : end);
    pane.rows = all.slice(200);
    scrollTo(20);
    const lines = copied().trimEnd().split("\n");
    assert.deepEqual(lines.map((l, i) => l.endsWith(want[i])), [true, true], lines.join("|"));
    if (touched === 105) {
      select(start, drawn(225), start);
      const text = copied();
      assert.ok(text.startsWith(notice + "\n"), text.slice(0, 80));
      assert.deepEqual(ids(text), span(201, 225));
    }
    pane.rows = all;
  }
});

test("a drag that only touched both its end lines copies the lines between, scrolled away or not", () => {
  paused();
  scrollTo(100);
  const start = drawn(105), end = drawn(110);
  select(start, end, [start, end]);
  assert.deepEqual(ids(copied()), span(106, 109));
  scrollTo(300);
  assert.deepEqual(ids(copied()), span(106, 109));
});
