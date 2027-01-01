import { $, api } from "./state.js";

// ---- CAN bus strip (sidebar, under the CAN head): one line per (port, bus) -------------
//
// The load is an estimate from the frames this page received: the time each one holds the bus at
// the bitrate picked here, which the monitor does not report. What the page never saw is not in
// it: frames the board sent itself, filtered out, or had no room to print.
// The controller's state is asked for by the `check` button only (`can stat`): a poll would put
// two rows in the capture each time.

const BITRATES = [10, 20, 33.333, 50, 83.333, 100, 125, 250, 500, 800, 1000];   // kbit/s
const BITRATE_KEY = "canBitrates";   // localStorage: {"<port>|<bus>": kbit/s}
const SPAN_S = 5;                    // the load is over the last this many whole seconds
const LATE_S = 0.5;                  // a second is counted this long after it ended: rows lag
const STAT_TIMEOUT_MS = 1000;

const buses = new Map();   // "<port>|<bus>" -> {port, bus, secs: Map(second -> bits), first, hole, stat, el}
let shown = "";            // the key list the DOM was built for

// Bits a classic CAN frame holds the bus for, stuff bits and the 3-bit gap after it included.
// f: {id, ext, rtr, dlc, hex}, as can.js parses it.
export function frameBits(f) {
  const bits = [0];   // start of frame
  const put = (value, n) => { for (let i = n - 1; i >= 0; i--) bits.push((value >>> i) & 1); };
  if (f.ext) {
    put(f.id >>> 18, 11);
    bits.push(1, 1);               // SRR, IDE
    put(f.id & 0x3FFFF, 18);
    bits.push(f.rtr ? 1 : 0, 0, 0);   // RTR, r1, r0
  } else {
    put(f.id, 11);
    bits.push(f.rtr ? 1 : 0, 0, 0);   // RTR, IDE, r0
  }
  put(f.dlc, 4);
  if (!f.rtr) for (let i = 0; i < f.hex.length; i += 2) put(+("0x" + f.hex.slice(i, i + 2)), 8);
  let crc = 0;
  for (const b of bits) {
    const flip = b ^ (crc >>> 14);
    crc = (crc << 1) & 0x7FFF;
    if (flip) crc ^= 0x4599;
  }
  put(crc, 15);
  let stuffed = 0, run = 0, last = -1;
  for (const b of bits) {
    run = b === last ? run + 1 : 1;
    last = b;
    if (run === 5) { stuffed += 1; last = 1 - b; run = 1; }   // the stuff bit starts the next run
  }
  return bits.length + stuffed + 13;   // CRC delimiter, ACK and its delimiter, end of frame, gap
}

const busKey = (port, bus) => `${port}|${bus}`;

export function seeBus(port, bus) {
  const key = busKey(port, bus);
  let b = buses.get(key);
  if (!b) buses.set(key, b = { port, bus, secs: new Map(), first: null, hole: -Infinity, stat: null, el: null });
  return b;
}

export function noteBusFrame(port, bus, f, ts) {
  const b = seeBus(port, bus), sec = Math.floor(ts);
  const newest = Math.max(...b.secs.keys());
  if (b.first === null || sec < newest - SPAN_S) {   // the first frame, or the host clock went back
    b.secs.clear();
    b.first = sec;
  }
  for (const s of b.secs.keys()) if (s < sec - 2 * SPAN_S) b.secs.delete(s);
  b.secs.set(sec, (b.secs.get(sec) || 0) + frameBits(f));
}

// Lines the page never got: until they are out of the window the load is a lower bound.
export function breakBuses(now) {
  for (const b of buses.values()) b.hole = now;
}

export function clearBuses() {
  buses.clear();
}

// The load at `now` as a fraction of `kbps`, or null before a whole second has been seen.
export function busLoad(port, bus, kbps, now) {
  const b = buses.get(busKey(port, bus));
  if (!b || b.first === null || !kbps) return null;
  const end = Math.floor(now - LATE_S), from = Math.max(end - SPAN_S, b.first + 1);
  if (end <= from) return null;
  let bits = 0;
  for (let s = from; s < end; s++) bits += b.secs.get(s) || 0;
  return { load: bits / ((end - from) * kbps * 1000), atLeast: b.hole >= from };
}

// Read each time, as can.js reads its collapsed set; `held` is for a page that cannot store.
let held = {};
function bitrates() {
  try {
    const v = JSON.parse(localStorage.getItem(BITRATE_KEY) || "{}");
    return { ...(v && typeof v === "object" ? v : {}), ...held };
  } catch { return held; }
}

function setBitrate(key, kbps) {
  const all = { ...bitrates(), [key]: kbps };
  try { localStorage.setItem(BITRATE_KEY, JSON.stringify(all)); held = {}; } catch { held = all; }
}

function fmtLoad(l) {
  if (!l) return "load -";
  const pct = l.load * 100;
  return `load ${l.atLeast ? "\u2265" : ""}${pct < 9.95 ? pct.toFixed(1) : Math.round(pct)}%`;
}

const STATE_CLASS = { active: "", passive: "warn", busoff: "crit" };

// A `can stat` answer as {text, cls, title}.
export function statView(r, at) {
  if (!r) return { text: "no answer", cls: "warn", title: "" };
  if (r.status !== "ok") {
    const why = r.status === "err" ? `ERR ${r.err_name || r.err_code}` : "no answer";
    return { text: why, cls: "warn", title: `can stat at ${at}: ${why}` };
  }
  const v = Object.fromEntries((r.data || "").split(" ").map((t) => t.split("=")));
  const text = `${v.state || "?"}, ${v.err ?? "?"} err`;
  return { text, cls: STATE_CLASS[v.state] ?? "warn",
           title: `can stat at ${at}: ${r.data}\nCounts since the monitor started; state is that moment's.` };
}

async function check(b, repaint) {
  const cmd = b.bus === 1 ? "can stat" : `can${b.bus} stat`;
  b.stat = { text: "...", cls: "", title: "" };
  repaint();
  let r = null, error = "";
  try {
    r = await api("POST", "/cmd", { port: b.port, cmd, timeout_ms: STAT_TIMEOUT_MS },
                  AbortSignal.timeout(STAT_TIMEOUT_MS + 5000));
  } catch (e) { error = e.message; }
  b.stat = statView(r, new Date().toLocaleTimeString());
  if (error) b.stat = { text: "failed", cls: "warn", title: error };
  repaint();
}

function buildRow(b, multi, repaint) {
  const key = busKey(b.port, b.bus), row = document.createElement("div");
  row.className = "can-bus-row";
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = multi ? `${b.port} CAN${b.bus}` : `CAN${b.bus}`;
  const rate = document.createElement("select");
  rate.className = "mini";
  rate.title = "The bus's bitrate in bit/s, which the load is worked out for. Kept in this browser";
  rate.setAttribute("aria-label", `Bitrate of ${b.port} CAN${b.bus}`);
  for (const v of ["", ...BITRATES]) {
    const o = document.createElement("option");
    o.value = String(v);
    o.textContent = v === "" ? "bitrate?" : v === 1000 ? "1M" : `${Math.round(v * 10) / 10}k`;
    rate.appendChild(o);
  }
  rate.value = String(bitrates()[key] ?? "");
  rate.addEventListener("change", () => { setBitrate(key, +rate.value || null); b.reload = true; repaint(); });
  const load = document.createElement("span");
  load.className = "load";
  load.title = `Share of the last ${SPAN_S} s the received frames held the bus. Frames the board sent, `
    + "filtered out or could not print are not in it";
  const stat = document.createElement("span");
  stat.className = "stat";
  const btn = document.createElement("button");
  btn.className = "iconbtn";
  btn.textContent = "check";
  btn.title = "Ask the board for the controller's state and error count (can stat)";
  btn.addEventListener("click", () => check(b, repaint));
  row.append(name, rate, load, stat, btn);
  b.el = { load, stat };
  return row;
}

// Paint the strip. Paused, the loads stand still like the table; a `check` still shows.
export function renderBuses(now, paused, repaint) {
  const wrap = $("canBus");
  const list = [...buses.values()].sort((a, b) =>
    (a.port < b.port ? -1 : a.port > b.port ? 1 : a.bus - b.bus));
  const keys = list.map((b) => busKey(b.port, b.bus)).join("\n");
  wrap.hidden = !list.length;
  const rebuilt = keys !== shown || list.some((b) => !b.el);
  if (rebuilt) {
    shown = keys;
    wrap.replaceChildren(...list.map((b) => buildRow(b, list.length > 1, repaint)));
  }
  const rates = bitrates();
  for (const b of list) {
    if (!paused || rebuilt || b.reload) {
      b.el.load.textContent = fmtLoad(busLoad(b.port, b.bus, rates[busKey(b.port, b.bus)], now));
      b.reload = false;
    }
    const s = b.stat;
    b.el.stat.textContent = s ? s.text : "";
    b.el.stat.className = s && s.cls ? `stat ${s.cls}` : "stat";
    b.el.stat.title = s ? s.title : "";
  }
}
