// terminal.js: the export dialog says which of the pane's filters apply (SPEC 9.1).

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick, makePane } from "./dom_stub.mjs";
import { installExportDaemon } from "./exportdlg_guards.mjs";

const env = installDom();
installExportDaemon(env);
const { applyRegex, exportPane } = await import(webuiUrl("terminal.js"));
const { openExportDialog } = await import(webuiUrl("exportdlg.js"));

const note = () => env.byId("expNote").textContent.replace(/[\u2068\u2069]/g, "");
async function open(pane) { exportPane(pane); await tick(0); }

test("an unfiltered pane says nothing", async () => {
  await open(makePane());
  assert.equal(env.byId("expNote").hidden, true);
  assert.equal(note(), "");
});

test("port, channels and regex are each named", async () => {
  const pane = makePane();
  pane.port = "motor";
  pane.channels = new Set(["event", "debug"]);
  applyRegex(pane, "ERR|WARN");
  await open(pane);
  assert.equal(env.byId("expNote").hidden, false);
  assert.equal(note(), "This pane's filter applies: port motor, channels dbg evt, regex ERR|WARN");
});

test("a pattern the pane refused is not claimed, and another panel's dialog drops the note", async () => {
  const pane = makePane();
  pane.port = "motor";
  applyRegex(pane, "(");
  await open(pane);
  assert.equal(note(), "This pane's filter applies: port motor");
  openExportDialog({ kind: "can", watermark: null, shown: null, options: [], build: () => null });
  await tick(0);
  assert.equal(env.byId("expNote").hidden, true);
});

test("hidden data lines are named, and left out of the file; with EVT off there are none to name", async () => {
  const pane = makePane({ data: false });
  await open(pane);
  assert.equal(note(),
    "This pane's filter applies: no plot or CAN data lines (tick data on the pane to include them)");
  pane.channels = new Set(["debug"]);
  await open(pane);
  assert.equal(note(), "This pane's filter applies: channels dbg");
});
