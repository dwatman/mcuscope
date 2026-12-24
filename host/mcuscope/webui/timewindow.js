import { SESSION_WINDOW } from "./layout.js";

// ---- the time window, and where a time sits in it -----------------------------------
//
// "Given the active time mode, the window and the shared right edge, where does time t sit
// on screen, and inversely" - once, for the five drawing and cursor paths that must agree
// for the cursor to land on the waveform. Here rather than beside a canvas because every
// caller is gated on a non-zero clientWidth, which a stubbed DOM never has, so none of it
// was assertable in place.

// Window seconds as a span in the active mode's units. `tick` counts milliseconds; host
// and rel count seconds. Forgetting the 1000 is silent - the window is simply wrong by
// three orders of magnitude - which is exactly why it belongs in one place. The `|| 1`
// keeps a zero or NaN window from producing a divide-by-zero projection.
export function spanFor(timeMode, windowSec) {
  return (timeMode === "tick" ? windowSec * 1000 : windowSec) || 1;
}

// A selector's span in seconds, for a window ending at `edge` (epoch seconds). A session's runs from
// the start of the newest one that began before the edge, so a paused panel keeps the run it froze
// in; with none known it is an hour.
export function windowSecs(picked, starts, edge) {
  if (picked !== SESSION_WINDOW) return picked;
  const start = starts.findLast((ts) => ts < edge);
  return start === undefined ? 3600 : edge - start;
}

// One window object from an explicit [xmin, xmax], projected onto `width` pixels.
function windowOf(xmin, xmax, width) {
  const span = xmax - xmin;
  return {
    span,
    xmin,
    xmax,
    width,
    toPx: (t) => ((t - xmin) / span) * width,
    fromPx: (x) => xmin + (x / width) * span,
  };
}

// A right-anchored window of `windowSec`, projected onto `width` pixels. `edge` is the
// shared right edge already in this mode's units (the newest sample, or the frozen edge
// when paused - which is what pins the mapping while a surface is frozen).
export function timeWindow(timeMode, windowSec, edge, width = 0) {
  return windowOf(edge - spanFor(timeMode, windowSec), edge, width);
}

// ---- the one drag zoom, shared by every chart and the digital lanes ------------------
//
// SPEC 9.2 promises one synchronized x axis across the stacked panels, so the zoom is a
// single range, not a field per chart. It lives here, beside the projection that consumes
// it, because plots.js and digital.js both read it and digital.js must not import plots.js
// (plots.js imports digital.js, and a cycle would make the freeze registration order depend
// on which module a test imports first).
let zoom = null;                       // {mode, min, max}, in the units of the mode dragged in
export function getZoom() { return zoom; }
export function setZoom(z) { zoom = z; }

// The zoom if it stands in the active mode, else null. A range is recorded in the units of
// the mode it was dragged in, so it means nothing under another one, and a zero-width range
// has no projection at all (its span would divide by zero).
export function zoomFor(z, timeMode) {
  return z && z.mode === timeMode && z.max > z.min ? z : null;
}

// The window a chart or a lane draws: the shared zoom when one stands, else the
// right-anchored tail. The one place the two are chosen between, so a panel cannot end up
// zoomed while its sibling follows the tail under a cursor that claims to be shared.
export function windowFor(z, timeMode, windowSec, edge, width = 0) {
  const act = zoomFor(z, timeMode);
  return act ? windowOf(act.min, act.max, width) : timeWindow(timeMode, windowSec, edge, width);
}

// The index range of vertices that touch [xmin, xmax]: `lo` is the last vertex at or
// before xmin (the level shown at the left edge), `hi` the first at or after xmax.
// Drawing only [lo, hi] is pixel-identical to walking every vertex and clipping, but
// O(visible) instead of O(history), so a fast-toggling lane over a wide buffer stays
// cheap. `xs` must be sorted ascending.
export function visibleRange(xs, xmin, xmax) {
  const n = xs.length;
  return [lastAtOrBefore(xs, xmin, n, 0), firstAtOrAfter(xs, xmax, n, n - 1)];
}

// The on-screen segments of a transition-reduced lane: level vs[i] holds from xs[i] to xs[i+1],
// the newest to the right edge, each clamped to [0, width] px. Nothing is drawn left of xs[0],
// whose earlier level is unknown (after a clear-all, on a fresh page, past a trimmed ring), just
// as an analog trace starts at its first point. Returns [{i, x0, x1}] with x1 > x0.
export function laneSegments(xs, win) {
  const n = xs.length, out = [];
  if (!n) return out;
  const [lo, hi] = visibleRange(xs, win.xmin, win.xmax);
  for (let i = lo; i <= hi; i++) {
    const x0 = Math.max(0, win.toPx(xs[i]));
    const x1 = Math.min(win.width, i + 1 < n ? win.toPx(xs[i + 1]) : win.width);
    if (x1 > x0) out.push({ i, x0, x1 });
  }
  return out;
}

// laneSegments with each run of two or more consecutive non-null segments narrower than `minPx`
// merged into one {busy: true, i, x0, x1} (`i` its last segment's vertex): a lane toggling faster
// than the pixels can show draws as one block, not as thousands of sub-pixel edges.
export function mergeNarrow(segs, vs, minPx) {
  const out = [];
  let start = -1;
  const close = (end) => {
    if (end > start) out.push({ busy: true, i: segs[end].i, x0: segs[start].x0, x1: segs[end].x1 });
    else out.push(segs[start]);
    start = -1;
  };
  for (let k = 0; k < segs.length; k++) {
    const s = segs[k];
    if (s.x1 - s.x0 < minPx && vs[s.i] != null) { if (start < 0) start = k; continue; }
    if (start >= 0) close(k - 1);
    out.push(s);
  }
  if (start >= 0) close(segs.length - 1);
  return out;
}

// Binary search over a sorted ascending `xs[0, n)`, in the two directions the drawing needs.
// `fallback` is the answer when nothing qualifies, which differs per caller: the left edge
// wants index 0, the right edge the last vertex, and the analog slice wants `n` (empty).
function lastAtOrBefore(xs, x, n, fallback) {
  let res = fallback, a = 0, b = n - 1;
  while (a <= b) { const m = (a + b) >> 1; if (xs[m] <= x) { res = m; a = m + 1; } else b = m - 1; }
  return res;
}

// First index in xs[0, n) whose value is >= xmin, or n if there is none. The analog half
// of visibleRange: uPlot is handed a contiguous slice, so only the left edge is searched,
// and `n` bounds it at a chart's freeze point rather than the array length.
export function firstAtOrAfter(xs, x, n, fallback = n) {
  let res = fallback, a = 0, b = n - 1;
  while (a <= b) { const m = (a + b) >> 1; if (xs[m] >= x) { res = m; b = m - 1; } else a = m + 1; }
  return res;
}

// Past this many samples per pixel a chart hands the renderer a min/max reduction instead.
export const DECIMATE_PER_PX = 4;

// The indices of xs[lo, hi) worth drawing on `width` pixels: all of them (null) at up to
// DECIMATE_PER_PX samples per pixel, else per pixel column its first and last sample and, per
// series in `ys`, its lowest, highest and first null. Every kept index is a real sample, so the
// readouts and the cursor read true values, a spike stays visible and a break stays a break;
// the union keeps the one x array a chart shares across its series.
// The columns divide the drawn window [xmin, xmax], not the slice: the slice's margin samples
// can sit far outside it (the sample before a long silence), and each lands in a column of its
// own there. Callers pass the window: no default, as the slice's own span is the bug above.
export function decimateColumns(xs, ys, lo, hi, width, xmin, xmax) {
  if (!(width > 0) || hi - lo <= DECIMATE_PER_PX * width) return null;
  const k = width / ((xmax - xmin) || 1), keep = [];
  const col = (i) => Math.floor((xs[i] - xmin) * k);
  for (let start = lo; start < hi;) {
    const c = col(start);
    let end = start + 1;
    while (end < hi && col(end) === c) end++;
    const pick = new Set([start, end - 1]);
    for (const a of ys) {
      if (!a) continue;
      let mn = -1, mx = -1, gap = -1;
      for (let i = start; i < end; i++) {
        const v = a[i];
        if (v == null) { if (gap < 0) gap = i; continue; }
        if (mn < 0 || v < a[mn]) mn = i;
        if (mx < 0 || v > a[mx]) mx = i;
      }
      if (mn >= 0) pick.add(mn);
      if (mx >= 0) pick.add(mx);
      if (gap >= 0) pick.add(gap);
    }
    for (const i of [...pick].sort((p, q) => p - q)) keep.push(i);
    start = end;
  }
  return keep;
}

// The time under a cursor, as the analog legend and the digital cursor tag both print it, so
// one cursor never shows two times. `anchors` is the shared state (timeMode, anchorTs,
// anchorTick); relative modes are zeroed at the anchors.
export function fmtTime({ timeMode, anchorTs, anchorTick }, v) {
  if (v == null) return "--";
  if (timeMode === "tick") return Math.round(v - (anchorTick == null ? 0 : anchorTick)) + " ms";
  if (timeMode === "rel") return (v - (anchorTs == null ? 0 : anchorTs)).toFixed(3) + " s";
  const d = new Date(v * 1000), p = (n) => String(n).padStart(2, "0");
  const ms = String(d.getMilliseconds()).padStart(3, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${ms}`;
}

// What the plot x axis is labelled under each time base. Delta is a terminal column (a gap to
// the line above has no meaning as an axis), so the charts stay on host time under it.
export const TIME_AXIS_LABELS = {
  host: "x: host", tick: "x: tick (ms)", rel: "x: rel (s)", delta: "x: host (delta is terminal only)",
};

// Pixels per axis label, for the chart x axis and the lane ruler alike, so the two agree.
export const AXIS_PX_PER_TICK = 70;

// Axis steps at or above one second, in seconds: clock-friendly rather than 1-2-5, so a
// 5 min window ticks every minute and not every 100 s.
const NICE_SECONDS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];

// Tick positions over `win` ({xmin, xmax}): the smallest nice step giving at most `maxTicks`,
// aligned to the displayed zero (the shared anchor in tick and rel mode, the epoch in host
// mode), so labels land on round numbers. Returns {step, ticks} in the mode's units.
export function axisTicks({ timeMode, anchorTs, anchorTick }, win, maxTicks) {
  const span = win.xmax - win.xmin;
  if (!(span > 0) || !(maxTicks >= 1)) return { step: 0, ticks: [] };
  const perSecond = timeMode === "tick" ? 1000 : 1;
  const s = span / maxTicks / perSecond;
  let stepS;
  if (s < 1) {
    const mag = 10 ** Math.floor(Math.log10(s));
    stepS = [1, 2, 5, 10].map((m) => m * mag).find((x) => x >= s * (1 - 1e-9));
  } else {
    stepS = NICE_SECONDS.find((x) => x >= s) || Math.ceil(s / 3600) * 3600;
  }
  const step = stepS * perSecond;
  const zero = timeMode === "tick" ? (anchorTick || 0) : timeMode === "rel" ? (anchorTs || 0) : 0;
  const ticks = [];
  for (let i = Math.ceil((win.xmin - zero) / step); ticks.length <= maxTicks; i++) {
    const v = zero + i * step;
    if (v > win.xmax) break;
    ticks.push(v);
  }
  return { step, ticks };
}

// Ticks on `width` px whose labels fit between each other: one per AXIS_PX_PER_TICK, or fewer
// while the widest label (`labelPx(text)` px, plus a gap) needs more room than that (a 10-digit
// tick overlapped its neighbour). A coarser step can shorten the labels, hence the loop.
const AXIS_LABEL_GAP_PX = 8;
export function fitAxisTicks(anchors, win, width, labelPx) {
  let max = Math.max(2, Math.floor(width / AXIS_PX_PER_TICK));
  let out = axisTicks(anchors, win, max);
  for (let round = 0; round < 4 && out.ticks.length > 1; round++) {
    const widest = Math.max(...out.ticks.map((t) => labelPx(fmtAxisTick(anchors, t, out.step))));
    const fit = Math.max(1, Math.floor(width / (widest + AXIS_LABEL_GAP_PX)));
    if (fit >= max) break;
    max = fit;
    out = axisTicks(anchors, win, max);
  }
  return out;
}

// An axis label for `v`, with as many decimals as `step` needs (a 0.2 s step shows tenths).
// Bare numbers: the unit is in TIME_AXIS_LABELS. Shared by the chart x axis and the lane ruler.
export function fmtAxisTick({ timeMode, anchorTs, anchorTick }, v, step) {
  const dec = step >= 1 || !(step > 0) ? 0 : Math.min(3, Math.ceil(-Math.log10(step) - 1e-9));
  // + 0 turns a rounded -0 (float error just below the zero tick) into a plain 0.
  const num = (x) => (Number(x.toFixed(dec)) + 0).toFixed(dec);
  if (timeMode === "tick") return num(v - (anchorTick == null ? 0 : anchorTick));
  if (timeMode === "rel") return num(v - (anchorTs == null ? 0 : anchorTs));
  const d = new Date(v * 1000), p = (n) => String(n).padStart(2, "0");
  const hms = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  return dec ? hms + "." + String(d.getMilliseconds()).padStart(3, "0").slice(0, dec) : hms;
}

// The width of a drag zoom, as its chip reads it: ms under a second, then seconds, then m:ss.
export function fmtZoomSpan(z) {
  const s = (z.max - z.min) / (z.mode === "tick" ? 1000 : 1);
  if (s < 1) return Math.max(1, Math.round(s * 1000)) + " ms";
  if (s < 10) return s.toFixed(2) + " s";
  if (s < 60) return s.toFixed(1) + " s";
  const whole = Math.round(s);
  return `${Math.floor(whole / 60)}m${String(whole % 60).padStart(2, "0")}s`;
}

// The terminal's delta column: seconds since the previous displayed row, signed only when
// negative (a backfill can land a row behind its neighbour). The first row of a pane has no
// predecessor and reads as zero.
export function fmtDelta(ts, prevTs) {
  const d = prevTs == null ? 0 : ts - prevTs;
  return (d < 0 ? "" : "+") + d.toFixed(3) + "s";
}

// ---- estimated MCU tick for a line that carries none (SPEC 9.1) ----------------------
//
// Only CAN, plot and firmware-marker lines carry a tick (state.js lineTick), so under the
// tick time base every debug, cmd, resp and sys line would read "-". Those get an estimate
// instead: the tick of the nearest EARLIER line from the same port that carries one, plus
// the host-time gap in ms. Earlier only, so a reboot (a later anchor with a smaller tick)
// never re-times the lines before it; per port, since two boards run two clocks.

const TICK_WRAP = 2 ** 32;          // SPEC 2.5: ticks wrap at 2^32
const ANCHOR_CAP = 10000;           // per port; the oldest anchor goes first
const ANCHOR_MIN_GAP_S = 1;         // a continuing clock needs at most one anchor a second
const ANCHOR_SLACK_MS = 200;        // host receive jitter a continuing clock may show

// port -> anchors {id, ts, tick}, ascending by id.
export function newTickAnchors() { return new Map(); }

// Index of the last anchor with id < `id`, or -1.
function lastBefore(list, id) {
  let lo = 0, hi = list.length - 1, res = -1;
  while (lo <= hi) {
    const m = (lo + hi) >> 1;
    if (list[m].id < id) { res = m; lo = m + 1; } else hi = m - 1;
  }
  return res;
}

// Record a line's own tick as an anchor for its port. Lines may arrive out of id order (a
// history page lands below the live rows), so the anchor is inserted in place. A newest anchor
// within ANCHOR_MIN_GAP_S of the previous one is skipped when the previous one predicts it,
// which bounds the list for a 350 lines/s plot stream; a reset or a wrap is always kept.
// `cap` bounds the list, dropping the oldest; a paused pane's snapshot passes Infinity.
export function noteTickAnchor(anchors, port, id, ts, tick, cap = ANCHOR_CAP) {
  if (typeof id !== "number" || !Number.isFinite(ts) || !Number.isFinite(tick)) return;
  let list = anchors.get(port);
  if (!list) { list = []; anchors.set(port, list); }
  const i = lastBefore(list, id) + 1;
  if (i < list.length && list[i].id === id) return;   // already noted
  const prev = list[i - 1];
  if (i === list.length && prev && ts >= prev.ts && ts - prev.ts < ANCHOR_MIN_GAP_S
      && Math.abs(tick - prev.tick - (ts - prev.ts) * 1000) <= ANCHOR_SLACK_MS) return;
  list.splice(i, 0, { id, ts, tick });
  if (list.length > cap) list.splice(0, list.length - cap);
}

// ---- the tick axis across an MCU reset or a 2^32 wrap (SPEC 9.2) ---------------------
//
// A restarted clock is drawn continuing by the host-time gap: each port keeps epochs, each
// an offset added to the raw ticks from its host time on. A member (a chart, a lane) detects
// the jump in its own samples, which arrive in tick order; the epoch it opens is the port's,
// so a sibling, a member born after the reset and a hovered terminal line read the same x.

// A step back within this is a repeated or reordered tick, left to the caller's nudge: a
// producer reorders by milliseconds, a reset takes the clock back by the board's uptime.
export const TICK_JUMP_SLACK_MS = 100;
const TICK_EPOCH_CAP = 1000;        // per port; a boot-looping board must not grow it forever

// port -> epochs {host, offset}, ascending by host. `past` holds what comes before the page's own
// samples (placeHistory).
export function newTickClocks() { return Object.assign(new Map(), { past: new Map() }); }
export function clearTickClocks(clocks) { clocks.clear(); clocks.past = new Map(); }

// The newest epoch of `list` starting in [lo, hi] other than `not`, or null.
function epochIn(list, lo, hi, not) {
  for (let i = list.length - 1; i >= 0; i--) {
    const e = list[i];
    if (e.host > hi) continue;
    return e.host >= lo && e !== not ? e : null;
  }
  return null;
}

// The offset in force at host time `host` on `port`: what a terminal line's tick is drawn at.
export function tickOffsetAt(clocks, port, host) {
  const e = epochIn(clocks.get(port) || [], -Infinity, host, null);
  return e ? e.offset : pastTickOffset(clocks, port, host);
}

// The offset a marker's own `tick` is drawn with: the one in force at `host`, the one before it or
// the next to open, whichever lands it nearest `est`, the tick its receive time alone suggests. A
// read burst shares one host time, so a line from before a reset can carry the new epoch's.
export function tickOffsetNear(clocks, port, host, tick, est) {
  const list = clocks.get(port) || [];
  const i = list.findLastIndex((e) => e.host <= host);
  const at = (k) => (k < 0 ? pastTickOffset(clocks, port, host) : list[k].offset);
  let best = at(i);
  for (const k of [i - 1, i + 1]) {
    if (k < -1 || k >= list.length) continue;
    if (Math.abs(tick + at(k) - est) < Math.abs(tick + best - est)) best = at(k);
  }
  return best;
}

// One sample's drawn tick. `prev` is what this returned for the member's previous sample, or
// null. Returns {tick, host, offset, epoch, x, restart}; `restart` says the offset moved, so
// the member breaks its line before this sample.
export function continueTick(clocks, port, prev, tick, host) {
  let list = clocks.get(port);
  if (!list) { list = []; clocks.set(port, list); }
  const out = (epoch, restart) => {
    const offset = epoch ? epoch.offset : 0;
    return { tick, host, offset, epoch, x: tick + offset, restart };
  };
  if (!prev) return out(epochIn(list, -Infinity, host, null), false);
  if (tick < prev.tick - TICK_JUMP_SLACK_MS) {
    // A sibling may have opened this reset's epoch already, a little later on the host clock.
    let e = epochIn(list, prev.host, host + TICK_JUMP_SLACK_MS / 1000, prev.epoch);
    if (!e) {
      e = { host, offset: prev.tick + prev.offset + Math.max(0, host - prev.host) * 1000 - tick };
      const at = list.findIndex((o) => o.host > host);
      list.splice(at < 0 ? list.length : at, 0, e);
      if (list.length > TICK_EPOCH_CAP) list.splice(0, list.length - TICK_EPOCH_CAP);
    }
    return out(e, true);
  }
  // No jump of its own, yet the port restarted since: this member was born in the same read
  // just before the sibling that saw the reset.
  const e = epochIn(list, prev.host, host, prev.epoch);
  return e ? out(e, true) : out(prev.epoch, false);
}

// ---- the host axis across a backward wall-clock step (SPEC 9.2) ---------------------
//
// The daemon stamps rows with its wall clock, unclamped, so an NTP step or a manual change takes
// `ts` back. Keyed by line id, which only climbs: a row newer than any seen whose ts falls more
// than HOST_STEP_S behind the newest drawn x opens an epoch, and the rows from its id on are
// drawn by its offset, continuing just past the pre-step edge, as a tick restart continues.
// Charts, lanes and a hovered terminal line read the one list. A smaller step is a reordered
// burst, left to each member's nudge.
// A board's row is held against that board's own newest one, whose lines are stored in the order
// they came. Against another port's it proves nothing: after a stall (the computer suspended, the
// capture locked by another program) the ports' queues drain interleaved, and one port's oldest
// line can follow another's newest by the whole stall. Mirrors store.WINDOW_TS_SLACK_S.
export const HOST_STEP_S = 10;
const HOST_EPOCH_CAP = 1000;   // a clock stepping back again and again must not grow it forever

// epochs {id, offset, x (the drawn x it starts at)}, ascending by id; top: the newest id
// seen and the latest x, tops: the newest row of each port. `past` as the tick clocks have it.
export function newHostClock() { return { epochs: [], top: null, tops: new Map(), past: [] }; }
export function clearHostClock(clock) {
  clock.epochs.length = 0; clock.top = null; clock.tops.clear(); clock.past = [];
}

// Both clocks as they stand, for a surface that freezes: an epoch opened later must not move
// what it shows. `past` is shared, not copied: it only grows backwards, and a frozen surface loads
// its history too.
export function snapshotClocks({ hostClock, tickClocks }) {
  return { hostClock: { epochs: hostClock.epochs.slice(), top: hostClock.top,
                        tops: new Map(hostClock.tops), past: hostClock.past },
           tickClocks: Object.assign(new Map([...tickClocks].map(([port, list]) => [port, list.slice()])),
                                     { past: tickClocks.past }) };
}

// The epoch in force for line `id`, or null.
export function hostEpochAt(clock, id) {
  const list = clock.epochs;
  let lo = 0, hi = list.length - 1, res = null;
  while (lo <= hi) {
    const m = (lo + hi) >> 1;
    if (list[m].id <= id) { res = list[m]; lo = m + 1; } else hi = m - 1;
  }
  return res;
}

// Where a row's host time is drawn.
export function hostX(clock, id, ts) {
  const e = hostEpochAt(clock, id) || pastBefore(clock.past, "id", id);
  return ts + (e ? e.offset : 0);
}

// Whose order `row` is stored in, for continueHost: its port for a line the board sent, null for
// the host's own.
export function stampedBy(row) { return !row.dir || row.dir === "rx" ? row.port || "-" : null; }

// hostX for a row being ingested, opening an epoch when it steps back from the newest row of its
// `port`. Without one it is the host's own row, stamped as it is queued for storage and so never
// behind an earlier id but by a step: that is held against the newest row of all.
export function continueHost(clock, id, ts, port = null) {
  if (!Number.isFinite(ts)) return ts;   // the members' class-6 gate drops it; never the newest row
  let x = hostX(clock, id, ts);   // a row with no line id compares false below: never the edge
  const top = clock.top, own = port === null ? top : clock.tops.get(port);
  if (own && id > top.id && x < own.x - HOST_STEP_S) {
    clock.epochs.push({ id, offset: top.x - ts, x: top.x });
    if (clock.epochs.length > HOST_EPOCH_CAP) clock.epochs.splice(0, clock.epochs.length - HOST_EPOCH_CAP);
    x = top.x;
  }
  if (!top || id > top.id) clock.top = { id, x: top ? Math.max(x, top.x) : x };
  if (port !== null && (!own || id > own.id)) clock.tops.set(port, { id, x });
  return x;
}

// The host time a drawn host x stands for: the inverse of hostX, for an export bound by time.
export function hostTsAt(clock, x) {
  let e = null;
  for (const c of clock.epochs) { if (c.x <= x) e = c; else break; }
  if (!e) e = pastBefore(clock.past, "x", x);
  return x - (e ? e.offset : 0);
}

// ---- stored history, placed before what the page saw itself (plothistory.js) ----------
//
// The clocks above grow forwards, from the first sample the page ingested. History is loaded
// behind that sample, so a reset or a clock step in it shifts what is older than the step: the
// samples already drawn stay where they are. `past` lists those shifts, newest first, each the
// offset in force before the point it names ({host, offset} per port; {id, x, offset}).

// The past epoch in force at `v` on the axis `key`: the oldest one that starts after it.
function pastBefore(past, key, v) {
  for (let i = (past || []).length - 1; i >= 0; i--) if (v < past[i][key]) return past[i];
  return null;
}

function pastTickOffset(clocks, port, host) {
  const e = pastBefore(clocks.past && clocks.past.get(port), "host", host);
  return e ? e.offset : 0;
}

// Drawn positions for stored samples `rows` ({id, ts, tick}, ascending) of `port` that end just
// before the drawn sample `next` ({id, host, tick}, drawn values): {xsHost, xsTick, at}, where
// at[i] is the row at that position, or -1 for a break. Walked newest first, so the join is where
// the page's own samples say it is. A tick or a wall clock that steps back in capture order breaks
// there and shifts everything older, as continueTick and continueHost do forwards.
export function placeHistory(rows, port, { hostClock, tickClocks }, next) {
  const hosts = [], ticks = [], at = [];
  const put = (h, t, i) => {
    const n = hosts.length;
    hosts.push(Math.min(h, (n ? hosts[n - 1] : next.host) - 1e-4));
    ticks.push(Math.min(t, (n ? ticks[n - 1] : next.tick) - 1e-4));
    at.push(i);
  };
  let hOff = hostX(hostClock, next.id, 0), tOff = tickOffsetAt(tickClocks, port, next.host);
  let newer = { id: next.id, host: next.host, x: next.tick, tick: next.tick - tOff };
  for (let i = rows.length - 1; i >= 0; i--) {
    const { id, ts, tick } = rows[i];
    let broke = false;
    const late = newer.host + HOST_STEP_S;
    if (ts + hOff > late) {
      broke = true;
      hOff = hostX(hostClock, id, 0);
      if (ts + hOff > late) {
        hOff = newer.host - ts;
        const last = hostClock.past.at(-1);
        hostClock.past.push({ id: last ? Math.min(last.id, newer.id) : newer.id, x: newer.host, offset: hOff });
      }
    }
    const host = Math.min(ts + hOff, newer.host);
    if (tick > newer.tick + TICK_JUMP_SLACK_MS) {
      broke = true;
      tOff = tickOffsetAt(tickClocks, port, host);
      if (tick + tOff > newer.x + TICK_JUMP_SLACK_MS) {
        tOff = newer.x - (newer.host - host) * 1000 - tick;
        const list = tickClocks.past.get(port) || [];
        const from = list.length ? Math.min(list.at(-1).host, newer.host) : newer.host;
        // A reset inside one read burst has no host time of its own to be found by the next time.
        if (!list.length || list.at(-1).host !== from || list.at(-1).offset !== tOff) list.push({ host: from, offset: tOff });
        tickClocks.past.set(port, list);
      }
    }
    if (broke) {
      // Just after the older sample, where a live break sits, but short of the newer one.
      const n = hosts.length, nh = n ? hosts[n - 1] : next.host, nt = n ? ticks[n - 1] : next.tick;
      put(Math.min(host + 2e-4, nh), Math.min(tick + tOff + 2e-4, nt), -1);
    }
    put(host, tick + tOff, i);
    newer = { id, host, x: tick + tOff, tick };
  }
  return { xsHost: hosts.reverse(), xsTick: ticks.reverse(), at: at.reverse() };
}

// The drawn host time at drawn tick `t`, from the [tick, host] samples either side of it: between
// them by proportion, past the only one by the ms from it. Null with neither.
export function hostBetween({ below, above }, t) {
  if (below && above && above[0] > below[0]) {
    return below[1] + (above[1] - below[1]) * (t - below[0]) / (above[0] - below[0]);
  }
  const s = below || above;
  return s ? s[1] + (t - s[0]) / 1000 : null;
}

// How far a press may move, in px, and still be a click: past it, it is a drag (a zoom).
const CLICK_PX = 3;

// Call `fn(event)` for a click on `el` that was not a drag.
export function onPlainClick(el, fn) {
  let downX = null;
  el.addEventListener("mousedown", (e) => { downX = e.clientX; });
  el.addEventListener("click", (e) => {
    if (downX !== null && Math.abs(e.clientX - downX) < CLICK_PX) fn(e);
    downX = null;
  });
}

// The anchor `row` is estimated from and the host gap to it in ms, or null.
function anchorFor(anchors, row) {
  if (!row || typeof row.id !== "number" || !Number.isFinite(row.ts)) return null;
  const list = anchors.get(row.port || "-");
  const i = list ? lastBefore(list, row.id) : -1;
  return i < 0 ? null : { a: list[i], gap: Math.round((row.ts - list[i].ts) * 1000) };
}

// Whether an earlier anchor of `row`'s port lies within `secs` of it.
export function tickNear(anchors, row, secs) {
  const f = anchorFor(anchors, row);
  return !!f && Math.abs(f.gap) <= secs * 1000;
}

// The estimated tick for `row`, or null with no earlier anchor on its port.
export function estimateTick(anchors, row) {
  const f = anchorFor(anchors, row);
  if (!f) return null;
  const t = f.a.tick + f.gap;
  return ((t % TICK_WRAP) + TICK_WRAP) % TICK_WRAP;
}

// Where that estimate is drawn: the anchor's drawn tick plus the gap, unwrapped. The offset is
// the anchor's, not the row's: a line read with the first sample after a reset shares its host time.
// `hostClock` places the anchor on the drawn host axis the tick epochs are keyed by (continueHost).
export function estimateTickX(anchors, clocks, row, hostClock = null) {
  const f = anchorFor(anchors, row);
  if (!f) return null;
  const host = hostClock ? hostX(hostClock, f.a.id, f.a.ts) : f.a.ts;
  return f.a.tick + tickOffsetAt(clocks, row.port || "-", host) + f.gap;
}

// The height of each open chart, in px: CHART_MIN_H, plus an equal share of what the plots column
// leaves empty below its content, up to CHART_MAX_H. `view` is the column's visible height and
// `content` what fills it now, with `n` charts drawn at `cur`. A column that is hidden (0) or
// already full keeps the minimum, and the content then scrolls.
export const CHART_MIN_H = 150;
export const CHART_MAX_H = 420;
export function chartHeight(view, content, n, cur) {
  if (!(view > 0) || !n) return CHART_MIN_H;
  const free = view - (content - n * (cur - CHART_MIN_H));
  return Math.min(CHART_MAX_H, CHART_MIN_H + Math.max(0, Math.floor(free / n)));
}

// How long a live chart or lane may hold its picture, in ms: the time its window takes to move one
// of the `px` pixels it is drawn with, at most a second. 0 where that is within a redraw or two of
// the timer. The 50 keeps a due redraw from waiting for the next tick over a few ms of jitter.
export function redrawHold(spanSec, px) {
  const ms = Math.min(1000, (spanSec * 1000) / Math.max(1, px));
  return ms >= 250 ? ms - 50 : 0;
}

// A stepped trace (each value held until the next sample) with no more than four points per pixel
// column: where a column holds many samples only its first, lowest, highest and last level can
// show. `ys[i]` null lifts the pen, the level before it drawn up to there; a run of one level with no
// width gets a pixel's, or a burst between two breaks would leave nothing. `px` and `py` give device
// pixels; `path` takes moveTo and lineTo.
export function thinSteps(path, xs, ys, from, to, px, py) {
  let pen = false, col = 0, first = 0, low = 0, high = 0, last = 0;
  let runX = 0, inked = false;   // where the pen went down, and whether anything is drawn since
  let drawnTo = 0;   // the column the path has reached: short of `col` along a level that holds
  const closeColumn = () => {
    if (!pen || low === high) return;
    if (drawnTo < col) path.lineTo(col, first);
    drawnTo = col;
    inked = true;
    if (low < Math.min(first, last)) path.lineTo(col, low);
    if (high > Math.max(first, last)) path.lineTo(col, high);
    path.lineTo(col, last);
  };
  for (let i = from; i <= to; i++) {
    const x = Math.round(px(xs[i]));
    if (ys[i] == null) {
      closeColumn();
      if (pen && x > drawnTo) path.lineTo(x, last);
      else if (pen && !inked && drawnTo === runX) path.lineTo(x + 1, last);
      pen = false;
      continue;
    }
    const y = Math.round(py(ys[i]));
    if (pen && x === col) {
      low = Math.min(low, y); high = Math.max(high, y); last = y;
      continue;
    }
    closeColumn();
    if (!pen) { path.moveTo(x, y); drawnTo = runX = x; inked = false; }
    else if (y !== last) { path.lineTo(x, last); path.lineTo(x, y); drawnTo = x; inked = true; }
    pen = true; col = x; first = low = high = last = y;
  }
  closeColumn();
  if (pen) path.lineTo(col, last);
  return path;
}
