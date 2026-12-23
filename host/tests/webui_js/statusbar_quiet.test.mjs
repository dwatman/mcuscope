// statusbar.js portQuiet: what a port that shows no new lines is doing, on its chip.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
let port;
globalThis.fetch = async () => ({ ok: true, status: 200,
  json: async () => ({ version: "1", uptime_s: 1, ports: [port] }) });
const { portQuiet, refreshStatus } = await import(webuiUrl("statusbar.js"));

const pt = (over) => ({ alias: "b", device: "COM3", baud: 9600, connected: true, lines_rx: 0,
                        rx_idle_s: 0.2, rx_pending: null, ...over });
const plain = (q) => q && q.text.replace(/[\u2068\u2069]/g, "");

test("each kind of quiet is told from the others", () => {
  assert.equal(portQuiet(pt({})), null, "bytes are arriving");
  assert.equal(portQuiet(pt({ rx_idle_s: 9.9 })), null);
  assert.equal(plain(portQuiet(pt({ rx_idle_s: 600 }))), "silent 10m");
  assert.equal(plain(portQuiet(pt({ rx_idle_s: null }))), "nothing received");
  const wrong = portQuiet(pt({ rx_pending: { bytes: 812, text: null } }));
  assert.deepEqual([wrong.text, wrong.bad], ["812 B, no line ending", true]);
  assert.match(wrong.why, /812 bytes received with no line ending \(wrong baud rate\?\)/);
  const prompt = portQuiet(pt({ rx_idle_s: 60, rx_pending: { bytes: 8, text: "uart:~$" } }));
  assert.deepEqual([plain(prompt), prompt.bad], ["pending: uart:~$, silent 1m", false]);
});

test("a long pending text is cut on the chip and whole in the hover", () => {
  const text = "x".repeat(80);
  const q = portQuiet(pt({ rx_pending: { bytes: 80, text } }));
  assert.ok(plain(q).length < 40 && q.why.includes(text));
});

test("a port that is down, or an older daemon, says nothing", () => {
  assert.equal(portQuiet(pt({ connected: false, rx_idle_s: 600 })), null);
  assert.equal(portQuiet({ alias: "b", connected: true }), null);
});

test("the chip follows every poll without being rebuilt", async () => {
  const cell = () => env.byId("ports").children[0].children.find((c) => c.className.startsWith("meta quiet"));
  port = pt({ rx_pending: { bytes: 5, text: null } });
  await refreshStatus(true);
  const first = cell();
  assert.deepEqual([first.textContent, first.hidden, first.className],
    ["5 B, no line ending", false, "meta quiet drop"]);
  port = pt({});
  await refreshStatus(true);
  assert.equal(cell(), first, "the chip kept its buttons, and their focus");
  assert.deepEqual([first.textContent, first.hidden, first.className], ["", true, "meta quiet"]);
});
