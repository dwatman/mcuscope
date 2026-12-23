// exportdlg.js: the clock range remembered from the last export, as the dialog opens with it.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";
import { installExportDaemon } from "./exportdlg_guards.mjs";

process.env.TZ = "Asia/Tokyo";   // a zone with an offset: under UTC a mix-up of the two passes

const env = installDom();
installExportDaemon(env, [{ id: 4, name: "run-a", lines: 120, started_ts: 1000, ended_ts: 2000, auto: false }]);
const { initCan } = await import(webuiUrl("can.js"));
const { initExportDialog } = await import(webuiUrl("exportdlg.js"));
initExportDialog();
initCan();

async function openWith(range) {
  env.store.set("mcuscope.exportRange", JSON.stringify(range));
  env.byId("canExport").emit("click");
  await tick();   // the sessions fetch
}

test("a remembered clock range comes back as the local time it was typed in", async () => {
  const from = new Date(2026, 0, 8, 4, 3, 5).getTime() / 1000;   // local, single digits throughout
  await openWith({ mode: "clock", session: null, fromTs: from, toTs: null });
  assert.equal(env.byId("expFrom").value, "2026-01-08T04:03:05");
  assert.equal(env.byId("expTo").value, "", "an open end stays open");
});

test("only the fields of the range choice in force can be edited", async () => {
  const off = () => ["expSession", "expFrom", "expTo"].map((id) => env.byId(id).disabled);
  await openWith({ mode: "clock", session: null, fromTs: 1000, toTs: null });
  assert.deepEqual(off(), [true, false, false]);
  await openWith({ mode: "session", session: "run-a", fromTs: null, toTs: null });
  assert.deepEqual(off(), [false, true, true]);
});
