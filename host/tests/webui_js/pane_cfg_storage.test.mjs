// pane.js paneCfgFromStorage: a well-typed pane config is kept as it is. The per-field fallback
// through termState is pinned in terminal_createpane.

import test from "node:test";
import assert from "node:assert/strict";
import { paneCfgFromStorage, ALL_CHANS } from "../../mcuscope/webui/pane.js";

test("paneCfgFromStorage keeps a well-typed config as it is", () => {
  assert.deepEqual(paneCfgFromStorage({ port: "sim", channels: ["cmd", "resp"], data: true, regex: "ERR" }),
    { port: "sim", channels: ["cmd", "resp"], data: true, regex: "ERR", slow: false, can: null });
  assert.deepEqual(paneCfgFromStorage("x"), { port: "all", channels: ALL_CHANS, data: false, regex: "", slow: false, can: null });
  assert.deepEqual(paneCfgFromStorage({ port: "", channels: [1, "sys"], data: "yes", regex: 5 }),
    { port: "all", channels: ["sys"], data: false, regex: "", slow: false, can: null });
});

test("a CAN id click's stash is kept only beside the pattern it applied, each field checked", () => {
  const can = (c, regex = "^!can") => paneCfgFromStorage({ regex, can: c }).can;
  const good = { pattern: "^!can", port: "p1", prev: { regex: "mine", port: "p2", event: false, data: true } };
  assert.deepEqual(can(good), good);
  assert.equal(can(good, "edited"), null);
  assert.equal(can({ pattern: "^!can", prev: null }), null);
  assert.equal(can({ pattern: "", prev: {} }, ""), null);
  assert.deepEqual(can({ pattern: "^!can", port: 4, prev: { regex: 1, port: 2, event: "x", data: 1 } }),
    { pattern: "^!can", port: null, prev: { regex: "", port: "all", event: true, data: false } });
});
