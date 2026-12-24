// pane.js: a background colour is not a text colour, whatever numbers it is written with.

import test from "node:test";
import assert from "node:assert/strict";
import { sgrRuns } from "../../mcuscope/webui/pane.js";

test("an extended background colour alone leaves the text uncoloured", () => {
  for (const code of ["48;5;31", "48;2;1;31;33", "48:5:31"]) {
    const { text, runs } = sgrRuns(`\x1b[${code}mx`);
    assert.deepEqual([text, runs], ["x", []], code);
  }
});

test("an extended background colour keeps the text colour in force", () => {
  for (const code of ["48;5;31", "48;2;1;31;33", "48:5:31"]) {
    assert.deepEqual(sgrRuns(`\x1b[32;${code}mx`).runs, [{ from: 0, to: 1, colour: 2 }], code);
  }
});
