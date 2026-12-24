import { api, lineTick, writtenOut } from "./state.js";
import { continueHost, firstAtOrAfter, hostX, stampedBy, tickOffsetNear, TICK_JUMP_SLACK_MS } from "./timewindow.js";

// ---- markers on the charts and the digital lanes (SPEC 9.2) --------------------------
//
// The marker rows the page holds, where each sits on a chart's or a port's lanes' x axis, and
// which of them share a line on screen. DOM-free: plots.js and digital.js draw the result.

const MARKER_CAP = 2000;     // newest kept; the terminal and the capture still hold the rest
const MARKER_SLACK = 256;    // overshoot before a block trim, as PLOT_SLACK
const GROUP_PX = 3;          // lines closer than this draw as one
const HIT_PX = 5;            // how near the pointer must be to a line to read its text
const TAG_LINES = 3;         // texts a tag lists before "+N more"

let rows = [];               // marker rows, ascending by id

// Hold one marker row. Rows can arrive below the newest held (the history seed), and one the
// seed already brought comes again with the backfill. Returns whether it was new.
function holdMarker(row) {
  if (!row || row.chan !== "marker" || !Number.isInteger(row.id) || !Number.isFinite(row.ts)
      || typeof row.raw !== "string") return false;
  let at = rows.length;
  while (at > 0 && rows[at - 1].id > row.id) at--;
  if (at > 0 && rows[at - 1].id === row.id) return false;
  rows.splice(at, 0, row);
  if (rows.length > MARKER_CAP + MARKER_SLACK) rows.splice(0, rows.length - MARKER_CAP);
  return true;
}

// A marker in stream order. It may be the first row after a backward host clock step, so it
// opens the step's epoch as a sample would (timewindow.continueHost).
function markerIngest(row, hostClock) {
  if (!holdMarker(row)) return false;
  continueHost(hostClock, row.id, row.ts, stampedBy(row));
  return true;
}

// Markers fetched with the plot history, whose host clock steps plots.js plotSeed has opened.
function seedMarkers(list) {
  let added = false;
  for (const row of list) if (holdMarker(row)) added = true;
  return added;
}

function heldMarkers() { return rows; }
function clearMarkers() { rows = []; older = { from: Infinity, busy: false, retryAt: 0 }; }

// The markers a window reaching back past the page's own needs: `from` is the host time they are
// held from. A cleared page starts a new `older`, so an answer still out finds it is not wanted.
let older = { from: Infinity, busy: false, retryAt: 0 };

// Load the markers from host time `ts` on, newest first, then `changed()` when any was new.
// Lines at or below `floorId` were cleared.
async function fillMarkers(ts, floorId, changed) {
  const o = older;
  if (!(ts < o.from) || o.busy || Date.now() < o.retryAt) return;
  o.busy = true;
  const q = new URLSearchParams({ chan: "marker", since_ts: String(ts), since_id: String(floorId), limit: "1000" });
  try {
    const body = await api("GET", "/lines?" + q.toString(), undefined, undefined, { background: true });
    if (o !== older) return;
    o.from = ts;
    if (seedMarkers((body && body.lines) || [])) changed();
  } catch (e) {
    o.retryAt = Date.now() + 10000;
    console.error("marker history failed:", e);
  } finally { o.busy = false; }
}

// A marker's text as shown. A firmware marker's raw line is stored whole ("!m @123 boot done"),
// so the wire prefix goes; a host marker (dir "-") is the user's text as typed, prefix or not
// (state.js computeTick). Tokens split on spaces only (SPEC 2.1), and the tick word needs text
// after it.
function markerText(row) {
  return row.dir === "-" ? row.raw : row.raw.replace(/^!m +(@\d+ +(?=[^ ]))?/, "");
}

// The samples of one chart as `placeMarker` reads them: the nearest [host, tick] at or before
// and after a drawn host time. digital.js builds its own over a port's lanes.
function sampleNeighbours(xsHost, xsTick) {
  return (host) => {
    const n = xsHost.length, i = firstAtOrAfter(xsHost, host, n);
    if (i < n && xsHost[i] === host) return { below: [host, xsTick[i]], above: [host, xsTick[i]] };
    return { below: i > 0 ? [xsHost[i - 1], xsTick[i - 1]] : null,
             above: i < n ? [xsHost[i], xsTick[i]] : null };
  };
}

// Where `row` is drawn among `port`'s samples: {x, est}, or null before the first of them.
// Host and relative time place it by receive time. Under MCU tick a firmware marker sits at its
// own tick, but only on its own port: two boards' ticks are not comparable. Any other marker is
// estimated (`est`): its receive time interpolated between the samples either side of it, so it
// stays between the same two samples under every time base.
function placeMarker(row, port, neighbours, timeMode, { hostClock, tickClocks }) {
  const host = hostX(hostClock, row.id, row.ts);
  const { below, above } = neighbours(host);
  if (!below) return null;
  if (timeMode !== "tick") return { x: host, est: false };
  const est = above && above[0] > below[0]
    ? below[1] + (above[1] - below[1]) * (host - below[0]) / (above[0] - below[0])
    : below[1] + (host - below[0]) * 1000;
  const own = (row.port || "-") === port ? lineTick(row) : null;
  if (own === null) return { x: est, est: true };
  // A marker printed at boot precedes the sample that shows the reset, so its host time alone
  // would give it the old clock's offset.
  const x = own + tickOffsetNear(tickClocks, port, host, own, est);
  // The same marker with no sample after it yet: nothing says where the new clock starts.
  if (!above && x < below[1] - TICK_JUMP_SLACK_MS) return { x: est, est: true };
  return { x, est: false };
}

// The lines to draw over a window: [{px, est, marks: [{row, est}]}], left to right. Markers within
// GROUP_PX of a line's first one share it; if any is exact the line is solid and sits at that one.
function markerLines(list, place, { xmin, xmax, toPx }) {
  const hits = [];
  for (const row of list) {
    const p = place(row);
    if (p && p.x >= xmin && p.x <= xmax) hits.push({ px: toPx(p.x), row, est: p.est });
  }
  hits.sort((a, b) => a.px - b.px || a.row.id - b.row.id);
  const out = [];
  for (const { px, row, est } of hits) {
    let line = out.at(-1);
    if (!line || px - line.first >= GROUP_PX) {
      line = { px, first: px, est: true, marks: [] };
      out.push(line);
    }
    line.marks.push({ row, est });
    if (!est && line.est) { line.est = false; line.px = px; }
  }
  return out;
}

// The line under pixel `px`, or null.
function lineNear(lines, px) {
  let best = null, dist = HIT_PX;
  for (const l of lines || []) {
    const d = Math.abs(l.px - px);
    if (d <= dist) { best = l; dist = d; }
  }
  return best;
}

// A line's hover text, one marker per row; "~" marks an estimated position, as it marks an
// estimated tick in the terminal.
function lineTag(line) {
  const text = line.marks.slice(0, TAG_LINES)
    .map(({ row, est }) => (est ? "~ " : "") + writtenOut(markerText(row).replace(/[\r\n]+/g, " ")));
  if (line.marks.length > TAG_LINES) text.push(`+${line.marks.length - TAG_LINES} more`);
  return text.join("\n");
}

// Show `line`'s tag in `el`, `left` px into its container, or hide it when there is none.
function paintTag(el, line, left, flip) {
  if (!line) { if (!el.hidden) el.hidden = true; return; }
  const text = lineTag(line);
  if (el.textContent !== text) el.textContent = text;
  el.style.left = left + "px";
  el.classList.toggle("flip", flip);
  el.hidden = false;
}

// Stroke the lines on a 2d context, `x0` px in, from `top` to `bottom`; `scale` is the context's
// device px per CSS px (uPlot's is unscaled). `heads` adds a small triangle at the top.
function drawMarkerLines(g, lines, { x0 = 0, top, bottom, scale = 1, color, heads = false }) {
  if (!lines.length) return;
  g.save();
  g.strokeStyle = g.fillStyle = color;
  g.lineWidth = scale;
  for (const { px, est } of lines) {
    const x = Math.round(x0 + px * scale) + (scale % 2 ? 0.5 : 0);
    g.setLineDash(est ? [4 * scale, 3 * scale] : []);
    g.beginPath(); g.moveTo(x, top); g.lineTo(x, bottom); g.stroke();
    if (!heads) continue;
    g.beginPath();
    g.moveTo(x - 4 * scale, top); g.lineTo(x + 4 * scale, top); g.lineTo(x, top + 5 * scale);
    g.fill();
  }
  g.restore();
}

export { markerIngest, seedMarkers, fillMarkers, heldMarkers, clearMarkers, markerText, sampleNeighbours,
         placeMarker, markerLines, lineNear, lineTag, paintTag, drawMarkerLines, MARKER_CAP, MARKER_SLACK };
