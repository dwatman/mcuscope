import { state, api } from "./state.js";
import { firstAtOrAfter, hostBetween, hostTsAt, placeHistory } from "./timewindow.js";

// ---- stored samples behind the ones the page holds (SPEC 9.2) -------------------------
//
// The rings start where the page loaded, or where a trim took their older end, so a window that
// reaches further back is filled from `GET /plot/history`: whole samples, reduced to a few per
// bucket of time for a long window. They are kept apart from the rings, which trim their oldest
// samples first, and joined when drawn.
//
// The owner of a set of rings (a chart, or one stream's lanes) keeps one `newHistory()` and calls
// fillHistory on every redraw. That is a level trigger: it compares what the window needs with what
// is held and asks for the difference, so a failed page, a trim, a wider window or a resume all
// come right the same way. DOM-free.

const ROWS_TARGET = 8000;            // about how many samples one filled window may hold
const BUCKETS_MIN = 150, BUCKETS_MAX = 1000;   // buckets per window: near one per pixel
const MAX_ACTIVE = 2;                // pages in flight at once, over every chart and stream
const RETRY_MS = 5000, RETRY_MAX_MS = 60000;
const NOTE_AFTER_MS = 400;           // a page back sooner than this is not worth a "loading" flicker

let active = 0;
let gen = 0;          // bumped by a clear, which drops the pages in flight
let floorId = 0;      // the clear point: nothing at or below it is loaded again

// A clear-all: the charts must not refill with what it cleared. A capture reset clears at id 0.
export function clearHistory() { gen += 1; floorId = state.maxId; }
// A clear that covers lines the page had not seen yet (api.js, one during its first backfill).
export function raiseHistoryFloor(id) { floorId = Math.max(floorId, id); }
export function historyFloorId() { return floorId; }

export function newHistory() {
  return { ...empty(), stale: null, detail: null, busySince: 0, since: 0, failed: false, retryAt: 0, tries: 0 };
}

// rows: [id, ts, tick, values] ascending, over the lines fromId..toId, `names` naming the values.
// `fromHost` is the drawn time they reach back to, `start` that nothing older is stored, `bucket`
// the coarsest reduction among them in ms, `view` what they draw as (viewOf), and `limit` how many
// rows to hold before reading the window again in fewer.
function empty() {
  return { names: [], rows: [], fromId: null, toId: null, fromHost: Infinity, start: false, bucket: 0, view: null, limit: 3 * ROWS_TARGET };
}

// How wide a bucket `span` seconds of `n` channels are reduced by, in ms. 0 keeps every sample.
export function bucketFor(span, n) {
  const buckets = Math.max(BUCKETS_MIN, Math.min(BUCKETS_MAX, Math.floor(ROWS_TARGET / (4 * Math.max(1, n)))));
  return Math.floor(span * 1000 / buckets);
}

// The stored samples as a ring would hold them, up to the drawn sample `next`.
function viewOf(rows, names, src, next) {
  const { xsHost, xsTick, at } = placeHistory(rows.map(([id, ts, tick]) => ({ id, ts, tick })), src.port, src.clocks, next);
  const ys = new Map(names.map((name, c) => {
    let held = null;   // an ad-hoc channel holds its value across lines that print others (addSample)
    return [name, at.map((i) => {
      const v = i < 0 ? null : rows[i][3][c];
      if (i < 0 || v !== null) held = v;
      return v === null && src.hold ? held : v;
    })];
  }));
  return { xsHost, xsTick, ids: at.map((i) => (i < 0 ? null : rows[i][0])), ys };
}

// What `src` still needs, as {kind, params, ...}, or null. `src` is what is drawn now:
//   port, names, hold     the stream and its channels; hold: ad-hoc
//   first                 {id, host, tick}: the oldest sample of the ring, as drawn
//   clocks                the live {hostClock, tickClocks}
//   low, high             the window's edges as drawn host times (high only under a zoom, else null)
//   span                  the window's width in seconds
export function historyNeed(h, src) {
  const { first, names, low, high, span } = src;
  if (!first || !names.length || !(low < first.host)) return null;   // the ring covers it
  const want = bucketFor(span, names.length);
  const zoomed = high !== null;
  if (names.some((n) => !h.names.includes(n)) || (!zoomed && h.bucket > 2 * want)
      || h.rows.length > h.limit) {
    Object.assign(h, empty(), { names: names.slice(), stale: h.view || h.stale });   // drawn until the new read is in
  }
  if (h.toId === null) { h.toId = first.id - 1; h.fromId = first.id; h.fromHost = first.host; }
  // The ring has been trimmed since: the lines between are stored by now.
  if (h.toId < first.id - 1) {
    const bucket = Math.max(h.bucket, want);
    return { kind: "up", bucket, params: { since_id: Math.max(h.toId, floorId), id_to: first.id - 1, bucket_ms: bucket } };
  }
  if (!h.start && low < h.fromHost) {
    if (h.fromId - 1 <= floorId) { h.start = true; return null; }
    // A zoom behind the samples held is reached at a bucket for the whole way there: the stretch it
    // shows is then read again in detail, and the way there is not read at the zoom's own.
    const bucket = Math.max(want, bucketFor(h.fromHost - low, names.length));
    return { kind: "down", low, bucket, params: { from_ts: hostTsAt(src.clocks.hostClock, low), since_id: floorId,
                                                  id_to: h.fromId - 1, bucket_ms: bucket } };
  }
  h.stale = null;   // the window is read, or has slid inside what was
  return zoomed ? detailNeed(h, src, want) : null;
}

const detailKey = (low, high) => low + "," + high;

// A zoom into reduced samples loads that stretch again in the detail its width can show.
function detailNeed(h, { low, high, first }, want) {
  const v = h.view;
  if (h.bucket <= 2 * want || !v) { h.detail = null; return null; }
  const key = detailKey(low, high);
  if (h.detail && h.detail.key === key) {
    if (h.detail.done) return null;
  } else {
    // One kept sample either side, so the traces run off both edges.
    const ids = v.ids, n = ids.length;
    let a = firstAtOrAfter(v.xsHost, low, n) - 1, b = firstAtOrAfter(v.xsHost, high, n);
    while (a >= 0 && ids[a] === null) a--;
    while (b < n && ids[b] === null) b++;
    h.detail = { key, rows: [], done: false, view: null, since: a < 0 ? floorId : ids[a] - 1,
                 to: b < n ? ids[b] : h.toId, next: b < n ? b : null };
  }
  const d = h.detail;
  return { kind: "detail", key, params: { since_id: d.since, id_to: d.to, bucket_ms: want } };
}

// The drawn sample after the detail's newest: the kept one it ends at has the same place, so it is
// placed before whatever follows that.
function detailNext(h, first) {
  const v = h.view;
  for (let i = h.detail.next === null ? v.ids.length : h.detail.next + 1; i < v.ids.length; i++) {
    if (v.ids[i] !== null) return { id: v.ids[i], host: v.xsHost[i], tick: v.xsTick[i] };
  }
  return first;
}

// Take one page in. `page` is /plot/history's answer to `need`.
export function takePage(h, src, need, page) {
  const rows = page.rows.filter((r) => Array.isArray(r) && Number.isFinite(r[1]) && Number.isFinite(r[2]) && Array.isArray(r[3]));
  if (need.kind === "detail") {
    const d = h.detail;
    if (!d || d.key !== need.key) return;
    d.rows = rows.concat(d.rows);
    d.to = page.from_id - 1;
    if (page.more) return;
    d.done = true;
    d.view = viewOf(d.rows, h.names, src, detailNext(h, src.first));
    return;
  }
  if (need.kind === "up") {
    // Newest first: until the page reaches the rows held, the hole stays, and the next asks again.
    if (page.more) { h.pendingUp = rows.concat(h.pendingUp || []); need.params.id_to = page.from_id - 1; return; }
    h.rows = h.rows.concat(rows, h.pendingUp || []);
    h.pendingUp = null;
    h.toId = need.top;
    h.bucket = Math.max(h.bucket, need.bucket);
    forget(h, src);
  } else {
    h.rows = rows.concat(h.rows);
    h.fromId = Math.min(h.fromId, page.from_id);   // a floor above it says there is nothing older
    h.bucket = Math.max(h.bucket, need.bucket);
    if (page.from_id - 1 <= floorId) h.start = true;
  }
  h.detail = null;
  h.view = h.rows.length ? viewOf(h.rows, h.names, src, src.first) : null;
  if (need.kind === "down") {
    h.fromHost = page.more ? (h.view ? Math.min(h.fromHost, h.view.xsHost[0]) : h.fromHost) : Math.min(h.fromHost, need.low);
    // Only what a live window gathers from here on counts against the limit: a window that needs
    // more rows than expected would else be dropped and read again for ever.
    h.limit = h.rows.length + 3 * ROWS_TARGET;
    if (h.start || !page.more) h.stale = null;
  }
}

// A window that slides leaves its oldest rows behind; drop them a quarter of its width past it.
function forget(h, { low, span, clocks }) {
  const ts = hostTsAt(clocks.hostClock, low - span / 4);
  const keep = h.rows.findIndex((r) => r[1] >= ts);
  if (keep <= 0) return;
  h.rows = h.rows.slice(keep);
  h.fromId = h.rows[0][0];
  h.fromHost = low - span / 4;
  h.start = false;
}

// Ask for what `look()` (the owner's current src) still needs, page after page, then `changed()`.
export function fillHistory(h, look, changed) {
  if (h.busySince || active >= MAX_ACTIVE || Date.now() < h.retryAt) return;
  const src = look();
  const need = src && historyNeed(h, src);
  if (!need) { h.failed = false; h.since = 0; return; }
  h.busySince = Date.now();
  h.since = h.since || h.busySince;   // over every page of one read
  active += 1;
  run(h, look, need, changed);
}

async function run(h, look, need, changed) {
  const at = gen;
  need.top = need.params.id_to;
  try {
    for (;;) {
      const src = look();
      const q = new URLSearchParams({ names: h.names.join(","), port: src.port });
      for (const [k, v] of Object.entries(need.params)) q.set(k, String(v));
      const page = await api("GET", "/plot/history?" + q.toString(), undefined, undefined, { background: true });
      if (gen !== at) return;
      if (!page || !Array.isArray(page.rows) || !Number.isInteger(page.from_id)) throw new Error("bad answer");
      const now = look();
      if (!now) return;
      takePage(h, now, need, page);
      if (need.kind !== "up" || !page.more) break;
    }
    h.failed = false; h.tries = 0; h.retryAt = 0;
  } catch (e) {
    if (gen !== at) return;
    h.pendingUp = null;
    h.failed = true;
    h.retryAt = Date.now() + Math.min(RETRY_MAX_MS, RETRY_MS * 2 ** h.tries++);
    console.error("plot history failed:", e);
  } finally {
    active -= 1;
    h.busySince = 0;
    if (gen === at) changed();
  }
}

// What the panel's head says: "" while there is nothing to say.
export function historyNote(h) {
  if (h.failed) return "history not loaded";
  return h.since && Date.now() - h.since > NOTE_AFTER_MS ? "loading history" : "";
}

// The stored samples to draw before the ring for `src`'s window: a zoom's detail once it is in,
// else the window's own, or null where the ring covers it.
export function historyView(h, { low, high, first }) {
  if (!first || !(low < first.host)) return null;
  const d = high !== null && h.detail;
  return d && d.view && d.key === detailKey(low, high) ? d.view : h.stale || h.view;
}

// The line ids that hold what `view` draws from `lo` to `hi` (drawn, under the tick base if `byTick`),
// as {sinceId, idTo}, or null with none. `next` is the id drawn after the view's last. Each side runs
// to the kept sample past it, so nothing the reduction left out inside the window is missed.
export function viewIds(view, byTick, lo, hi, next) {
  const xs = byTick ? view.xsTick : view.xsHost, { ids } = view, n = ids.length;
  let a = firstAtOrAfter(xs, lo, n) - 1, b = firstAtOrAfter(xs, hi, n);
  while (a >= 0 && ids[a] === null) a--;
  while (b < n && (ids[b] === null || xs[b] === hi)) b++;
  const sinceId = a >= 0 ? ids[a] : ids.find((id) => id !== null) - 1, idTo = (b < n ? ids[b] : next) - 1;
  return sinceId < idTo ? { sinceId, idTo } : null;
}

// `src`'s samples with `view`'s in place of those before index `from`: {xsHost, xsTick, ids, ys}.
// What `src` holds from outside the view stays: a page of it may still be to come. `hold`: a channel
// keeps its value over the seams (viewOf).
export function joinHistory(view, src, names, from = 0, hold = false) {
  const m = view.xsHost.length, k = src.xsHost.length, last = view.ids.findLast((id) => id !== null);
  while (from > 0 && (src.ids[from - 1] === null || src.ids[from - 1] > last)) from--;
  const n = from < k ? firstAtOrAfter(view.xsHost, src.xsHost[from], m) : m;
  const head = n ? Math.min(from, firstAtOrAfter(src.xsHost, view.xsHost[0], k)) : from;
  const join = (a, b) => b.slice(0, head).concat(n === m ? a : a.slice(0, n), b.slice(from));
  const ys = new Map(names.map((nm) => [nm, join(view.ys.get(nm) || new Array(m).fill(null),
                                                 src.ys.get(nm) || new Array(k).fill(null))]));
  if (hold && head) {
    for (const col of ys.values()) {
      const held = col[head - 1];
      for (let i = head; held !== null && i < head + n && col[i] === null && view.ids[i - head] !== null; i++) col[i] = held;
    }
  }
  return { ...src, xsHost: join(view.xsHost, src.xsHost), xsTick: join(view.xsTick, src.xsTick), ids: join(view.ids, src.ids), ys };
}

// The drawn host time of drawn `x`, which under the tick base lies before `first`: read off the
// stored samples held, or carried back from the oldest.
export function hostOfTick(h, x, first) {
  const v = h.stale || h.view, n = v ? v.xsTick.length : 0, i = n ? firstAtOrAfter(v.xsTick, x, n) : 0;
  const point = (k) => (k >= 0 && k < n ? [v.xsTick[k], v.xsHost[k]] : k === n && first ? [first.tick, first.host] : null);
  return hostBetween({ below: point(i - 1), above: point(i) }, x);
}

// One lane's transitions out of the view: {xsHost, xsTick, vs}. A break is a null vertex.
export function laneView(view, name) {
  if (!view.lanes) view.lanes = new Map();
  let lane = view.lanes.get(name);
  if (lane) return lane;
  lane = { xsHost: [], xsTick: [], vs: [] };
  const ys = view.ys.get(name) || [];
  for (let i = 0; i < ys.length; i++) {
    if ((ys[i] === null && view.ids[i] !== null) || (lane.vs.length ? lane.vs.at(-1) === ys[i] : ys[i] === null)) continue;
    lane.xsHost.push(view.xsHost[i]); lane.xsTick.push(view.xsTick[i]); lane.vs.push(ys[i]);
  }
  view.lanes.set(name, lane);
  return lane;
}
