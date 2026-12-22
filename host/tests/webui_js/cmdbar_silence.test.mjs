// cmdbar.js silenceText: what a /cmd timeout says the port did instead of answering.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
let answer = {};
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => answer });

const { state } = await import(webuiUrl("state.js"));
const { setKnownPorts } = await import(webuiUrl("terminal.js"));
const { initCmdBar, setCmdMode, silenceText } = await import(webuiUrl("cmdbar.js"));
initCmdBar();

test("each kind of silence reads differently, and an answer without the counts claims none", () => {
  const say = (rx_lines, rx_bytes, ever_answered) => silenceText({ rx_lines, rx_bytes, ever_answered });
  assert.equal(silenceText({}), "");
  assert.equal(say(0, 0, false), "; the port sent nothing meanwhile");
  assert.equal(say(0, 1, true), "; it sent 1 byte with no line ending (wrong baud rate?)");
  assert.equal(say(1, 9, true), "; it sent 1 other line");
  assert.equal(say(12, 99, false),
    "; it sent 12 other lines, but has not answered as a monitor since the daemon started; for a plain console use raw mode");
});

test("the result strip carries it", async () => {
  state.portEol = Object.create(null); state.portTarget = Object.create(null);
  setKnownPorts(["b"]);
  setCmdMode("cmd");
  answer = { status: "timeout", rx_lines: 0, rx_bytes: 0, ever_answered: false };
  env.byId("cmdInput").value = "ping";
  env.byId("cmdInput").emit("keydown", { key: "Enter", preventDefault() {} });
  for (let i = 0; i < 4; i++) await tick(0);
  assert.match(env.byId("cmdResult").textContent, /no response in 1000 ms; the port sent nothing meanwhile/);
});
