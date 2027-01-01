// canbus.js: the strip under the CAN head (SPEC 9.1): the load estimate and the `check` button.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
let answer = async () => { throw new Error("offline in tests"); };
const calls = [];
globalThis.fetch = async (path, opt) => {
  calls.push([path, JSON.parse(opt.body)]);
  return { ok: true, status: 200, json: async () => answer() };
};

const { state } = await import(webuiUrl("state.js"));
const { frameBits, noteBusFrame, busLoad, breakBuses, clearBuses, setBusStream, noteBusPorts, statView, seeBus } =
  await import(webuiUrl("canbus.js"));
const { canIngest, renderCan, clearAllCan, setCanPaused } = await import(webuiUrl("can.js"));

// Expected lengths from a separate implementation (string based, CRC by polynomial division).
const FRAMES = [[{"id": 504941597, "ext": true, "rtr": false, "dlc": 5, "hex": "F221FF8400"}, 115],
  [{"id": 127, "ext": false, "rtr": false, "dlc": 6, "hex": "004DC70700FF"}, 103],
  [{"id": 1786, "ext": false, "rtr": false, "dlc": 6, "hex": "FF0000000084"}, 105],
  [{"id": 1336, "ext": false, "rtr": false, "dlc": 6, "hex": "C5B3D0FFFF53"}, 99],
  [{"id": 1093, "ext": false, "rtr": false, "dlc": 1, "hex": "6C"}, 56],
  [{"id": 355359311, "ext": true, "rtr": true, "dlc": 7, "hex": ""}, 69],
  [{"id": 1670, "ext": false, "rtr": false, "dlc": 4, "hex": "00000000"}, 86],
  [{"id": 364872317, "ext": true, "rtr": false, "dlc": 0, "hex": ""}, 72],
  [{"id": 325336404, "ext": true, "rtr": false, "dlc": 6, "hex": "FFC534FFFFFF"}, 124],
  [{"id": 1142, "ext": false, "rtr": true, "dlc": 6, "hex": ""}, 47],
  [{"id": 87, "ext": false, "rtr": true, "dlc": 0, "hex": ""}, 49],
  [{"id": 538, "ext": false, "rtr": false, "dlc": 7, "hex": "980000FFFF000D"}, 113],
  [{"id": 0, "ext": false, "rtr": false, "dlc": 8, "hex": "0000000000000000"}, 127]];

test("a frame's bits count its stuff bits, checksum and gap", () => {
  for (const [f, bits] of FRAMES) assert.equal(frameBits(f), bits, JSON.stringify(f));
});

const F = { id: 0x100, ext: false, rtr: false, dlc: 8, hex: "0123456789ABCDEF" };
const BITS = frameBits(F);
const fill = (from, to, perSec) => {
  for (let s = from; s < to; s++) for (let i = 0; i < perSec; i++) noteBusFrame("p", 1, F, s + i / perSec);
};

test("the load is the last five whole seconds over the bitrate", () => {
  clearBuses();
  fill(100, 110, 200);
  const want = (200 * BITS) / 500000;
  assert.ok(Math.abs(busLoad("p", 1, 500, 110.6).load - want) < 1e-9);
  assert.ok(Math.abs(busLoad("p", 1, 250, 110.6).load - 2 * want) < 1e-9);
  assert.equal(busLoad("p", 1, 500, 120).load, 0, "a silent bus kept its last load");
  assert.equal(busLoad("p", 1, null, 110.6), null, "a load without a bitrate");
  assert.equal(busLoad("p", 2, 500, 110.6), null);
});

test("there is no load before one whole second, and then only whole ones count", () => {
  clearBuses();
  fill(100, 102, 100);
  assert.equal(busLoad("p", 1, 500, 101.2), null);
  assert.ok(Math.abs(busLoad("p", 1, 500, 102.6).load - (100 * BITS) / 500000) < 1e-9);
});

test("with the stream down there is no load, rather than an idle bus", () => {
  clearBuses();
  fill(100, 110, 100);
  setBusStream(false);
  assert.equal(busLoad("p", 1, 500, 110.6), null);
  setBusStream(true);
  assert.ok(busLoad("p", 1, 500, 110.6).load > 0);
});

test("the first page load is no outage", async () => {
  const fresh = await import(webuiUrl("canbus.js") + "?first");
  for (let s = 100; s < 120; s++) fresh.noteBusFrame("p", 1, F, s);
  fresh.setBusStream(false);
  fresh.setBusStream(true, 108);
  assert.equal(fresh.busLoad("p", 1, 500, 110.6).atLeast, false);
});

test("after the stream was down the load is a lower bound for its first seconds", () => {
  clearBuses();
  setBusStream(true, 100);
  fill(100, 120, 100);
  setBusStream(false);
  setBusStream(true, 108);
  assert.equal(busLoad("p", 1, 500, 110.6).atLeast, true);
  assert.equal(busLoad("p", 1, 500, 119.6).atLeast, false);
});

test("seconds before the page's first frame of a bus known from the id list are not idle", () => {
  clearBuses();
  seeBus("p", 1);
  fill(100, 103, 200);
  assert.ok(Math.abs(busLoad("p", 1, 500, 103.6).load - (200 * BITS) / 500000) < 1e-9);
  clearBuses();
  seeBus("p", 1);   // and a bus with no frame counts from its first paint
  assert.equal(busLoad("p", 1, 500, 200), null);
  assert.equal(busLoad("p", 1, 500, 203).load, 0);
});

test("lines the page never got make it a lower bound until they are out of the window", () => {
  clearBuses();
  fill(100, 120, 100);
  breakBuses(108);
  assert.equal(busLoad("p", 1, 500, 110.6).atLeast, true);
  assert.equal(busLoad("p", 1, 500, 119.6).atLeast, false);
});

test("a can stat answer shows its state, and a refusal its reason", () => {
  const v = statView({ status: "ok", data: "rx=614 tx=1 err=3 state=passive" }, "12:00");
  assert.deepEqual([v.text, v.cls], ["passive, 3 err", "warn"]);
  assert.equal(statView({ status: "ok", data: "rx=1 tx=1 err=0 state=busoff" }, "").cls, "crit");
  assert.equal(statView({ status: "ok", data: "rx=1 tx=1 err=0 state=active" }, "").cls, "");
  assert.equal(statView({ status: "err", err_code: 7, err_name: "nosup" }, "").text, "ERR nosup");
  assert.equal(statView({ status: "timeout" }, "").text, "no answer");
});

// ---- the strip, through can.js -----------------------------------------------------------

let seq = 1;
function ingest(raw, ts, port = "p1") {
  state.maxId = seq;
  canIngest({ id: seq++, ts, port, chan: "event", raw });
}
const strip = () => env.byId("canBus");
const rows = () => strip().children.map(({ children: [name, num, , load, , stat] }) =>
  [name.hidden ? num.textContent : `${name.textContent} ${num.textContent}`, load.textContent, stat.textContent]);
const pick = (kbps) => {
  const rate = strip().children[0].children[2];
  rate.value = String(kbps);
  rate.emit("change");
};
const DATA = "!can 1 - 100 0123456789ABCDEF";
const fresh = () => { setCanPaused(false); clearAllCan(); localStorage.clear?.(); calls.length = 0; };

test("the strip has a line per bus, and goes with a clear", () => {
  fresh();
  assert.equal(strip().hidden, true);
  ingest("!can 1 - 100 DE", 1000);
  renderCan();
  assert.equal(strip().hidden, false);
  assert.deepEqual(rows().map((r) => r[0]), ["CAN1"]);
  ingest("!can2 1 - 100 DE", 1000);
  renderCan();
  assert.deepEqual(rows().map((r) => r[0]), ["p1 CAN1", "p1 CAN2"]);
  clearAllCan();
  assert.equal(strip().hidden, true);
});

test("picking a bitrate shows the load, paused too, and it then stands still", () => {
  fresh();
  for (let i = 0; i <= 400; i++) ingest("!can 1 - 100 0123456789ABCDEF", 1000 + i / 100);
  renderCan();
  assert.equal(rows()[0][1], "load -");
  pick(250);
  setCanPaused(true);
  for (let i = 0; i < 2000; i++) ingest(DATA, 1004 + i / 100);
  pick(500);
  const shown = rows()[0][1];
  assert.match(shown, /^load 2\.\d%$/);
  for (let i = 0; i < 3000; i++) ingest(DATA, 1024 + i / 300);
  renderCan();
  assert.equal(rows()[0][1], shown, "a paused load moved");
  setCanPaused(false);
  assert.notEqual(rows()[0][1], shown);
});

test("a bitrate picked in another tab shows in the list as well as in the load", () => {
  fresh();
  for (let i = 0; i <= 400; i++) ingest(DATA, 1000 + i / 100);
  renderCan();
  pick(500);
  localStorage.setItem("canBitrates", '{"p1|1":125}');
  renderCan();
  assert.equal(strip().children[0].children[2].value, "125");
});

test("a host clock that steps back starts the load again", () => {
  fresh();
  for (let i = 0; i <= 1000; i++) ingest(DATA, 5000 + i / 100);
  renderCan();
  pick(500);
  const steady = rows()[0][1];
  breakBuses(5010);
  for (let i = 0; i <= 400; i++) ingest(DATA, 4900 + i / 100);
  renderCan();
  assert.equal(rows()[0][1], steady, "the old clock's seconds, or its hole, were still counted");
});

test("a bitrate the strip does not offer is no bitrate", () => {
  for (const junk of ['{"p1|1":"abc"}', '{"p1|1":-5}', '{"p1|1":true}', '{"p1|1":501}', "[1]", "x"]) {
    fresh();
    localStorage.setItem("canBitrates", junk);
    for (let i = 0; i <= 400; i++) ingest(DATA, 1000 + i / 100);
    renderCan();
    assert.equal(rows()[0][1], "load -", junk);
  }
  localStorage.setItem("canBitrates", "{}");
});

test("a new bus leaves the lines already there in place", () => {
  fresh();
  ingest("!can2 1 - 100 DE", 1000);
  renderCan();
  const was = strip().children[0];
  ingest("!can 1 - 100 DE", 1000);
  renderCan();
  assert.deepEqual(rows().map((r) => r[0]), ["p1 CAN1", "p1 CAN2"]);
  assert.equal(strip().children[1], was, "an open bitrate list would have closed");
});

test("check asks that bus of that port once, and nothing is asked without it", async () => {
  fresh();
  ingest("!can2 1 - 100 DE", 1000, "left");
  renderCan();
  renderCan();
  assert.equal(calls.length, 0, "the strip polled the board");
  answer = () => ({ status: "ok", data: "rx=1 tx=0 err=0 state=active" });
  strip().children[0].children[4].emit("click");
  strip().children[0].children[4].emit("click");   // one at a time
  for (let i = 0; i < 5; i++) await tick();
  assert.equal(calls.length, 1);
  assert.deepEqual([calls[0][1].port, calls[0][1].cmd], ["left", "can2 stat"]);
  assert.equal(rows()[0][2], "active, 0 err");
});

test("a port that is not captured has no load, and a lower bound once it is back", () => {
  const up = [{ alias: "p", connected: true }], down = [{ alias: "p", connected: false }];
  for (const [ports, locked] of [[down, false], [[], false], [up, true]]) {
    clearBuses();
    fill(100, 130, 100);
    noteBusPorts(up, false, 109);
    assert.equal(busLoad("p", 1, 500, 110.6).atLeast, false);
    noteBusPorts(ports, locked, 111);
    assert.equal(busLoad("p", 1, 500, 112.6), null, "an idle bus");
    noteBusPorts(up, false, 115);
    assert.equal(busLoad("p", 1, 500, 117.6).atLeast, true);
    assert.equal(busLoad("p", 1, 500, 126.6).atLeast, false);
  }
});

test("a port no status answer named yet is not taken for one that is down", () => {
  clearBuses();
  for (let s = 100; s < 120; s++) noteBusFrame("new", 1, F, s);
  noteBusPorts([{ alias: "p", connected: true }], false, 109);
  assert.ok(busLoad("new", 1, 500, 110.6).load > 0);
  noteBusPorts([{ alias: "new", connected: true }], false, 111);
  assert.equal(busLoad("new", 1, 500, 112.6).atLeast, false);
});
