// A pane a CAN id click filtered comes back from a reload with "unfilter" still able to restore
// its pattern, port, event channel and DATA chip. The store is filled before the modules load.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installDom, webuiUrl, FakeEl } from "./dom_stub.mjs";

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

env.store.set("termState", JSON.stringify({ timeMode: "abs", panes: [{
  port: "p1", channels: ["debug", "event"], data: true, regex: "^!can 100",
  can: { pattern: "^!can 100", port: "p1", prev: { regex: "mine", port: "all", event: false } },
}] }));

const T = await import(webuiUrl("terminal.js"));
const C = await import(webuiUrl("can.js"));
C.setPaneFilter(T.filterPaneTo);   // app.js's wiring
C.initCan();
env.byId("canFilterClear").hidden = true;   // as index.html has it
T.initTerminal();

test("unfilter works after a reload, and the reload does not drop the stored stash", () => {
  const pane = T.panes[0], unfilter = env.byId("canFilterClear");
  assert.equal(pane.regexSrc, "^!can 100");
  assert.equal(pane.data, true);
  assert.equal(unfilter.hidden, false);
  assert.equal(JSON.parse(env.store.get("termState")).panes[0].can.prev.regex, "mine");
  unfilter.emit("click");
  assert.deepEqual([pane.regexSrc, pane.port, [...pane.channels], pane.data], ["mine", "all", ["debug"], false]);
  assert.equal(JSON.parse(env.store.get("termState")).panes[0].can, null);
});
