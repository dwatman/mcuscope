// terminal.js buildLine: a coloured line shows its colours and no escape codes, the pattern's hit
// is marked across them, and a firmware line that names an error or warning is tinted.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, makePane, makeRow } from "./dom_stub.mjs";

installDom();
const T = await import(webuiUrl("terminal.js"));

const E = "\x1b[";
function line(raw, { regex = "", chan = "debug" } = {}) {
  const pane = makePane();
  if (regex) T.applyRegex(pane, regex);
  pane.rows = [makeRow(1, { raw, chan })];
  T.render(pane);
  return pane.vlist.children[0];
}
const msg = (ln) => ln.children.find((c) => c.className === "msg");
const shape = (el) => el.children.map((c) => [c.tagName === "#TEXT" ? "" : c.className || c.tagName, c.textContent]);

test("colours become classes, never styles, and the text carries no codes", () => {
  const m = msg(line(`${E}0;32mI (5) app: up${E}0m done`));
  assert.equal(m.textContent, "I (5) app: up done");
  assert.equal(m.title, "I (5) app: up done");
  assert.deepEqual(shape(m), [["sgr2", "I (5) app: up"], ["", " done"]]);
});

test("a hit is marked across a colour edge, for either form of the line", () => {
  const raw = `${E}31mbad${E}0m value`;
  assert.deepEqual(shape(msg(line(raw, { regex: "ad va" }))),
    [["sgr1", "b"], ["MARK", "ad"], ["MARK", " va"], ["", "lue"]]);
  assert.deepEqual(shape(msg(line(raw, { regex: "31mbad" }))), [["MARK", "bad"], ["", " value"]],
    "a pattern naming the code marks the text it covers");
  assert.equal(msg(line("plain", { regex: "la" })).textContent, "plain");
});

test("a pane pattern keeps a line by its captured or its colour-free form", () => {
  const pane = makePane(), row = makeRow(1, { raw: `${E}31mE (1) x${E}0m` });
  for (const [re, want] of [["^E ", true], ["\\[31m", true], ["^x", false]]) {
    T.applyRegex(pane, re);
    assert.equal(T.matches(pane, row), want, re);
  }
});

test("a debug line naming a level is tinted, unless the board coloured it or it is not debug", () => {
  assert.match(line("ERROR: adc").className, /\blvl-err\b/);
  assert.match(line("WARN low").className, /\blvl-warn\b/);
  assert.doesNotMatch(line("all good").className, /lvl-/);
  assert.doesNotMatch(line(`${E}31mERROR${E}0m`).className, /lvl-/, "its own colour stands");
  assert.doesNotMatch(line("sent ERROR", { chan: "cmd" }).className, /lvl-/);
});

test("the stylesheet has a colour for every class a line can carry", () => {
  const css = readFileSync(new URL("../../mcuscope/webui/style.css", import.meta.url), "utf8");
  for (let n = 0; n < 16; n++) assert.match(css, new RegExp(`\\.sgr${n}\\b`), `sgr${n}`);
  for (const l of ["err", "warn"]) assert.match(css, new RegExp(`\\.lvl-${l}\\b`));
});
