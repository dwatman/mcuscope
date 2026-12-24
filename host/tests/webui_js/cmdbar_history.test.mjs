// cmdbar.js: walking the command history with the arrow keys.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
localStorage.setItem("cmdHistory", JSON.stringify(["one", "two"]));
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ ports: [] }) });
const { initCmdBar } = await import(webuiUrl("cmdbar.js"));
initCmdBar();

const input = env.byId("cmdInput");
const press = (key) => { input.emit("keydown", { key, preventDefault() {} }); return input.value; };

test("ArrowDown walks back through the history to the line being typed", () => {
  input.value = "half typed";
  assert.deepEqual(["ArrowUp", "ArrowUp", "ArrowDown", "ArrowDown"].map(press), ["two", "one", "two", "half typed"]);
  assert.equal(press("ArrowDown"), "half typed", "past the draft there is nothing");
  assert.equal(press("ArrowUp"), "two", "and the next walk starts at the newest again");
});
