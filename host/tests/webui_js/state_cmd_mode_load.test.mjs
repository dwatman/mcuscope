// state.js: the send mode picked per port outlives a reload.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
env.store.set("mcuscope.cmdMode", JSON.stringify({ mcu: "raw", console: "cmd", odd: "bogus" }));
const { state, getCmdMode } = await import(webuiUrl("state.js"));

test("stored send modes win over what the port would default to", () => {
  state.portTarget = { mcu: "charger", odd: "charger" };   // both answered OK monitor
  assert.equal(getCmdMode("console"), "cmd");
  assert.equal(getCmdMode("mcu"), "raw");
  assert.equal(getCmdMode("odd"), "cmd", "a stored value that is no mode leaves the default");
});
