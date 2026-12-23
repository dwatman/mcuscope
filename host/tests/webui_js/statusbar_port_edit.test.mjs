// statusbar.js: clicking a chip's name opens the attach dialog filled in for that port, and Apply
// attaches it again only when a value the attach takes was changed.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
const BY_ID = "/dev/serial/by-id/usb-x";
const PORT = { alias: "brd", device: "/dev/ttyACM0", resolved_device: "/dev/ttyACM0", baud: 9600,
               eol: "crlf", identify: false, connected: true, serial_number: null, held: false };
const ENTRY = { alias: "brd", device: "/dev/ttyACM0", baud: 9600, autoconnect: true };
const OTHER = { alias: "z", device: "COM9", baud: 9600, autoconnect: true };

let ports = null;   // GET /ports, where it is ahead of the last /status
let port = PORT, saved = [], refuse = null, configDown = false, hold = null;
const sent = [];
globalThis.fetch = async (path, opt = {}) => {
  const p = String(path), method = opt.method || "GET";
  if (method !== "GET") sent.push([`${method} ${p}`, JSON.parse(opt.body)]);
  const ok = (body) => ({ ok: true, status: 200, json: async () => body });
  if (method === "POST" && refuse) return { ok: false, status: 400, json: async () => ({ error: refuse }) };
  if (p === "/status") return ok({ version: "1", uptime_s: 1, ports: [port] });
  if (p === "/ports" && method === "GET" && ports) return ok({ ports });
  if (p === "/devices") {
    if (hold) await hold;
    return ok({ devices: [{ device: "/dev/ttyACM0", by_id: BY_ID }, { device: "/dev/ttyACM1" }] });
  }
  if (p === "/config" && configDown) throw new Error("down");
  if (p === "/config") return ok({ ports: saved, revision: "r", restart_required: false });
  return ok({ ok: true });
};

const { initStatusbar, refreshStatus } = await import(webuiUrl("statusbar.js"));
initStatusbar();
const el = (id) => env.byId(id);
const settle = async () => { for (let i = 0; i < 8; i++) await tick(0); };

async function openFor(pt, config = []) {
  port = { ...PORT, ...pt }; saved = config; sent.length = 0; refuse = null;
  await refreshStatus(true);
  el("ports").children[0].children.find((c) => c.className === "alias").click();
  await settle();
}
async function apply() {
  el("dlgAttach").emit("click", {});
  await settle();
}
const body = (what) => sent.find(([w]) => w === what)?.[1];

test("the dialog opens with the port's own values", async () => {
  await openFor({}, [ENTRY]);
  assert.equal(el("attachDlg").hasAttribute("open"), true);
  assert.equal(el("attachTitle").textContent, "Port brd");
  assert.equal(el("dlgAttach").textContent, "Apply");
  assert.deepEqual([el("devSel").value, el("baudSel").value, el("attachEol").value, el("aliasInput").value],
    ["/dev/ttyACM0", "9600", "crlf", "brd"]);
  assert.equal(el("aliasInput").disabled, true);
  assert.equal(el("attachIdentify").checked, false);
  assert.equal(el("saveToConfig").checked, true, "the config attaches it at start");
});

test("a corrected baud rate attaches the same port again, and keeps the saved entry in place", async () => {
  await openFor({}, [ENTRY, OTHER]);
  el("baudSel").value = "115200";
  await apply();
  const want = { alias: "brd", device: "/dev/ttyACM0", baud: 115200, eol: "crlf", identify: false };
  assert.deepEqual(body("POST /ports"), want);
  assert.deepEqual(body("PUT /config/ports").ports, [{ ...want, autoconnect: true }, OTHER]);
  assert.equal(el("attachDlg").hasAttribute("open"), false);
});

test("applying with nothing changed does not reopen the port", async () => {
  await openFor({});
  await apply();
  assert.deepEqual(sent, []);
});

test("the reconnect box alone writes the config and leaves the port open", async () => {
  await openFor({}, [ENTRY]);
  el("saveToConfig").checked = false;
  await apply();
  assert.equal(body("POST /ports"), undefined);
  assert.equal(body("PUT /config/ports").ports[0].autoconnect, false);
  await openFor({}, [{ ...ENTRY, autoconnect: false }]);
  assert.equal(el("saveToConfig").checked, false);
});

test("a config that cannot be read still opens the dialog", async () => {
  configDown = true;
  await openFor({}, [ENTRY]);
  configDown = false;
  assert.equal(el("dlgAttach").disabled, false);
  assert.equal(el("saveToConfig").checked, false);
});

test("a released port stays released", async () => {
  await openFor({ held: true, connected: false });
  el("baudSel").value = "115200";
  await apply();
  assert.equal(body("POST /ports").held, true);
});

test("a port released while the dialog was open stays released too", async () => {
  await openFor({});
  port = { ...port, held: true, connected: false };
  await refreshStatus(true);
  el("baudSel").value = "115200";
  await apply();
  assert.equal(body("POST /ports").held, true);
});

test("a port released since the last poll stays released too", async () => {
  await openFor({});
  ports = [{ ...port, held: true, connected: false }];
  el("baudSel").value = "115200";
  await apply();
  ports = null;
  assert.equal(body("POST /ports").held, true);
});

test("saving a renamed port turns off the reconnect of its other names", async () => {
  const names = [{ ...ENTRY, alias: "old" }, { ...ENTRY, alias: "link", device: BY_ID }, OTHER];
  await openFor({}, names);
  el("saveToConfig").checked = true;
  await apply();
  const put = body("PUT /config/ports").ports;
  assert.deepEqual(put.map((p) => [p.alias, p.autoconnect]),
    [["old", false], ["link", false], ["z", true], ["brd", true]]);
  // COM names as the daemon compares them.
  await openFor({ device: "COM12", resolved_device: "COM12" },
                [{ ...ENTRY, alias: "old", device: "\\\\.\\com12" }]);
  el("saveToConfig").checked = true;
  await apply();
  assert.equal(body("PUT /config/ports").ports[0].autoconnect, false);
  // Unticking it is no claim on the device.
  await openFor({}, [ENTRY, { ...ENTRY, alias: "old" }]);
  el("saveToConfig").checked = false;
  await apply();
  assert.deepEqual(body("PUT /config/ports").ports.map((p) => p.autoconnect), [false, true]);
});

test("an edit made while the device list loads is applied, not taken for the old value", async () => {
  let release;
  hold = new Promise((r) => { release = r; });
  await openFor({}, [ENTRY]);
  assert.equal(el("saveToConfig").disabled, true, "not to be ticked before its value is known");
  el("baudSel").value = "115200";
  el("attachIdentify").checked = true;
  hold = null;
  release();
  await settle();
  assert.deepEqual([el("saveToConfig").disabled, el("saveToConfig").checked], [false, true]);
  await apply();
  assert.deepEqual(body("POST /ports"), { alias: "brd", device: "/dev/ttyACM0", baud: 115200,
                                          eol: "crlf", identify: true });
});

test("a new attach after an edit cancelled while loading has the reconnect box", async () => {
  let release;
  hold = new Promise((r) => { release = r; });
  await openFor({}, [ENTRY]);
  el("dlgCancel").emit("click", {});
  hold = null;
  el("attachBtn").emit("click", {});
  release();
  await settle();
  assert.deepEqual([el("saveToConfig").disabled, el("saveToConfig").checked], [false, false]);
});

test("each way of naming the device is filled in as it was attached", async () => {
  await openFor({ device: BY_ID });
  assert.deepEqual([el("devSel").value, el("bindById").checked], ["/dev/ttyACM0", true]);
  await apply();
  assert.deepEqual(sent, [], "and reads back as unchanged");
  await openFor({ device: "socket://h:1", resolved_device: "socket://h:1", baud: 12345 });
  assert.deepEqual([el("devSel").value, el("devCustom").value], ["custom", "socket://h:1"]);
  assert.deepEqual([el("baudSel").value, el("baudCustom").value], ["custom", "12345"]);
  await openFor({ device: "SN1", serial_number: "SN1", resolved_device: null, connected: false });
  assert.deepEqual([el("attachSerial").value, el("devCustom").value], ["SN1", ""]);
  await openFor({ device: "COM7", serial_number: "SN1", resolved_device: null, connected: false });
  assert.equal(el("devCustom").value, "COM7", "a device named beside the serial number is kept");
  await openFor({ device: "SN1", serial_number: "SN1", resolved_device: null, connected: false });
  el("baudSel").value = "115200";
  await apply();
  assert.deepEqual(body("POST /ports"), { alias: "brd", baud: 115200, eol: "crlf", identify: false,
                                          serial_number: "SN1" });
});

test("a refusal stays in the dialog and saves nothing", async () => {
  await openFor({}, [ENTRY]);
  refuse = "no such device";
  el("baudSel").value = "115200";
  await apply();
  assert.equal(el("dlgErr").textContent, "no such device");
  assert.equal(body("PUT /config/ports"), undefined);
});

test("the next new attach starts from the defaults", async () => {
  await openFor({}, [ENTRY]);
  el("attachBtn").emit("click", {});
  await settle();
  assert.equal(el("attachTitle").textContent, "Attach serial port");
  assert.equal(el("dlgAttach").textContent, "Attach");
  assert.deepEqual([el("aliasInput").disabled, el("attachIdentify").checked, el("saveToConfig").checked,
                    el("baudSel").value, el("devCustom").value], [false, true, false, "115200", ""]);
});
