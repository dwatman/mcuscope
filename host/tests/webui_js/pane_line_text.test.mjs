// pane.js: colour codes, the level tint, the pattern rule and copied text, all of one line.

import test from "node:test";
import assert from "node:assert/strict";
import { sgrRuns, textPieces, lineLevel, copyLine, matchesRaw, withoutSgr, hostTime } from "../../mcuscope/webui/pane.js";

const E = "\x1b[";
const runs = (raw) => sgrRuns(raw).runs.map((r) => [sgrRuns(raw).text.slice(r.from, r.to), r.colour]);

test("each stretch of text takes the foreground colour in force", () => {
  assert.equal(sgrRuns("plain").text, "plain");
  assert.deepEqual(runs("plain"), []);
  assert.deepEqual(runs(`${E}0;31mE (1) x${E}0m`), [["E (1) x", 1]]);
  assert.deepEqual(runs(`a${E}32mb${E}1mc${E}39md${E}95me${E}mf`), [["b", 2], ["c", 2], ["e", 13]]);
  assert.equal(sgrRuns(`a${E}32mb${E}0mc`).text, "abc");
});

test("a colour's own parameters are never read as another colour", () => {
  assert.deepEqual(runs(`${E}38;5;9mx`), [["x", 9]]);
  assert.deepEqual(runs(`${E}38;5;200mx`), [], "past the 16 the page has");
  assert.deepEqual(runs(`${E}38;2;31;32;33mx`), []);
  assert.deepEqual(runs(`${E}48;5;31;32mx`), [["x", 2]], "a background is read past");
  assert.deepEqual(runs(`${E}38:5:4mx`), [["x", 4]]);
  assert.deepEqual(runs(`${E}41mx`), []);
});

test("any other escape stays in the text as it came", () => {
  assert.equal(withoutSgr("\x1b[2Jx\x07"), "\x1b[2Jx\x07");
  assert.equal(sgrRuns("\x1b[2Jx").text, "\x1b[2Jx");
});

test("an index into the captured line maps onto the shown text, one inside a code to its edge", () => {
  const { text, at } = sgrRuns(`ab${E}31mcd${E}0m`);
  assert.equal(text, "abcd");
  assert.deepEqual([0, 2, 4, 7, 8, 9, 13].map(at), [0, 2, 2, 2, 3, 4, 4]);
});

test("text is cut at every colour and match edge, and nothing is lost", () => {
  const { text, runs: r } = sgrRuns(`one ${E}31mtwo three${E}0m four`);
  const pieces = textPieces(text, r, { from: 2, to: 7 });
  assert.equal(pieces.map((p) => p.text).join(""), text);
  assert.deepEqual(pieces, [
    { text: "on", colour: null, mark: false }, { text: "e ", colour: null, mark: true },
    { text: "two", colour: 1, mark: true }, { text: " three", colour: 1, mark: false },
    { text: " four", colour: null, mark: false }]);
  assert.deepEqual(textPieces("", [], null), []);
});

test("the level words are whole, in capitals, or a logger's own prefix", () => {
  for (const t of ["ERROR: x", "init FAILED", "x ERR 3", "E (120) wifi: lost", "[E] x", "<err> net: x", "ASSERT a.c:3", "HARD FAULT"]) {
    assert.equal(lineLevel(t), "err", t);
  }
  for (const t of ["WARNING: low", "WARN x", "W (12) x", "[W] x", "<wrn> x"]) assert.equal(lineLevel(t), "warn", t);
  for (const t of ["error count 0", "no errors", "ERRORS", "TERROR", "I (12) ok", "E 5", "x E (1)", "WARNED", "FAILS"]) {
    assert.equal(lineLevel(t), null, t);
  }
  assert.equal(lineLevel("WARN then ERROR"), "err", "the worse one");
});

test("a pattern matches the line as captured or without its colour codes, as the daemon reads it", () => {
  const raw = `${E}31mE (1)${E}0m x`;
  const m = (re) => matchesRaw((t) => re.test(t), raw);
  assert.equal(m(/^E \(1\) x$/), true);
  assert.equal(m(/\[31m/), true);
  assert.equal(m(/^x/), false);
  let calls = 0;
  matchesRaw(() => { calls += 1; return false; }, "plain");
  assert.equal(calls, 1, "a line with no colour is tried once");
});

test("a copied row is a line of `mcu lines`", () => {
  const ts = new Date(2026, 0, 2, 3, 4, 5, 67).getTime() / 1000;
  assert.equal(hostTime(ts), "03:04:05.067");
  const row = { ts, port: "b", chan: "debug", raw: `${E}31mboot\r\x85\u2028ok${E}0m` };
  assert.equal(copyLine(row, false), "03:04:05.067  debug| boot\\x0d\\x85\\u2028ok");
  assert.equal(copyLine({ ...row, port: "", raw: "x" }, true), "03:04:05.067 [-]  debug| x");
  assert.equal(copyLine({ ...row, chan: "marker", raw: "!m 1 go" }, true), "03:04:05.067 [b] marker| !m 1 go");
});
