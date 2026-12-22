// cmdbar.js: the picked port survives a reload (SPEC 9.1). It is taken up from the first list of
// attached ports only: a board attaching later must not move the target of a line being typed.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };

const { state } = await import(webuiUrl("state.js"));
const KEY = "mcuscope.cmdPort";
let n = 0;
// A page load: a fresh copy of the module over whatever the store holds.
async function load() {
  const sel = env.byId("cmdPort");
  sel.handlers.clear();
  sel.textContent = "";
  state.knownAliases = [];
  const mod = await import(webuiUrl("cmdbar.js") + `?load=${++n}`);
  mod.initCmdBar();
  return (aliases) => { state.knownAliases = aliases; mod.populateCmdPort(); return sel.value; };
}

test("a stored pick is selected once the ports are known", async () => {
  env.store.set(KEY, "motor");
  const ports = await load();
  assert.equal(env.byId("cmdPort").value, "auto", "nothing is attached yet");
  assert.equal(ports(["motor", "node"]), "motor");
});

test("a stored pick that is not attached leaves auto, also when it attaches later", async () => {
  env.store.set(KEY, "motor");
  const ports = await load();
  assert.equal(ports(["node"]), "auto");
  assert.equal(ports(["node", "motor"]), "auto", "the target moved under the user");
  assert.equal(env.store.get(KEY), "motor", "and the next load may still find it");
});

test("a pick is stored, and going back to auto forgets it", async () => {
  env.store.delete(KEY);
  const ports = await load();
  ports(["motor", "node"]);
  const sel = env.byId("cmdPort");
  sel.value = "node";
  sel.emit("change", {});
  assert.equal(env.store.get(KEY), "node");
  sel.value = "auto";
  sel.emit("change", {});
  assert.equal(env.store.has(KEY), false);
});
