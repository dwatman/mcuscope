import { $, api, hooks, state, buffer, portColor, lineTick, noteRowTick,
         tickAnchors, userText, writtenOut } from "./state.js";
import { ALL_CHANS, REGEX_BUDGET_MS, HISTORY_PAGE, HISTORY_HOPS, newPaneModel, historyIdTo,
         historyFloor, planHistoryPage, planNewerPage, parseMoment, momentText, nearestRow, narrowGap, emptyPaneText,
         paneHint, offersOlder, offersNewer, tsColumnWidth, paneCfgFromStorage,
         regexDialectIssue, asciiSpaces, gapTitle, isDataRow, hiddenDataText, DATA_TITLE, matchesRaw,
         withoutSgr, sgrRuns, textPieces, lineLevel, hostTime, copyLine } from "./pane.js";
import { estimateTick, fmtDelta, noteTickAnchor, tickNear, TIME_AXIS_LABELS } from "./timewindow.js";
import { anyLive, bornPaused, freezeChanged, onFreezeChanged, pauseAll,
         pauseAllLabel, registerSurface } from "./freeze.js";
import { charts, clearZoom, scheduleResizeRedraw, onResizeRedraw, paneMouseMove, paneMouseLeave,
         clearAllCharts } from "./plots.js";
import { markDigitalDirty, clearAllDigital } from "./digital.js";
import { markerText } from "./markers.js";
import { populateCmdPort } from "./cmdbar.js";
import { openExportDialog } from "./exportdlg.js";
import { setRadios, rovingRadios } from "./chrome.js";
import { showCanUnfilter } from "./can.js";

// ---- terminal: shared line buffer + dynamically added, per-pane filtered views -----
//
// One WebSocket (all ports) and one client-side ring buffer feed every pane; a pane is
// just a filtered projection of that buffer, so adding a pane costs nothing on the wire.
//
// Rendering is batched: incoming lines are queued and flushed up to ~30 times a second, 4 on a
// busy stream (FLUSH_BUSY_MS), and paused panes append nothing at all - the buffer
// keeps filling but the frozen pane does no DOM work, so CPU drops to idle when paused.

const TAG = { debug: "dbg", cmd: "cmd", resp: "resp", event: "evt", marker: "mrk", sys: "sys" };
const VIEW_MAX = 5000;     // DOM lines kept per pane
const MAX_PANES = 5;       // enough for real use; one socket feeds them all
const TIME_MODES = ["host", "tick", "rel", "delta"];   // the stored timeMode must be one of these
const REGEX_DEBOUNCE_MS = 200;
const FLUSH_MS = 33;       // ~30 fps: batch appends into one render per frame per pane
// From BUSY_RATE lines/s each flush repaints a whole screenful, so the flush rate sets the
// browser's CPU cost; slower lines keep 33 ms so a typed command's reply shows at once.
const FLUSH_BUSY_MS = 250;
const BUSY_RATE = 200;
const LINE_H = 18;         // fixed row height (must match .ln height in style.css)
const OVERSCAN = 8;        // rows rendered above/below the viewport for smooth scrolling
const panes = [];
// `prev` is the row displayed above this one in its pane (delta mode only).
function fmtTs(pane, row, prev) {
  if (state.timeMode === "delta") return fmtDelta(row.ts, prev ? prev.ts : null);
  if (state.timeMode === "rel") {
    const base = state.anchorTs == null ? row.ts : state.anchorTs;
    return (row.ts - base).toFixed(3) + "s";   // sign only when negative
  }
  if (state.timeMode === "tick") {
    const zero = state.anchorTick == null ? 0 : state.anchorTick;
    const t = lineTick(row);
    if (t != null) return String(t - zero);
    if (row.chan === "gap") return "-";
    // No tick of its own: "~" marks an estimate from the port's last earlier tick (timewindow.js).
    const est = estimateTick(anchorsFor(pane), row);
    return est == null ? "~-" : "~" + (est - zero);
  }
  return hostTime(row.ts);
}

// The tick anchors a pane's estimates read: while paused, the snapshot taken with its rows
// (setAutoscroll), since the live store is a ring per port (timewindow.js ANCHOR_CAP) that a long
// pause rotates past, turning every `~N` into `~-`. A snapshot of an older capture reads nothing.
function anchorsFor(pane) {
  const f = pane.frozenAnchors;
  return f && f.gen === state.captureGen ? f.map : tickAnchors;   // resuming nulls it
}

function snapshotAnchors(rows) {
  const map = new Map();
  for (const row of rows) {
    const port = row.port || "-";
    if (!map.has(port)) map.set(port, (tickAnchors.get(port) || []).slice());
  }
  return { gen: state.captureGen, map };
}

function matches(pane, row) {
  // A backfill gap divider (api.js gapRow) is not a captured line: it says that lines are
  // missing here, which is true of every pane's view of this point in the capture, so it is
  // not subject to the port/channel/regex filters - and "gap" is in no pane's channel set,
  // so without this it would be filtered out of all of them.
  if (row.chan === "gap") return true;
  if (!inScope(pane, row)) return false;
  // regexTest reads pane.regex afresh: the first of the two searches may spend the budget.
  if (pane.regex && !matchesRaw((text) => !pane.regex || regexTest(pane, text), row.raw)) return false;
  return true;
}

// The port, channel and DATA filters alone: what the regex is choosing from (see updateShown).
function inScope(pane, row) {
  return onChannels(pane, row) && (pane.data || !isDataRow(row));
}

// Port "" is the daemon's own rows, which its `port=` returns with any port's (SPEC 3.4), so the
// pane shows what its export holds.
function onChannels(pane, row) {
  if (pane.port !== "all" && row.port !== pane.port && row.port !== "") return false;
  return pane.channels.has(row.chan);
}

// Whether the DATA chip is what hides `row`: with EVT off, that chip already says so.
function hiddenData(pane, row) { return !pane.data && isDataRow(row) && onChannels(pane, row); }

// The port tag tells boards apart, so it shows when the pane can hold more than one: several are
// attached, or its rows come from several (after a restart, or a detach, the rows still do).
function showsPortTag(pane) {
  return pane.port === "all" && (state.knownAliases.length > 1 || pane.rowPorts.size > 1);
}

function notePorts(pane, rows) {
  for (const r of rows) if (r.port) pane.rowPorts.add(r.port);   // "" is the daemon itself
}

function buildLine(pane, row, prev) {
  const d = lineEl(pane, row, prev);
  if (row.id === pane.markId && row.chan !== "gap") d.classList.add("sought");
  return d;
}

function lineEl(pane, row, prev) {
  const chan = row.chan || "debug";
  const d = document.createElement("div");
  d.__row = row;   // let a hover drive the plot cursor to this line's time (see initTerminal)
  d.__anchors = anchorsFor(pane);   // and its `~N` estimate the anchors its stamp read (plots.js)
  const ts = document.createElement("span");
  ts.className = "ts";
  ts.textContent = fmtTs(pane, row, prev);
  const col = tsColumnWidth(pane.tsCol, state.timeMode, ts.textContent);
  if (col !== pane.tsCol) {
    pane.tsCol = col;
    pane.scrollEl.style.setProperty("--ts-ch", col.ch + "ch");   // .ln .ts min-width
  }

  // A firmware marker and a backfill gap are the same shape on screen: a full-width divider
  // instead of a line. The gap keeps the marker classes so it inherits that styling, and adds
  // its own for anything that wants to tell the two apart; its raw text already names itself
  // ("gap: N lines not loaded"), so it needs no prefix of its own.
  if (chan === "marker" || chan === "gap") {
    d.className = chan === "gap" ? "ln marker gap" : "ln marker";
    const div = document.createElement("span");
    div.className = "divider";
    // markerText strips a firmware marker's wire prefix; its tick already shows in the
    // timestamp column via lineTick. The text sits in its own span so it can shrink and take
    // the ellipsis (style.css).
    const text = document.createElement("span");
    text.className = "divider-text";
    text.textContent = chan === "gap" ? row.raw
      : "marker: " + writtenOut(markerText(row));
    div.appendChild(text);
    // Clipped like a .msg line (see below), with the same escape; a gap explains itself.
    div.title = chan === "gap" ? gapTitle(row) : text.textContent;
    d.append(ts, div);
    return d;
  }

  const isErr = chan === "resp" && /\bERR\b/.test(row.raw);
  d.className = "ln " + chan + (isErr ? " err" : "");
  d.appendChild(ts);
  if (pane.tagged) {
    const pt = document.createElement("span");
    pt.className = "port-tag";
    pt.textContent = row.port || "-";
    pt.style.color = portColor(row.port);
    d.appendChild(pt);
  }
  const tag = document.createElement("span");
  tag.className = "tag";
  tag.textContent = TAG[chan] || chan;
  d.appendChild(tag);
  const msg = document.createElement("span");
  msg.className = "msg";
  // A sys row can name a session or a device, which are typed text as a marker's is.
  const raw = chan === "sys" ? writtenOut(row.raw) : row.raw;
  const { text, runs, at } = sgrRuns(raw);
  // The regex hit is wrapped in <mark>, charged to the same budget as the filter test, so a
  // pattern that backtracks here is dropped exactly as one that backtracks there. A pattern that
  // matches only the captured form (it names the escape) marks the text its match covers.
  let m = pane.regex ? regexExec(pane, text) : null, mark = null;
  if (m) mark = { from: m.index, to: m.index + m[0].length };
  else if (pane.regex && text !== raw && (m = regexExec(pane, raw))) {
    mark = { from: at(m.index), to: at(m.index + m[0].length) };
  }
  if (mark && mark.from === mark.to) mark = null;
  if (chan === "debug" && !runs.length) {   // a line with colours of its own keeps them
    const level = lineLevel(text);
    if (level) d.className += " lvl-" + level;
  }
  if (!runs.length && !mark) msg.textContent = text;
  else {
    for (const piece of textPieces(text, runs, mark)) {
      let node = document.createTextNode(piece.text);
      if (piece.colour !== null) {
        const c = document.createElement("span");
        c.className = "sgr" + piece.colour;   // a class per colour, never a style from the wire
        c.appendChild(node);
        node = c;
      }
      if (piece.mark) {
        const mk = document.createElement("mark");
        mk.appendChild(node);
        node = mk;
      }
      msg.appendChild(node);
    }
  }
  // Rows are a fixed 18px (LINE_H) because the virtualizer computes scroll offsets from it, so
  // wrapping is not available and a 255-byte line loses its tail off the right edge - roughly
  // 30 characters survive at the 320px minimum pane width. The tooltip is the only escape that
  // costs the virtualizer nothing (a per-row horizontal scroller cannot fit in 18px, and making
  // the list itself scroll sideways would make the scroll extent jump, since only a screenful
  // of rows is measured at a time). CSS adds an ellipsis so a clipped line is visibly clipped.
  msg.title = text;
  d.appendChild(msg);
  return d;
}

// With a regex set the readout says what it is choosing from: the rows in scope (port, channel
// and DATA) before the pattern. Rows pulled from the capture by loadHistory are counted in
// as they passed the pattern too. The data lines the pane leaves out are counted beside it.
function updateShown(pane) {
  syncHint(pane);
  // A jump's rows are not the page's loaded lines, so there is no count to set them against.
  const { total, hidden } = pane.seek ? { total: 0, hidden: 0 } : scopeCounts(pane);
  let n = pane.rows.length;
  for (const r of pane.rows) if (r.chan === "gap") n -= 1;   // a divider is not a line
  pane.shownEl.textContent = pane.regexSrc && !pane.seek ? `${n} / ${pane.historyLoaded + total} lines`
    : n + " lines";
  if (!pane.dataEl) return;
  // Nor can the data lines a jump leaves out be counted, as the daemon does not serve them.
  const uncounted = pane.seek && !pane.data && pane.channels.has("event");
  pane.dataEl.hidden = !hidden && !uncounted;
  pane.dataEl.textContent = hidden ? hiddenDataText(hidden) : uncounted ? "data lines hidden" : "";
}

// The in-scope count and the hidden data lines, kept per pane and extended by the rows appended
// since, since a render runs 30 times a second per live pane. `total` grows with the pane, whose
// rows outlive the shared buffer, so a trim of the buffer takes nothing off it. `hidden` counts
// the buffer alone, which is what ticking DATA would show, so a changed first row (a trim, a
// freeze snapshot that left out cleared rows) counts it afresh. A raised clear point restarts
// both; a filter change drops them in resetHistory.
function scopeCounts(pane) {
  const top = pane.autoscroll ? Infinity : pane.frozenId;
  const src = pane.autoscroll ? buffer : (pane.frozenRows || buffer);
  let s = pane.scope;
  if (!s || s.clearId !== pane.clearId) {
    s = pane.scope = { head: src[0], clearId: pane.clearId, n: 0, lastId: 0, total: 0, hidden: 0 };
  }
  if (s.head !== src[0]) { s.head = src[0]; s.n = 0; s.hidden = 0; }
  for (; s.n < src.length; s.n++) {
    const row = src[s.n];
    if (row.id <= pane.clearId || row.id > top || row.chan === "gap") continue;
    if (hiddenData(pane, row)) s.hidden += 1;
    if (row.id <= s.lastId) continue;
    s.lastId = row.id;
    if (inScope(pane, row)) s.total += 1;
  }
  return s;
}

function syncHint(pane) {
  // Under one row of overflow every scroll lands at the bottom, which resumes the pane.
  const viewH = pane.viewH || pane.scrollEl.clientHeight || 300;
  // At the top already (a filter change leaves the view there), no scroll event is coming either.
  // A live pane asks neither, and reading scrollTop here would force a layout on every flush.
  const scrolls = pane.autoscroll
    || ((pane.rows.length - 1) * LINE_H >= viewH && pane.scrollEl.scrollTop >= LINE_H);
  const t = paneHint(pane, scrolls, buffer);
  if (pane.hintEl.textContent !== t) {
    pane.hintEl.textContent = t;
    pane.hintEl.title = t;   // a narrow pane cuts it to an ellipsis, or to nothing beside the button
    if (pane.olderBtn) pane.olderBtn.title = `${t}: read the next pages of the capture for lines this pane's filter matches`;
  }
  if (pane.olderBtn) pane.olderBtn.hidden = !offersOlder(pane, scrolls, buffer);
  if (pane.newerBtn) pane.newerBtn.hidden = !offersNewer(pane, scrolls);
  if (pane.backBtn) pane.backBtn.hidden = !pane.seek;
}

function updateJump(pane) {
  pane.jumpBtn.textContent = pane.pending > 0 ? `↓ ${pane.pending} new` : "↓ latest";
}

// Virtualized render: only the ~visible screenful of rows ever exists in the DOM.
// paddingTop / paddingBottom stand in for the off-screen rows so the scrollbar is exact
// and scrolling is smooth. Render cost is bounded (one screenful) no matter how many
// thousands of lines are buffered - this is what keeps CPU low.
//
// `shift` (flush only) allows the append-only path below: everything else - a scroll jump, a
// rebuild, a time-mode change - rebuilds the whole window, because the rows it already holds
// may need different markup.
function render(pane, shift = false) {
  const sc = pane.scrollEl;
  const total = pane.rows.length;
  // Cached: this read is interleaved with the writes below, so it forces a layout per pane
  // per flush. Invalidated (set to 0) wherever the pane can change height.
  if (!pane.viewH) pane.viewH = sc.clientHeight || 300;
  const visCount = Math.ceil(pane.viewH / LINE_H) + OVERSCAN * 2;
  let first;
  if (pane.autoscroll) {
    first = Math.max(0, total - visCount);
  } else {
    const maxFirst = Math.max(0, total - visCount);
    pane.winTop = sc.scrollTop;
    first = Math.min(Math.max(0, Math.floor(pane.winTop / LINE_H) - OVERSCAN), maxFirst);
  }
  const last = Math.min(total, first + visCount);

  refillRegexBudget(pane);   // one render is one episode: buildLine's <mark> spends from it
  // A tag column that comes or goes changes every row, so the window is redrawn whole.
  const tagged = showsPortTag(pane);
  if (tagged !== pane.tagged) shift = false;
  pane.tagged = tagged;
  // Tick stamps read state.anchorTick, which the first ticked row after clear-all sets: rows
  // drawn before it moved keep the old zero, so a moved zero redraws the window whole.
  if (pane.tickZero !== state.anchorTick) shift = false;
  pane.tickZero = state.anchorTick;
  if (!(shift && shiftWindow(pane, first, last))) {
    drawWindow(pane, first, last);
  }
  if (!total) renderEmpty(pane);
  pane.winFirst = first;
  pane.winLast = last;
  pane.vlist.style.paddingTop = (first * LINE_H) + "px";
  pane.vlist.style.paddingBottom = ((total - last) * LINE_H) + "px";
  updateShown(pane);
  if (pane.autoscroll) { pane.selfScroll = true; sc.scrollTop = 1e9; }
  // selfScroll marks the scroll event a move made here fires as ours. With the offset where the
  // handler last saw it nothing moved and no event is coming, so a flag left set would swallow
  // the user's next scroll: on a paused pane, the top hit that pages history.
  if (pane.selfScroll) {
    pane.winTop = sc.scrollTop;   // past any clamp to the new extent
    if (pane.winTop === pane.seenTop) pane.selfScroll = false;
  }
}

// The drawn row that holds `node`, or null.
function rowOf(node) {
  const el = node && (node.closest ? node : node.parentElement);
  const ln = el && el.closest(".ln");
  return ln && ln.__row ? ln : null;
}

// The drawn rows the page's selection starts and ends in. The browser keeps a selection only as
// long as those two elements stay in the page, so a drag that scrolls the list, or a scroll before
// the copy, must neither remove nor replace them.
function selectionEnds(pane) {
  const sel = document.getSelection && document.getSelection();
  if (!sel || !sel.rangeCount) return [];
  const ends = [rowOf(sel.anchorNode), rowOf(sel.focusNode)].filter((el) => el && pane.vlist.contains(el));
  return ends[0] === ends[1] ? ends.slice(0, 1) : ends;
}

// What a drawn row shows: its text, and the regex hits marked in it with the text ahead of each.
function look(el) {
  const marks = [...el.querySelectorAll("mark")]
    .flatMap((m) => [m.previousSibling ? m.previousSibling.textContent : "", m.textContent]);
  return [el.textContent, ...marks].join("\0");
}

// Build the window's rows into the page. A row a selection ends in stays the element it was, or,
// outside the window, stays in the page unseen (.offview) on the side its line is on.
function drawWindow(pane, first, last) {
  const els = [];
  for (let i = first; i < last; i++) els.push(buildLine(pane, pane.rows[i], pane.rows[i - 1]));
  const before = [], after = [], kept = new Set();
  for (const el of pane.rows.length ? selectionEnds(pane) : []) {
    const at = pane.rows.indexOf(el.__row);
    // Not one of the pane's lines any more, unless it was trimmed off the top while selected.
    if (at < 0 && el.__row.id >= pane.rows[0].id) continue;
    if (at >= first && at < last) {
      const fresh = els[at - first];
      if (look(el) !== look(fresh)) continue;   // drawn differently now (another time base or regex)
      el.className = fresh.className;
      el.classList.remove("offview");
      els[at - first] = el;
    } else {
      el.classList.add("offview");
      (at < first ? before : after).push(el);
    }
    kept.add(el);
  }
  const byId = (a, b) => a.__row.id - b.__row.id;
  pane.heldEls = [...before.sort(byId), ...after.sort(byId)];
  let frag = document.createDocumentFragment();
  if (kept.size) {
    for (const el of [...pane.vlist.children]) if (!kept.has(el)) el.remove();
    for (const el of [...before, ...els, ...after]) {
      if (kept.has(el)) { pane.vlist.insertBefore(frag, el); frag = document.createDocumentFragment(); }
      else frag.appendChild(el);
    }
    pane.vlist.appendChild(frag);
  } else {
    for (const el of els) frag.appendChild(el);
    pane.vlist.replaceChildren(frag);
  }
  pane.domEls = els;
}

// An empty pane names the likely cause (pane.js emptyPaneText). The element is not a row: it
// is not in domEls, so the next render with rows replaces it through the rebuild path.
function renderEmpty(pane) {
  const top = pane.autoscroll ? Infinity : pane.frozenId;
  const src = pane.autoscroll ? buffer : (pane.frozenRows || buffer);
  let total = 0, scoped = 0, hidden = 0;
  for (const row of src) {
    if (row.id <= pane.clearId || row.id > top) continue;
    total += 1;
    if (inScope(pane, row)) scoped += 1;
    else if (hiddenData(pane, row)) hidden += 1;
  }
  const msg = pane.seek ? { text: pane.seek.loading ? "Loading lines" : "No line in the capture matches these filters", title: "" }
    : emptyPaneText({ total, scoped, cleared: pane.clearId > 0,
    ports: state.knownAliases.length, port: pane.port, channels: pane.channels.size,
    regex: !!pane.regex, hidden });
  if (!msg) { pane.vlist.replaceChildren(); return; }
  const cur = pane.vlist.children.length === 1 ? pane.vlist.children[0] : null;
  const el = cur && cur.className === "empty-state" ? cur : document.createElement("div");
  if (el.textContent !== msg.text) el.textContent = msg.text;
  el.title = msg.title;
  if (el === cur) return;
  el.className = "empty-state";
  pane.vlist.replaceChildren(el);
}

// An empty pane's rows never reach its queue (they do not match), so nothing re-renders it
// when lines arrive; re-derive its message once a second instead.
setInterval(() => {
  if (document.hidden) return;
  for (const p of panes) {
    if (p.rows.length) continue;
    renderEmpty(p);
    updateShown(p);   // its count, and the hint: the first loaded line gives it somewhere to search from
  }
}, 1000);

// The autoscroll case: the window slid forward over rows the DOM already holds, so drop the
// rows that scrolled off the top and append the new ones instead of rebuilding a screenful of
// elements 30 times a second. Returns false - and the caller rebuilds - unless every retained
// element still stands for exactly the row now at its index, checked by identity rather than
// trusted from bookkeeping (a VIEW_MAX trim renumbers the whole array).
function shiftWindow(pane, first, last) {
  const els = pane.domEls;
  if (!pane.autoscroll || !els || !els.length) return false;
  if (first < pane.winFirst || last < pane.winLast) return false;   // jumped back: rebuild
  if (els.length !== pane.winLast - pane.winFirst) return false;
  const shift = first - pane.winFirst;
  if (shift >= els.length) return false;                            // no overlap left to reuse
  for (let i = 0; i + shift < els.length; i++) {
    if (els[i + shift].__row !== pane.rows[first + i]) return false;
  }
  const ends = selectionEnds(pane);
  for (const el of pane.heldEls) if (!ends.includes(el)) el.remove();
  pane.heldEls = pane.heldEls.filter((el) => ends.includes(el));
  for (let i = 0; i < shift; i++) {
    if (!ends.includes(els[i])) { els[i].remove(); continue; }
    els[i].classList.add("offview");
    pane.heldEls.push(els[i]);
  }
  const kept = els.slice(shift);
  const frag = document.createDocumentFragment();
  for (let i = pane.winLast; i < last; i++) {
    const el = buildLine(pane, pane.rows[i], pane.rows[i - 1]);
    kept.push(el);
    frag.appendChild(el);
  }
  pane.vlist.appendChild(frag);
  pane.domEls = kept;
  return true;
}

// Coalesce scroll-driven re-virtualization into one render per frame per pane.
let renderScheduled = false;
const renderQueue = new Set();
// The cached scrollback height is dropped on every shared resize (window, sidebar and CAN/plot
// dividers) and, from createPane, whenever a scrollback itself changes size: adding or closing a
// pane, or a bar that wraps, resizes it with no such event.
const remeasure = (pane) => { pane.viewH = 0; scheduleRender(pane); };
onResizeRedraw(() => panes.forEach(remeasure));

function scheduleRender(pane) {
  renderQueue.add(pane);
  if (renderScheduled) return;
  renderScheduled = true;
  requestAnimationFrame(() => {
    renderScheduled = false;
    const q = [...renderQueue];
    renderQueue.clear();
    for (const p of q) render(p);
  });
}

function setAutoscroll(pane, on) {
  // Pause-all (freeze.js, which calls freezeChanged) reaches panes already paused: their freeze
  // point and "N new" backlog stand.
  // A jump's pane was live before it, maybe; paused since, it stays so on the way back.
  if (!on && !pane.autoscroll) { if (pane.seek) pane.seek.stash.live = false; return; }
  // Resume-all and the end of a zoom reach panes already live, whose frozenId is an old pause's.
  if (on && pane.autoscroll) { freezeChanged(); return; }
  if (on) { leaveSeek(pane); pane.markId = null; }   // back to the pane's own rows, which the resume adds to
  pane.autoscroll = on;
  pane.pending = 0;
  pane.pill.textContent = on ? "live" : "paused";
  pane.pill.className = "pill " + (on ? "live" : "paused");
  if (on) {
    pane.frozenRows = null;
    pane.frozenAnchors = null;
    pane.jumpBtn.classList.remove("show");
    pane.historyGen += 1;      // a page still out was asked for by the paused view
    if (pane.scope) pane.scope.head = null;   // it read past the rows above the freeze uncounted
    pane.queue.length = 0;     // rows queued at the pause are above frozenId, so taken in below
    catchUp(pane, pane.frozenId);   // fold in whatever arrived while frozen, then snap to the latest
    fillPane(pane);
  } else {
    freezeAt(pane, drawnTop(pane));
    // Rows queued and not drawn yet are past the freeze: they are the first of its "N new".
    pane.queue.length = 0;
    watchRegex(() => { refillRegexBudget(pane); pane.pending = countPending(pane); });
    updateJump(pane);
    pane.jumpBtn.classList.add("show");
    syncHint(pane);
    fillAnchors(pane);
  }
  freezeChanged();   // as the other two surfaces do: this also ends the pause-all latch
}

// The pane freezes at line `id`; rebuild may not reach past it. Snapshot what the freeze covers:
// the shared buffer is a ring, so the rows behind frozenId eventually rotate out and a rebuild
// would find nothing left to show. Row objects are shared, so this is a list of references.
function freezeAt(pane, id) {
  pane.frozenId = id;
  pane.frozenRows = buffer.filter((row) => row.id > pane.clearId);
  pane.frozenAnchors = snapshotAnchors(pane.frozenRows);
}

// Where a pause freezes a pane: the newest row its filter has seen (fedId), drawn or filtered
// out, so a widened filter still shows what arrived before the pause. Rows still queued for the
// next flush, or not fed at all above the high-rate threshold (api.js), come after it and count
// as "N new"; freezing at state.maxId folded them into the paused view at the next rebuild.
function drawnTop(pane) {
  return pane.queue.length ? pane.queue[0].id - 1 : pane.fedId;
}

// The panes as one freeze surface. plots.js and digital.js register their own, so nothing
// here needs to know their internals - and the polarity is converted once, here, rather
// than at the fan-out where two of the three setters disagreed with the third.
registerSurface("panes", {
  isLive: () => panes.some((p) => p.autoscroll),
  setPaused: (paused) => panes.forEach((p) => setAutoscroll(p, !paused)),
});

function updateShared() {
  $("pauseAllBtn").textContent = pauseAllLabel();
}

onFreezeChanged(updateShared);

// Recompute a pane's line set from the shared buffer (its filter changed). Preserves the
// pane's live/paused state - re-filtering never resumes a paused pane.
//
// A paused pane is frozen at the rows it held when it was paused (pane.frozenId), so
// re-filtering still applies while paused but the row set can never grow. Without that bound
// a filter change folded in everything that had arrived since, i.e. the pane un-paused itself
// while the pill still read "paused". (The end of a runBackfill and the high-rate release do not
// come here: they call `refresh`, which leaves a paused pane's rows alone.)
// plots.js snapshots into chart.frozen for the same reason.
// A frozen pane's "N new" backlog, re-derived from the shared buffer instead of trusted as a
// running total. Two things put that total wrong, and both end in a rebuild:
//  - a filter change: the increments were counted against the OLD filter, while everything
//    else about the pane is re-filtered here;
//  - the high-rate shed: the panes are not fed row by row above HIGH_RATE_ON (api.js), so
//    nothing is counted for them either, and the count stayed short for the rest of the session.
// The buffer is a ring, so a backlog past BUFFER_MAX reads as BUFFER_MAX; the pane could not
// have shown more than that on resume either, since resuming rebuilds from this same buffer.
function countPending(pane) {
  let n = 0;
  for (const row of buffer) {
    // A gap divider is not a line that arrived.
    if (row.id > pane.frozenId && row.id > pane.clearId && row.chan !== "gap" && matches(pane, row)) n += 1;
  }
  return n;
}

function rebuild(pane) { watchRegex(() => select(pane)); }

function select(pane) {
  // Showing a jump, the rows are the capture's around one line, so a filter change asks again there.
  pane.regexDropped = false;
  if (pane.seek) { loadSeek(pane); return; }
  const top = pane.autoscroll ? Infinity : pane.frozenId;
  // A frozen pane re-filters its own snapshot: the shared buffer has moved on past the freeze.
  const src = pane.autoscroll ? buffer : (pane.frozenRows || buffer);
  refillRegexBudget(pane);
  const hadRegex = pane.regex !== null;
  const pick = () =>
    src.filter((row) => row.id > pane.clearId && row.id <= top && matches(pane, row));
  pane.rows = pick();
  pane.fedId = state.maxId;   // as a feed does; only a pause from live reads it (drawnTop)
  resetHistory(pane);   // the rows re-derive from the buffer; the capture pages are gone with them
  // The budget dropped the pattern part-way through the pass above, leaving a half-filtered
  // set; re-derive once (now pattern-free, so cheap) to match what the input box says.
  if (hadRegex && pane.regex === null) pane.rows = pick();
  pane.regexDropped = false;
  if (pane.rows.length > VIEW_MAX) pane.rows.splice(0, pane.rows.length - VIEW_MAX);
  notePorts(pane, pane.rows);
  // The backlog is now folded into rows, so reset the "N new" counter and drop anything still
  // queued: those rows are already in the shared buffer, so the next flush would append them twice.
  if (pane.autoscroll) pane.pending = 0;
  else pane.pending = countPending(pane);   // a frozen pane's backlog stands, but is re-derived
  pane.queue.length = 0;
  // Changing the row set resizes the scroll content, so the browser may clamp scrollTop and
  // fire a scroll event; mark it ours so the handler does not auto-resume a paused pane
  // (render drops the mark again when nothing moved).
  pane.selfScroll = true;
  updateJump(pane);
  render(pane);
}

// A rebuild, and then a page of the pane's own from the capture where the shared buffer left it
// short: the buffer holds the newest lines of everything, so a pane that hides the data lines of
// a busy board, or shows one quiet port, found only a few of its own there.
function refill(pane) {
  rebuild(pane);
  return fillPane(pane);
}

async function fillPane(pane) {
  if (!pane.autoscroll || pane.historyBusy || !filters(pane)) return;   // paused: the footer offers it
  if (pane.rows.length >= HISTORY_PAGE) return;
  const idTo = historyIdTo(pane, buffer);
  if (idTo === null) return;
  pane.historyBusy = true;
  const gen = pane.historyGen;
  try {
    await loadHistoryPage(pane, idTo, { background: true });
  } finally {
    pane.historyBusy = false;
    syncHint(pane);
  }
  // The filter changed while the page was out, so it was dropped, and that rebuild's own fill
  // found this one busy.
  if (pane.historyGen !== gen && panes.includes(pane)) return fillPane(pane);
}

// Whether the pane leaves out anything at all: one that shows everything has the buffer.
function filters(pane) {
  return pane.port !== "all" || pane.channels.size < ALL_CHANS.length || !pane.data || !!pane.regex;
}

// Add to a live pane the rows the page took in after `from`. Used where rows reached the buffer but
// not the pane (the high-rate guard, a backfill, a pause) and its filter did not change: a rebuild
// would cut it down to what the shared buffer still holds, and with data lines filling that, most of
// the pane's text is older. Once the buffer no longer reaches back to `from`, adding would leave a
// hole, so the pane starts over from the buffer and a page of its own. A pattern gets no page here:
// one that matches nothing reads the whole capture, and a flood would ask again every second.
function catchUp(pane, from = pane.fedId) { watchRegex(() => takeIn(pane, from)); }

function takeIn(pane, from) {
  if (!buffer.length || buffer[0].id > from || pane.regexDropped) {
    if (pane.regex) rebuild(pane); else refill(pane);
    for (let i = pane.rows.length; i > 0 && pane.rows[i - 1].id > from; i--) pane.taken += 1;
    return;
  }
  refillRegexBudget(pane);
  const hadRegex = pane.regex !== null;
  let i = buffer.length;
  while (i > 0 && buffer[i - 1].id > from) i--;
  const fresh = buffer.slice(i).filter((row) => row.id > pane.clearId && matches(pane, row));
  if (hadRegex && pane.regex === null) { rebuild(pane); return; }   // dropped part-way: unfiltered now
  pane.fedId = state.maxId;
  pane.taken += fresh.length;
  for (const row of fresh) pane.queue.push(row);
  drain(pane);
}

// Bring a pane up to date after a backfill or a flood, neither of which feeds it row by row. A
// paused one keeps its rows, less any a clear now covers, and only its "N new" is counted again.
// `since`: the newest id the page held before those rows.
function refresh(pane, since = Infinity) {
  if (!pane.seek && pane.rows.length && pane.rows[0].id <= pane.clearId) {
    pane.rows = pane.rows.filter((r) => r.id > pane.clearId);
    pane.selfScroll = true;   // as in rebuild
  }
  if (pane.autoscroll) { catchUp(pane, Math.min(since, pane.fedId)); return fillPane(pane); }
  pane.fedId = state.maxId;
  pane.queue.length = 0;
  refillRegexBudget(pane);
  watchRegex(() => { pane.pending = countPending(pane); });
  updateJump(pane);
  render(pane);
}

// A throttled flush drains each pane's queue. Live panes append the new lines and re-render
// their (bounded) visible window. Paused panes are frozen: the view and scrollbar stay put,
// the lines are only counted for the "N new" jump button (they remain in the shared buffer,
// so resuming rebuilds the full set), and no DOM work happens at all while paused.
let flushTimer = null;
let flushMs = FLUSH_MS;
// The rate of the busiest pane's own lines (api.js tickRate, once a second) picks the flush interval.
function setLineRate(rate) { flushMs = rate >= BUSY_RATE ? FLUSH_BUSY_MS : FLUSH_MS; }
function scheduleFlush() {
  if (flushTimer) return;
  flushTimer = setTimeout(flush, flushMs);
}
function flush() {
  flushTimer = null;
  if (document.hidden) return;   // see the visibilitychange handler in initTerminal
  for (const pane of panes) {
    // The pattern was dropped on a live row, a history page or a highlight: the rows it hid are
    // still missing from a pane whose box now says "unfiltered".
    if (pane.regexDropped) { refill(pane); continue; }
    if (!pane.autoscroll) {
      // Frozen: the view is untouched and `pending` was already counted up as the rows
      // arrived (routeLiveRow), so there is nothing here but the jump button to refresh.
      if (!pane.pendingDirty) continue;
      pane.pendingDirty = false;
      pane.queue.length = 0;   // a pane paused mid-flight can still hold live-path rows
      updateJump(pane);
      continue;
    }
    if (pane.queue.length) drain(pane);
  }
}

// Append a live pane's queued rows, trim it to VIEW_MAX and draw.
function drain(pane) {
  for (const r of pane.queue) pane.rows.push(r);
  notePorts(pane, pane.queue);
  pane.queue.length = 0;
  if (pane.rows.length > VIEW_MAX) {
    const cut = pane.rows.length - VIEW_MAX;
    pane.rows.splice(0, cut);
    // The rendered window names the same rows at their new indices, so the append path
    // below still applies; left alone, every flush at VIEW_MAX rebuilt the whole window.
    pane.winFirst -= cut; pane.winLast -= cut;
    // A page a fill loaded ended below the rows just dropped: the next one starts from the
    // oldest row left, and there is something older to load again.
    pane.historyNext = null; pane.historyDone = false; pane.historySpent = false;
    pane.historyLoaded = Math.max(0, pane.historyLoaded - cut);   // they were the first to go
  }
  render(pane, true);   // append-only where the window merely slid forward
}

// Cap the pattern length (mirrors the daemon's MAX_MATCH_LEN) so a pathological pattern can
// not be constructed, and flag an invalid/too-long pattern visibly (red .invalid box + a
// tooltip) instead of silently dropping to an unfiltered view.
const MAX_MATCH_LEN = 200;

// The length cap is only half of what the daemon does with this grammar: it also passes
// `timeout=` to `regex`, because length bounds nothing that matters - "(a+)+$" is 6
// characters and took 36 s against one 29-character line here, per keystroke, in the very box
// that would undo it. JavaScript has no regex timeout, so budget the wall clock around the
// matching instead: past the budget the pattern is dropped, the box turns red and says so
// (the view below it is unfiltered, and must never read as filtered), and that source is
// never run again. One bounded hiccup instead of an unrecoverable freeze.
const REGEX_TITLE = "Regex filter (JavaScript syntax, case-sensitive; press / outside a text box "
  + "to get here), e.g. ERR|WARN, or with DATA on ^!can \\S+ \\S+ 321 ";
const SLOW_MSG = `pattern dropped: it spent over ${REGEX_BUDGET_MS} ms matching (catastrophic `
  + "backtracking). The lines below are UNFILTERED - edit the pattern to filter again.";

// One filtering episode's budget: a whole rebuild is one episode, and so is a single live row
// (api.js), so an ordinary pattern's per-row cost can never accumulate into a false drop.
function refillRegexBudget(pane) { pane.regexBudget = REGEX_BUDGET_MS; }

// The red border is not announced, so the refusal is also aria-invalid, with the reason in the
// title (the box's description); a valid or empty box drops both.
function markInvalid(pane, why) {
  pane.matchInput.classList.add("invalid");
  pane.matchInput.setAttribute("aria-invalid", "true");
  pane.matchInput.title = why;
}

function markValid(pane) {
  pane.matchInput.classList.remove("invalid");
  pane.matchInput.removeAttribute("aria-invalid");
  pane.matchInput.title = REGEX_TITLE;
}

function regexTest(pane, text) {
  const t0 = performance.now();
  const ok = pane.regex.test(text);
  spendRegex(pane, performance.now() - t0);
  return ok;
}

// The match itself (for buildLine's <mark>), on the same budget.
function regexExec(pane, text) {
  const t0 = performance.now();
  const m = pane.regex.exec(text);
  spendRegex(pane, performance.now() - t0);
  return m;
}

// The time every pane's pattern has taken since the last call (api.js tickRate).
let regexMs = 0;
function takeRegexMs() { const ms = regexMs; regexMs = 0; return ms; }

function spendRegex(pane, ms) {
  regexMs += ms;
  pane.regexBudget -= ms;
  if (pane.regexBudget < 0) {
    pane.regexSlow = pane.regexSrc;   // remember it, so no later call re-runs this source
    pane.regex = null;
    pane.regexDropped = true;
    markInvalid(pane, SLOW_MSG);
    scheduleFlush();   // which selects the pane's rows again
  }
}

// The budget is read between matches, and one match can run for minutes: the page hangs in it, and
// with the pattern stored so did every later load. So the armed patterns are noted in storage while
// rows are matched, and a load that finds the note left behind by a hung page (older than
// HUNG_MS: another tab may be matching right now) treats those patterns as dropped. Each page has a
// note of its own, or another tab's would replace a hung one's and then remove it.
const REGEX_WATCH_PREFIX = "mcuscope.regexWatch.";
const REGEX_WATCH_KEY = REGEX_WATCH_PREFIX + Math.random().toString(36).slice(2);
const HUNG_MS = 2000;
let watching = false;

function watchRegex(fn) {
  const srcs = watching ? [] : panes.filter((p) => p.regex).map((p) => p.regexSrc);
  if (!srcs.length) return fn();
  watching = true;
  try { localStorage.setItem(REGEX_WATCH_KEY, JSON.stringify({ at: Date.now(), srcs })); } catch { /* private mode */ }
  try { return fn(); } finally {
    watching = false;
    try { localStorage.removeItem(REGEX_WATCH_KEY); } catch { /* private mode */ }
  }
}

function hungPatterns() {
  const srcs = [];
  let keys = [];
  try { keys = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i)); } catch { /* private mode */ }
  for (const key of keys) {
    if (!key.startsWith(REGEX_WATCH_PREFIX)) continue;
    try {
      const w = JSON.parse(localStorage.getItem(key));
      if (w && Date.now() - w.at < HUNG_MS) continue;
      localStorage.removeItem(key);
      if (w && Array.isArray(w.srcs)) srcs.push(...w.srcs);
    } catch { localStorage.removeItem(key); }
  }
  return srcs;
}

// ---- scroll-to-top history paging (pane.js historyIdTo / planHistoryPage) ------------
//
// The daemon pre-filters by port and channel, and by the pattern when one is armed: `regex`
// and JavaScript agree on every pattern applyRegex accepts (pane.js regexDialectIssue), and the
// rows are re-filtered here regardless (a refused pattern is retried without it). The rows join
// the pane only, never the shared buffer, and the scroll offset is moved by what was added so
// the rows in view stay put.
// Every path that replaces a pane's rows (clear, clear-all, rebuild and so resume, the capture
// reset in api.js) must come through here: the generation bump drops a page still in flight.
// It ends a jump too, whose own rows are gone with the rest.
function resetHistory(pane) {
  if (pane.seek) { const own = ownFilters(pane); pane.seek = null; applyFilters(pane, own); }
  pane.markId = null;
  resetPaging(pane);
}

function resetPaging(pane) {
  pane.historyDone = false; pane.historySpent = false; pane.historyLoaded = 0; pane.historyNext = null; pane.historyMiss = 0;
  pane.historyGen += 1;
  pane.scope = null;   // the footer's counts (scopeCounts) re-derive with the rows
  pane.rowPorts.clear();
}

// One top hit pulls pages until one lands rows (or the walk ends), up to HISTORY_HOPS: a
// page the pane's own filter empties prepends nothing, and with the offset still at the
// top no further scroll event would ever ask for the next one.
async function loadHistory(pane) {
  if (pane.historyBusy || (pane.seek && pane.seek.loading)) return;
  pane.historyBusy = true;
  try {
    for (let hop = 0; hop < HISTORY_HOPS; hop++) {
      pane.historyBusy = false;
      const idTo = historyIdTo(pane);
      pane.historyBusy = true;
      if (idTo === null || await loadHistoryPage(pane, idTo)) return;
    }
  } finally {
    pane.historyBusy = false;
    syncHint(pane);
  }
}

// The footer's button. A live pane pauses first: the pages join a frozen view, as a scroll up does.
function searchOlder(pane) {
  if (pane.autoscroll) setAutoscroll(pane, false);
  return loadHistory(pane);
}

// One page of the capture under the pane's filters: {served, truncated}. `bounds` are its /lines
// params. A pattern the daemon refuses is left to the filter here.
async function fetchPage(pane, bounds, opts) {
  const q = new URLSearchParams({ limit: String(HISTORY_PAGE) });
  for (const [k, v] of Object.entries(bounds)) q.set(k, String(v));
  paneFilterParams(pane, q);
  let body;
  try {
    body = await api("GET", "/lines?" + q.toString(), undefined, undefined, opts);
  } catch (e) {
    if (!q.has("match")) throw e;
    q.delete("match");
    body = await api("GET", "/lines?" + q.toString(), undefined, undefined, opts);
  }
  return { served: ((body && body.lines) || []).filter((r) => r && typeof r.id === "number"),
           truncated: !!(body && body.truncated) };
}

// The page's own ticks, as anchors for the tick estimate of the lines around them.
function notePageAnchors(pane, served) {
  for (const r of served) {
    const t = noteRowTick(r);
    // A paused pane reads its snapshot (anchorsFor), so the page's anchors go there too,
    // uncapped: the snapshot is bounded by what the walk loads (HISTORY_MAX), not a ring.
    const f = pane.frozenAnchors;
    if (t !== null && f) noteTickAnchor(f.map, r.port || "-", r.id, r.ts, t, Infinity);
  }
}

// A filtered page, above all one without the data lines, often holds no tick at all: on most boards
// only those carry one, and its estimates would all read "~-". Look one up in the capture just before
// each stretch of lines that has none within PROBE_GAP_S (or just after, for the lines that follow it,
// where the board had sent none yet). A sys row starts a new stretch: it can tell of a reset.
const PROBE_GAP_S = 5;
const PROBES_AT_ONCE = 20;
const PROBE_MISSES = 40;   // in a row, after which a port is taken to send no ticks
const PROBE_LINES = 500;   // how far back each looks: a tick further off is a poor estimate
async function fillAnchors(pane) {
  const f = pane.frozenAnchors;
  if (state.timeMode !== "tick" || pane.autoscroll || !filters(pane) || !f || f.gen !== state.captureGen) return;
  const asked = f.asked || (f.asked = new Set());
  const from = new Map();   // port -> host time its lines have a near enough tick from
  const want = [];
  for (const r of pane.rows) {
    if (!r.port || r.chan === "gap") continue;
    if (r.chan === "sys") { from.set(r.port, null); continue; }
    if (lineTick(r) !== null || asked.has(r.id)) { from.set(r.port, r.ts); continue; }
    const last = from.get(r.port);   // null just after a sys row
    if (last != null && Math.abs(r.ts - last) < PROBE_GAP_S) continue;
    from.set(r.port, r.ts);
    if (last === null || !tickNear(f.map, r, PROBE_GAP_S)) want.push(r);
  }
  for (const r of want) asked.add(r.id);
  const misses = new Map();
  for (let i = 0; i < want.length; i += PROBES_AT_ONCE) {
    const batch = want.slice(i, i + PROBES_AT_ONCE).filter((r) => !(misses.get(r.port) >= PROBE_MISSES));
    const got = await Promise.all(batch.map(tickLineNear));
    if (pane.frozenAnchors !== f || state.timeMode !== "tick") return;
    batch.forEach((r, k) => misses.set(r.port, got[k] ? 0 : (misses.get(r.port) || 0) + 1));
    const found = got.filter(Boolean);
    if (!found.length) continue;
    notePageAnchors(pane, found);
    render(pane);
  }
}

// The line with a tick nearest before `r` on its port, else the first after it, or null.
async function tickLineNear(r) {
  const look = async (order, since, to) => {
    const q = new URLSearchParams({ port: r.port, chan: "event", match: "^!((p|ps|can[1-9]?) |m +@[0-9])", limit: "1",
                                    order, since_id: String(Math.max(0, since)), id_to: String(to) });
    q.append("chan", "marker");
    return (await api("GET", "/lines?" + q.toString(), undefined, undefined, { background: true })).lines[0];
  };
  try { return await look("desc", r.id - PROBE_LINES, r.id) || await look("asc", r.id, r.id + PROBE_LINES); }
  catch { return null; }   // it goes on reading "~-"
}

// Fetch and prepend one page below `idTo`; true once rows landed or the walk is over.
// `opts` goes to api(): a page nobody asked for must not open the token prompt.
async function loadHistoryPage(pane, idTo, opts) {
  const gen = pane.historyGen;
  try {
    const floor = historyFloor(pane);   // never what was cleared
    const { served, truncated } = await fetchPage(pane, { order: "desc", id_to: idTo, ...(floor > 0 && { since_id: floor }) }, opts);
    // The page was asked for rows this pane no longer holds: writing any of it would graft
    // them onto whatever replaced them. The walk ends; the next top hit starts over.
    if (pane.historyGen !== gen) return true;
    notePageAnchors(pane, served);
    refillRegexBudget(pane);   // one page is one filtering episode
    const lines = watchRegex(() => served.filter((r) => matches(pane, r)));
    let oldestServedId = null;
    for (const r of served) if (oldestServedId === null || r.id < oldestServedId) oldestServedId = r.id;
    const step = planHistoryPage({ lines, truncated, served: served.length,
                                   loaded: pane.historyLoaded, oldestServedId, floor });
    pane.historyDone = step.done;
    pane.historySpent = step.spent;
    pane.historyNext = step.nextIdTo;
    pane.historyMiss = lines.length ? 0 : pane.historyMiss + served.length;
    // The page reaches from the oldest line down to oldestServedId, so a divider ahead of that
    // line would now sit between contiguous rows: what is left of its hole moves ahead of the
    // page, and the whole of it goes once the walk ends (nothing older, or planHistoryPage's
    // own divider counts everything below).
    let lead = 0;
    while (lead < pane.rows.length && pane.rows[lead].chan === "gap") lead++;
    if (!step.rows.length && !lead) return step.done;
    const ts = step.rows.length ? step.rows[0].ts : pane.rows[0].ts;
    const gaps = step.done ? [] : pane.rows.slice(0, lead)
      .map((g) => narrowGap(g, oldestServedId, floor, ts)).filter(Boolean);
    pane.historyLoaded += lines.length;
    pane.rows.splice(0, lead, ...gaps, ...step.rows);
    notePorts(pane, step.rows);
    // Two renders: the first grows the scroll extent by the rows added, the second re-derives
    // the window for the moved offset (the browser clamps a scrollTop past the extent).
    render(pane);
    pane.selfScroll = true;
    pane.scrollEl.scrollTop += (gaps.length + step.rows.length - lead) * LINE_H;
    render(pane);
    fillAnchors(pane);
    return !!step.rows.length || step.done;
  } catch (e) {
    // A page nobody asked for (fillPane): a pane kept on a port that is gone failed at every load.
    if (!(opts && opts.background)) hooks.reportError("history failed: " + e.message);
    return true;   // the next attempt is the user's next top hit, not a retry loop
  }
}

// ---- jumps: show around a line, go to a time (pane.js planNewerPage / parseMoment) -----
//
// `pane.seek` while the pane shows the capture around one line instead of its own rows:
//   id / ts   where: a line, or a host time until loadSeek has found its line
//   own       {channels, regex} "show around this" took off, or null; put back on leaving
//   stash     the pane's own view (stashView), which `back` and a resume return to
//   loading   the pages either side are out; newer* page down as pane.history* page up
// The pane stays frozen where it was paused: a jump reads the capture up to there and no further,
// so its export bound and its "N new" count hold.

// Take a pane to `at` ({id} or {ts}), pausing it. `around` also turns its regex and channel
// filters off, to show the line's neighbours. Resolves to the row landed on, or null.
async function seekPane(pane, at, around = false) {
  const live = pane.autoscroll;
  if (live) setAutoscroll(pane, false);
  if (!pane.seek) pane.seek = { own: null, stash: stashView(pane, live) };
  freezeUpTo(pane, at);
  if (around) {
    const { channels, regex } = ownFilters(pane);
    pane.seek.own = { channels, data: pane.data, regex };
    applyFilters(pane, { channels: new Set(ALL_CHANS), data: pane.data, regex: "" });
  }
  pane.seek.id = at.id ?? null;
  pane.seek.ts = at.ts ?? null;
  persistState();
  return loadSeek(pane);
}

// A jump past the pane's freeze moves the freeze up to now, or the pane could not show it. The
// pane's own rows get the lines between when it leaves the jump (leaveSeek).
function freezeUpTo(pane, at) {
  const from = pane.frozenId;
  if (state.maxId <= from) return;
  if (at.id != null) { if (at.id <= from) return; }
  else {
    const last = (pane.frozenRows || []).findLast((r) => r.id <= from);
    const next = last ? null : buffer.find((r) => r.id > from);   // cleared up to the freeze
    if (last ? at.ts <= last.ts : next && at.ts < next.ts) return;
  }
  const old = pane.frozenAnchors;
  freezeAt(pane, state.maxId);
  // The history pages' anchors are only in the old snapshot, and their rows still need them.
  if (old && old.gen === pane.frozenAnchors.gen) {
    for (const [port, list] of old.map) {
      for (const a of list) noteTickAnchor(pane.frozenAnchors.map, port, a.id, a.ts, a.tick, Infinity);
    }
  }
  pane.fedId = state.maxId;
  pane.queue.length = 0;
  pane.pending = 0;
  updateJump(pane);
}

const PAGING = ["historyDone", "historySpent", "historyLoaded", "historyNext", "historyMiss", "markId"];

function stashView(pane, live) {
  const { port, channels, data, regexSrc } = pane;
  // Rows a typed pattern has not reached yet (its debounce) are not that pattern's: leaving rebuilds.
  return { live, rows: pane.regexTimer ? null : pane.rows, upTo: pane.frozenId,
           top: pane.scrollEl.scrollTop, filter: filterKey(pane),
           filters: { port, channels: new Set(channels), data, regex: regexSrc },
           paging: Object.fromEntries(PAGING.map((k) => [k, pane[k]])) };
}

const filterKey = ({ port, channels, data, regexSrc }) => JSON.stringify([port, [...channels].sort(), data, regexSrc]);

// The filters the pane goes back to when it leaves a jump: what "show around this" took off, unless
// the user has set that filter since. They are what is stored, and what a copy of the pane gets.
function ownFilters(pane) {
  const own = pane.seek && pane.seek.own;
  let { channels, data, regexSrc: regex } = pane;
  if (own && channels.size === ALL_CHANS.length) {
    channels = own.channels;
    if (data && !own.data) channels = new Set([...channels, "event"]);   // DATA ticked since, which needs it
  }
  if (own && !regex) regex = own.regex;
  return { channels: new Set(channels), data: data && channels.has("event"), regex };
}

function stopRegexTimer(pane) { clearTimeout(pane.regexTimer); pane.regexTimer = null; }

function applyFilters(pane, { channels, data, regex }) {
  pane.channels = channels;
  pane.data = data;
  syncChips(pane);
  pane.matchInput.value = regex;
  applyRegex(pane, regex);
  stopRegexTimer(pane);   // as setPaneRegex
}

// Put the pane's own rows back, under `own`: the filters to go on with. The caller renders.
function leaveSeek(pane, own = ownFilters(pane)) {
  if (!pane.seek) return;
  const { stash } = pane.seek;
  pane.seek = null;
  pane.markId = null;
  applyFilters(pane, own);
  // What a jump past the freeze (freezeUpTo) put between the stashed rows and the freeze now.
  const between = pane.frozenId > stash.upTo ? pane.frozenRows.filter((r) => r.id > stash.upTo) : [];
  const hole = pane.frozenId > stash.upTo && !(pane.frozenRows.length
    && pane.frozenRows[0].id <= Math.max(stash.upTo, pane.clearId) + 1);
  if (!stash.rows || hole || stash.filter !== filterKey(pane)) { rebuild(pane); return; }
  resetPaging(pane);   // a page still out belongs to the jump
  Object.assign(pane, stash.paging);
  refillRegexBudget(pane);
  pane.rows = stash.rows.concat(between.filter((r) => matches(pane, r))).filter((r) => r.id > pane.clearId);
  notePorts(pane, pane.rows);
  pane.pending = countPending(pane);   // counted under the jump's filters until now
  updateJump(pane);
}

// The footer's back button: the view the jump replaced, filters and all, live again if it was.
function seekBack(pane) {
  if (!pane.seek) return;
  const { port } = pane.seek.stash.filters;
  if (pane.port !== port) setPanePort(pane, port);
  returnFrom(pane, pane.seek.stash.filters);
}

function returnFrom(pane, filters) {
  const { live, top } = pane.seek.stash;
  leaveSeek(pane, filters);
  if (live) setAutoscroll(pane, true); else scrollPane(pane, top);
}

// Two renders, as loadHistoryPage: the first sets the scroll extent, the second draws the window
// at the new offset.
function scrollPane(pane, top) {
  render(pane);
  pane.selfScroll = true;
  pane.scrollEl.scrollTop = Math.max(0, top);
  render(pane);
}

// Highlight the row at `index` and bring it to the middle of the pane.
function markRow(pane, index) {
  pane.markId = pane.rows[index].id;
  const viewH = pane.viewH || pane.scrollEl.clientHeight || 300;
  scrollPane(pane, Math.round((index + 0.5) * LINE_H - viewH / 2));
}

// Load the pages either side of the jump's line under the pane's filters, and land on it, or on
// the first line after it that they let through. The rows shown stay until the new ones are here.
async function loadSeek(pane) {
  const s = pane.seek;
  resetPaging(pane);
  Object.assign(s, { loading: true, newerBusy: false, newerNext: null, newerSpent: false, newerLoaded: 0, newerMiss: 0 });
  const gen = pane.historyGen, hadRegex = pane.regex !== null;
  pane.pending = countPending(pane);
  updateJump(pane);
  syncHint(pane);
  try {
    if (s.id === null) {
      // since_ts is exclusive; a time after the last line lands on that one.
      const q = new URLSearchParams({ since_ts: String(s.ts - 1e-6), id_to: String(pane.frozenId), order: "asc", limit: "1" });
      const body = await api("GET", "/lines?" + q.toString());
      if (pane.historyGen !== gen) return null;
      const first = body && body.lines && body.lines[0];
      s.id = first ? first.id : pane.frozenId + 1;
    }
    const [older, newer] = await Promise.all([
      fetchPage(pane, { order: "desc", id_to: Math.min(s.id - 1, pane.frozenId) }),
      fetchPage(pane, { order: "asc", since_id: s.id - 1, id_to: pane.frozenId }),
    ]);
    if (pane.historyGen !== gen) return null;
    notePageAnchors(pane, older.served);
    notePageAnchors(pane, newer.served);
    refillRegexBudget(pane);
    const above = older.served.filter((r) => matches(pane, r));
    let below = newer.served.filter((r) => matches(pane, r));
    takeNewer(pane, newer, below);
    // Pages the filter empties, as in loadNewer: the first line after it can be further down.
    for (let hop = 1; hop < HISTORY_HOPS && !below.length && s.newerNext !== null; hop++) {
      const page = await fetchPage(pane, { order: "asc", since_id: s.newerNext, id_to: pane.frozenId });
      if (pane.historyGen !== gen) return null;
      notePageAnchors(pane, page.served);
      below = page.served.filter((r) => matches(pane, r));
      takeNewer(pane, page, below);
    }
    if (hadRegex && pane.regex === null) return loadSeek(pane);   // dropped part-way: unfiltered now
    s.loading = false;
    const up = planHistoryPage({ lines: above, truncated: older.truncated, served: older.served.length,
                                 loaded: 0, oldestServedId: older.served.length ? older.served.at(-1).id : null });
    pane.historyDone = up.done;
    pane.historyNext = up.nextIdTo;
    pane.historyLoaded = above.length;
    pane.rows = [...up.rows, ...below];
    notePorts(pane, pane.rows);
    if (!pane.rows.length) { pane.markId = null; render(pane); return null; }
    const at = Math.min(up.rows.length, pane.rows.length - 1);
    markRow(pane, at);
    fillAnchors(pane);
    return pane.rows[at];
  } catch (e) {
    if (pane.historyGen !== gen) return null;
    returnFrom(pane);
    persistState();
    hooks.reportError("jump failed: " + e.message);
    return null;
  }
}

// Note what a page down came to; `kept` are its rows the pane's filter lets through.
function takeNewer(pane, { served, truncated }, kept) {
  const s = pane.seek;
  const step = planNewerPage({ lines: kept, truncated, served: served.length, loaded: s.newerLoaded,
                               newestServedId: served.length ? served.at(-1).id : null });
  s.newerNext = step.nextSinceId;
  s.newerSpent = step.spent;
  s.newerLoaded += kept.length;
  s.newerMiss = kept.length ? 0 : s.newerMiss + served.length;
}

// The bottom of a jump: append the next page of the capture, as loadHistory prepends one at the top.
async function loadNewer(pane) {
  const s = pane.seek;
  if (!s || s.loading || s.newerBusy) return;
  const gen = pane.historyGen;
  try {
    for (let hop = 0; hop < HISTORY_HOPS && s.newerNext !== null; hop++) {
      s.newerBusy = true;
      syncHint(pane);
      const page = await fetchPage(pane, { order: "asc", since_id: s.newerNext, id_to: pane.frozenId });
      if (pane.historyGen !== gen) return;
      notePageAnchors(pane, page.served);
      refillRegexBudget(pane);
      const kept = page.served.filter((r) => matches(pane, r));
      takeNewer(pane, page, kept);
      if (!kept.length) continue;
      pane.rows = pane.rows.concat(kept);
      notePorts(pane, kept);
      fillAnchors(pane);
      break;
    }
  } catch (e) {
    if (pane.historyGen === gen) hooks.reportError("history failed: " + e.message);
  } finally {
    if (pane.historyGen === gen) { s.newerBusy = false; render(pane); }
  }
}

// The toolbar's "go to" box: every pane at one moment, each under its own filters.
async function goTo(input) {
  const typed = input.value;
  const at = parseMoment(typed, Date.now() / 1000);
  input.classList.toggle("invalid", !at);
  if (!at) { input.setAttribute("aria-invalid", "true"); return; }
  input.removeAttribute("aria-invalid");
  const landed = (await Promise.all(panes.map((p) => {
    // "Show around" took these off for its own line, and the jump to it is over.
    if (p.seek && p.seek.own) { applyFilters(p, ownFilters(p)); p.seek.own = null; }
    return seekPane(p, { ...at });
  }))).find(Boolean);
  // The date and time landed on, since a pane shows no date and the nearest line can be days off.
  if (landed && input.value === typed) input.value = momentText(landed.ts);
}

// A click on a chart or a lane at host time `ts`: every paused pane to its line nearest there, from
// the rows it has or, where they do not reach, from the capture. A live pane follows its tail.
function showMoment(ts) {
  return Promise.all(panes.filter((p) => !p.autoscroll).map((pane) => {
    // A jump still loading replaces these rows when it lands, and a new one takes its place.
    const at = pane.seek && pane.seek.loading ? -1 : nearestRow(pane, ts, state.maxId);
    if (at < 0) return seekPane(pane, { ts });
    markRow(pane, at);
    return pane.rows[at];
  }));
}

// "Show around this" is one button per pane, put into the line under the pointer, so that it stays
// with that line when the rows move. Only a pane whose regex or channels leave lines out has
// anything around a line to show.
function offerAround(pane, target) {
  const btn = pane.aroundBtn, ln = target && target.closest ? target.closest(".ln") : null;
  if (!ln || !ln.__row || ln.__row.chan === "gap" || !(pane.regex || pane.channels.size < ALL_CHANS.length)) {
    btn.remove();
  } else if (btn.parentNode !== ln) ln.appendChild(btn);
}

// The pane's port, channel and regex filters as /lines and /lines/export take them, for the
// history pages and the export alike (REVIEW class 54). One `chan` per channel (SPEC 3.4 "chan
// may repeat"; comma-joined is a 422). Gated on the compiled pattern: one the pane dropped
// (invalid, too long, too slow) filters nothing on screen, so it filters nothing here.
function paneFilterParams(pane, q) {
  if (pane.port !== "all") q.set("port", pane.port);
  if (pane.channels.size < ALL_CHANS.length) for (const ch of pane.channels) q.append("chan", ch);
  if (hidesData(pane)) q.set("data", "0");
  if (pane.regex) q.set("match", pane.regexSrc);
}

// Whether DATA leaves anything out: with the event channel off there is nothing for it to hide.
function hidesData(pane) { return !pane.data && pane.channels.has("event"); }

function applyRegex(pane, src) {
  pane.regexSrc = src;
  if (!src) { pane.regex = null; markValid(pane); return; }
  if ([...src].length > MAX_MATCH_LEN) {   // code points, as the daemon's len() counts
    pane.regex = null;
    markInvalid(pane, `pattern too long (max ${MAX_MATCH_LEN} chars)`);
    return;
  }
  if (src === pane.regexSlow) { pane.regex = null; markInvalid(pane, SLOW_MSG); return; }
  const differs = regexDialectIssue(src);
  if (differs) {
    pane.regex = null;
    markInvalid(pane, `${differs} is read differently by the export filter (the daemon's Python `
      + "regex), so it is not allowed here");
    return;
  }
  try {
    // `.` matches a CR as the daemon's does, and \s is the daemon's ASCII set (pane.js).
    pane.regex = new RegExp(asciiSpaces(src), "s");
    refillRegexBudget(pane);
    markValid(pane);
  } catch (e) {
    pane.regex = null;
    markInvalid(pane, "invalid pattern: " + e.message);
  }
}

// What the pane's filters leave out of its export, for the dialog, or "" when they leave nothing.
function filterNote(pane) {
  const parts = [];
  if (pane.port !== "all") parts.push("port " + userText(pane.port));
  if (pane.channels.size < ALL_CHANS.length) {
    const on = ALL_CHANS.filter((ch) => pane.channels.has(ch)).map((ch) => TAG[ch]);
    parts.push(on.length ? "channels " + on.join(" ") : "no channel");
  }
  if (hidesData(pane)) parts.push("no plot or CAN data lines (tick data on the pane to include them)");
  if (pane.regex) parts.push("regex " + userText(pane.regexSrc));
  return parts.length ? "This pane's filter applies: " + parts.join(", ") : "";
}

// Export this pane's capture rows: the pane's own three filters become the /lines/export
// filters, so what downloads is what the pane selects, over whatever range is chosen.
// A paused pane's "shown window" is the time span of the rows it is holding, bounded at its
// freeze (pane.frozenId); a live or empty pane offers no shown window at all. Its oldest row's
// id bounds it too: a serial burst shares one timestamp, so the edge ts alone also selects that
// burst's earlier rows, which the pane cleared, trimmed or never held.
function exportPane(pane) {
  let fromTs = Infinity, toTs = -Infinity, firstId = Infinity;
  for (const r of pane.rows) {
    if (r.chan === "gap") continue;
    if (r.ts < fromTs) fromTs = r.ts;
    if (r.ts > toTs) toTs = r.ts;
    if (r.id < firstId) firstId = r.id;
  }
  const sinceId = Number.isFinite(firstId) ? firstId - 1 : null;
  // A jump can end short of the freeze, inside a burst that shares one timestamp.
  const lastId = pane.seek && pane.rows.length ? { idTo: pane.rows[pane.rows.length - 1].id } : {};
  openExportDialog({
    kind: "lines",
    note: filterNote(pane),
    watermark: pane.autoscroll ? null : pane.frozenId,
    shown: pane.autoscroll || !(toTs >= fromTs) ? null : { fromTs, toTs, sinceId, ...lastId },
    options: [
      { name: "format", type: "select", label: "Format", choices: ["text", "jsonl", "csv"],
        value: "text" },
    ],
    build: (p, v) => {
      paneFilterParams(pane, p);
      p.set("format", v.format);
      return "/lines/export?" + p.toString();
    },
  });
}

function populatePortSelect(pane) {
  const sel = pane.portSel;
  const cur = pane.port;
  const opts = ["all", ...state.knownAliases];
  if (cur !== "all" && !opts.includes(cur)) opts.push(cur);
  sel.textContent = "";
  for (const a of opts) {
    const o = document.createElement("option");
    o.value = a;
    o.textContent = a === "all" ? "all ports" : a;
    sel.appendChild(o);
  }
  sel.value = cur;
}

// Called on every /status poll (5 s). Rebuilding a <select>'s options closes it, so doing this
// unconditionally shut an open port dropdown under the user's cursor twice a minute; the alias
// set almost never changes, so compare first and only touch the DOM when it really did.
function setKnownPorts(aliases) {
  const prev = state.knownAliases;
  const same = aliases.length === prev.length && aliases.every((a, i) => a === prev[i]);
  state.knownAliases = aliases;
  if (same) return;
  panes.forEach(populatePortSelect);
  // The port tag column comes and goes with a second port (showsPortTag).
  if ((prev.length > 1) !== (aliases.length > 1)) panes.forEach((p) => render(p));
  populateCmdPort();
}

function updatePaneButtons() {
  const only = panes.length <= 1;
  panes.forEach((p) => { p.el.querySelector(".closepane").disabled = only; });
  $("addPaneBtn").disabled = panes.length >= MAX_PANES;
  $("paneCount").textContent = `${panes.length} / ${MAX_PANES}`;
}

function createPane(cfg) {
  const el = $("paneTpl").content.firstElementChild.cloneNode(true);
  const scrollEl = el.querySelector(".scrollback");
  const vlist = document.createElement("div");
  vlist.className = "vlist";
  scrollEl.appendChild(vlist);
  const pane = newPaneModel(cfg, {
    el,
    scrollEl,
    vlist,
    portSel: el.querySelector(".port-sel"),
    matchInput: el.querySelector(".match"),
    pill: el.querySelector(".pill"),
    jumpBtn: el.querySelector(".jump"),
    shownEl: el.querySelector(".shown"),
    dataEl: el.querySelector(".hidden-data"),
    hintEl: el.querySelector(".hint"),
    olderBtn: el.querySelector(".older"),
    newerBtn: el.querySelector(".newer"),
    backBtn: el.querySelector(".back"),
    aroundBtn: document.createElement("button"),
  });

  pane.dataEl.title = DATA_TITLE;
  el.querySelectorAll(".chk").forEach((chk) => {
    const ch = chk.dataset.ch;
    // .chk is a <button> so Enter/Space toggle it natively (keyboard-operable, SPEC 9.1 a11y).
    chk.addEventListener("click", () => {
      if (ch === "data") setPaneData(pane, !pane.data);
      else setPaneChannel(pane, ch, !pane.channels.has(ch));
      refill(pane); persistState();
    });
  });
  syncChips(pane);

  pane.matchInput.value = cfg.regex || "";
  if (cfg.slow) pane.regexSlow = cfg.regex;   // dropped before the page was loaded again
  applyRegex(pane, cfg.regex || "");
  pane.matchInput.addEventListener("input", () => {
    applyRegex(pane, pane.matchInput.value);   // validity feedback is immediate
    stopRegexTimer(pane);             // re-render is debounced
    pane.regexTimer = setTimeout(() => { pane.regexTimer = null; refill(pane); persistState(); }, REGEX_DEBOUNCE_MS);
  });
  el.querySelector(".match-clear").addEventListener("click", () => {
    if (!pane.matchInput.value) return;
    pane.matchInput.value = "";
    applyRegex(pane, "");
    stopRegexTimer(pane);
    refill(pane); persistState();
    pane.matchInput.focus();
  });

  el.querySelector(".clear").addEventListener("click", () => {
    // Emptying the pane collapses its content, so the browser clamps scrollTop to 0 and fires
    // a scroll event; selfScroll marks it as ours so the handler does not auto-resume a paused pane.
    pane.clearId = state.maxId; pane.clearGen += 1;
    pane.rows = []; pane.queue.length = 0; pane.pending = 0;
    resetHistory(pane);
    pane.selfScroll = true; render(pane); updateJump(pane);
    persistState();   // a clear ends a jump, which puts the pane's own filters back
  });
  el.querySelector(".exportpane").addEventListener("click", () => exportPane(pane));
  el.querySelector(".closepane").addEventListener("click", () => closePane(pane));

  pane.portSel.addEventListener("change", () => {
    pane.port = pane.portSel.value; refill(pane); persistState();
  });

  pane.scrollEl.addEventListener("scroll", () => {
    const sc = pane.scrollEl;
    pane.seenTop = sc.scrollTop;
    if (pane.selfScroll) {
      pane.selfScroll = false;
      // One event covers a frame: a user's scroll in the frame of our move comes in with it, and
      // left the window drawn for the offset we moved to, blank where the user is.
      if (pane.autoscroll || sc.scrollTop === pane.winTop) return;
      scheduleRender(pane);
      if (sc.scrollTop < LINE_H) loadHistory(pane);
      return;
    }
    const atBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < LINE_H;
    if (atBottom && pane.seek) { scheduleRender(pane); loadNewer(pane); }   // only the buttons leave a jump
    // Only a scroll reaches the bottom to resume: a pane that got taller (a bigger window, a strip
    // dismissed) is moved there by the browser, before it is measured again.
    else if (atBottom && !pane.autoscroll && (sc.clientHeight || 300) === pane.viewH) setAutoscroll(pane, true);
    else if (!atBottom && pane.autoscroll) { setAutoscroll(pane, false); scheduleRender(pane); }
    else if (!pane.autoscroll) scheduleRender(pane);   // re-virtualize the visible window
    // At the top of a paused pane: pull one older page from the capture.
    if (!pane.autoscroll && sc.scrollTop < LINE_H) loadHistory(pane);
  });

  // Double-click copies the whole line: a 255-byte line loses its tail off the right edge
  // (see buildLine), and the tooltip cannot be selected.
  pane.scrollEl.addEventListener("dblclick", (e) => {
    const ln = e.target && e.target.closest ? e.target.closest(".ln") : null;
    const clip = globalThis.navigator && globalThis.navigator.clipboard;
    if (!ln || !ln.__row || !clip || e.target === pane.aroundBtn) return;
    clip.writeText(withoutSgr(ln.__row.raw)).then(() => {
      ln.classList.add("copied");
      setTimeout(() => ln.classList.remove("copied"), 400);
    }, () => {});
  });

  pane.scrollEl.addEventListener("mousemove", (e) => { paneMouseMove(e); offerAround(pane, e.target); });
  pane.scrollEl.addEventListener("mouseleave", () => { paneMouseLeave(); pane.aroundBtn.remove(); });
  pane.aroundBtn.type = "button";
  pane.aroundBtn.className = "iconbtn around";
  pane.aroundBtn.setAttribute("aria-label", "show around");   // drawn by the stylesheet: text here would join a copy
  pane.aroundBtn.title = "Show the lines around this one, with the regex and channel filters off. The footer's back button returns here";
  pane.aroundBtn.addEventListener("click", () => {
    const ln = pane.aroundBtn.closest(".ln");
    if (!ln || !ln.__row) return;
    pane.scrollEl.focus();   // the button goes with the rows it is in
    seekPane(pane, { id: ln.__row.id }, true);
  });

  pane.olderBtn.addEventListener("click", () => searchOlder(pane));
  pane.newerBtn.addEventListener("click", () => loadNewer(pane));
  pane.backBtn.addEventListener("click", () => { seekBack(pane); persistState(); pane.scrollEl.focus(); });
  pane.pill.addEventListener("click", () => setAutoscroll(pane, !pane.autoscroll));
  pane.jumpBtn.addEventListener("click", () => setAutoscroll(pane, true));
  if (typeof ResizeObserver === "function") {
    pane.sizeObs = new ResizeObserver(() => remeasure(pane));
    pane.sizeObs.observe(pane.scrollEl);
  }

  return pane;
}

// A copy across the cells of a line, or across lines, gives each row as one line of `mcu lines`
// text (pane.js copyLine): the browser's own puts every cell on a line of its own. Rows the
// selection touches are copied whole, with the lines between that are scrolled out of the page.
// A selection inside one cell is the user's own few words, and one that
// reaches rows of two panes has no one order to copy them in: both stay the browser's.
// Listened for on the document: a drag released over a toolbar or footer still copies the rows, and
// the browser sends that copy to wherever the selection starts.
function copyRows(e) {
  if (e.target && /^(INPUT|TEXTAREA)$/.test(e.target.tagName)) return;
  const sel = document.getSelection && document.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount || !e.clipboardData) return;
  const range = sel.getRangeAt(0);
  const inside = range.commonAncestorContainer;
  const at = inside.closest ? inside : inside.parentElement;
  const ln = at && at.closest(".ln");
  if (ln && ln !== at) return;
  // A held row counts though the drag only touched it: the lines between two such are off the page.
  const picked = panes.map((p) => [p, [...p.heldEls.filter((el) => range.intersectsNode(el)),
                                       ...(p.domEls || []).filter((el) => selects(range, el))]])
    .filter(([, els]) => els.length);
  if (picked.length !== 1) return;
  const [pane, els] = picked[0];
  // Select-all, or anything else that runs right across the pane, is more than its rows.
  if (!pane.el.contains(range.startContainer) && !pane.el.contains(range.endContainer)) return;
  const text = pickedRows(pane, range, els)
    .map((r) => (r ? copyLine(r, pane.tagged) : "(any other lines selected here are no longer in the pane)") + "\n");
  if (!text.length) return;
  e.clipboardData.setData("text/plain", text.join(""));
  e.preventDefault();
}

// The pane's rows from the one the range starts in to the one it ends in; an end outside the rows
// stands for the first or last row drawn that it covers (`els`). An end trimmed from the pane since
// it was selected is still held in the page, so it is given too, with a null for the lines
// missing beside it.
function pickedRows(pane, range, els) {
  const at = (el) => pane.rows.indexOf(el.__row);
  const mine = (el) => el && pane.vlist.contains(el);
  const start = rowOf(range.startContainer), end = rowOf(range.endContainer);
  const gone = [...new Set([start, end])].filter((el) => mine(el) && at(el) < 0);
  const left = els.map(at).filter((i) => i >= 0);
  let from = mine(start) ? at(start) : Math.min(...left);
  if (from >= 0 && mine(start) && !selects(range, start)) from += 1;
  let to = mine(end) ? at(end) : Math.max(...left);
  if (to >= 0 && mine(end) && !selects(range, end)) to -= 1;
  const rows = to < 0 ? [] : pane.rows.slice(Math.max(from, 0), to + 1);
  if (!gone.length) return rows;
  // One line, whole: nothing is missing beside it.
  if (start === end) return [start.__row];
  // An end the range only touches is not copied itself, but the lines after it were selected.
  const held = (el) => (gone.includes(el) && selects(range, el) ? [el.__row] : []);
  return [...held(start), null, ...held(end), ...rows];
}

// Whether the range covers any of `el`'s text. intersectsNode alone also counts a row the drag
// only reached the edge of, as one that ends at the start of the next line does.
function selects(range, el) {
  if (!range.intersectsNode(el)) return false;
  const part = document.createRange();
  part.selectNodeContents(el);
  if (range.compareBoundaryPoints(Range.START_TO_START, part) > 0) part.setStart(range.startContainer, range.startOffset);
  if (range.compareBoundaryPoints(Range.END_TO_END, part) < 0) part.setEnd(range.endContainer, range.endOffset);
  return part.toString() !== "";
}

// Clear-all's point, which a pane added later starts from (addPane): a group clear governs the
// panes born after it too. `id` is keyed by capture (`gen`), since a reset restarts the ids below
// it; `n` counts clear-alls and is a new pane's clear token, so a backfill or staging area out
// across the click reads that pane as cleared (api.js clearTokens).
let clearAll = { id: 0, gen: 0, n: 0 };
const clearAllGen = () => clearAll.n;

function addPane(cfg) {
  if (panes.length >= MAX_PANES) return null;
  const pane = createPane(cfg || {});
  pane.clearGen = clearAll.n;
  if (clearAll.gen === state.captureGen) pane.clearId = clearAll.id;
  panes.push(pane);
  $("terminalArea").appendChild(pane.el);
  populatePortSelect(pane);
  refill(pane);
  // A pane added while the UI is frozen joins the freeze; otherwise the shared label has to be
  // recomputed anyway, since a new live pane makes "resume all" a lie.
  if (bornPaused()) setAutoscroll(pane, false);
  else updateShared();
  updatePaneButtons();
  persistState();
  return pane;
}

function closePane(pane) {
  if (panes.length <= 1) return;
  const i = panes.indexOf(pane);
  if (i < 0) return;
  panes.splice(i, 1);
  // Cancel the debounced regex rebuild, or a pane closed within the debounce window
  // fires rebuild() on a pane that is no longer in `panes` and whose element is detached.
  stopRegexTimer(pane);
  if (pane.sizeObs) pane.sizeObs.disconnect();
  pane.el.remove();
  showCanUnfilter(panes.some((p) => p.canFilter !== null));   // nothing left to restore: no button
  updateShared();   // closing the last live pane changes what the shared button should read
  updatePaneButtons();
  persistState();
}

// A pane's CAN id click with what it replaced, as stored and as copied to a new pane, or null.
function canStash(pane) {
  if (pane.canFilter === null) return null;
  return { pattern: pane.canFilter, port: pane.canFilterPort, prev: pane.canFilterPrev };
}

function setCanStash(pane, can) {
  pane.canFilter = can.pattern;
  pane.canFilterPort = can.port;
  pane.canFilterPrev = can.prev;
}

function persistState() {
  const st = {
    timeMode: state.timeMode,
    panes: panes.map((p) => {
      const { channels, data, regex } = ownFilters(p);   // a jump's own do not outlive it
      return { port: p.port, channels: [...channels], data, regex, can: canStash(p),
               slow: regex !== "" && regex === p.regexSlow };
    }),
  };
  try { localStorage.setItem("termState", JSON.stringify(st)); } catch { /* private mode */ }
}

function syncTimeSeg() {
  setRadios($("timeSeg"), (b) => b.dataset.time === state.timeMode);
  const lbl = $("plotXLabel");
  if (lbl) lbl.textContent = TIME_AXIS_LABELS[state.timeMode];
}

// One time base for everything: re-render the panes' timestamp column and repaint the plot
// x axis. The relative-time zero (state.anchorTs) is shared, so rel mode lines up across both.
function setTimeMode(mode) {
  state.timeMode = mode;
  syncTimeSeg();
  panes.forEach((p) => { render(p); fillAnchors(p); });
  // The shared drag-zoom (plots.js) is a range in the old mode's units, so it is dropped with
  // the mode; clearZoom repaints the charts and the lanes and leaves the freeze alone.
  for (const chart of charts.values()) chart.dirty = true;
  clearZoom();
  markDigitalDirty();
  persistState();
}

function loadState() {
  let st = null;
  try { st = JSON.parse(localStorage.getItem("termState")); } catch { /* ignore */ }
  if (st && TIME_MODES.includes(st.timeMode)) state.timeMode = st.timeMode;
  else if (st && st.rel === true) state.timeMode = "rel";   // migrate the old boolean
  let cfgs = st && Array.isArray(st.panes) ? st.panes.map(paneCfgFromStorage) : null;
  if (!cfgs || !cfgs.length) cfgs = [{ port: "all", channels: ALL_CHANS, regex: "" }];
  const hung = hungPatterns();
  for (const c of cfgs) {
    const pane = addPane(hung.includes(c.regex) ? { ...c, slow: true } : c);
    if (pane && c.can) { setCanStash(pane, c.can); showCanUnfilter(true); }
  }
  persistState();   // the stashes, which addPane's own save came too early for
  syncTimeSeg();
}

function initTerminal() {
  document.addEventListener("copy", copyRows);
  $("addPaneBtn").addEventListener("click", () => {
    const last = panes[panes.length - 1];
    const own = last && ownFilters(last);
    const pane = addPane(last ? { port: last.port, channels: [...own.channels], data: own.data, regex: own.regex } : {});
    // A clone of a pane a CAN id click filtered is one too, so unfilter restores both.
    if (pane && last && last.canFilter !== null) {
      setCanStash(pane, canStash(last));
      persistState();
    }
  });
  document.querySelectorAll("#timeSeg button").forEach((b) =>
    b.addEventListener("click", () => setTimeMode(b.dataset.time)));
  rovingRadios($("timeSeg"));
  $("pauseAllBtn").addEventListener("click", () => {
    // Freeze the whole UI at one instant, or thaw it. Target = pause if anything is live.
    pauseAll(anyLive());
  });
  $("clearAllBtn").addEventListener("click", () => {
    state.anchorTs = null; state.anchorTick = null;   // re-zero relative time and tick from here
    clearAll = { id: state.maxId, gen: state.captureGen, n: clearAll.n + 1 };
    // selfScroll: the empty-pane scrollTop clamp must not auto-resume a paused pane (see per-pane clear).
    panes.forEach((p) => {
      p.clearId = state.maxId; p.clearGen += 1;
      p.rows = []; p.queue.length = 0; p.pending = 0;
      resetHistory(p);
      p.selfScroll = true; render(p); updateJump(p);
    });
    clearAllCharts();     // destroy the analog charts (plots.js)
    clearAllDigital();    // clear + reset the digital panel (digital.js)
    updateShared();
    persistState();   // as a pane's own clear
  });
  const goBox = $("gotoTime");
  goBox.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); goTo(goBox); }
  });
  window.addEventListener("resize", () => {
    scheduleResizeRedraw();   // rAF-coalesced, as the divider drags are
  });
  // A hidden tab renders nothing: rows keep queueing (bounded by VIEW_MAX) and the flush
  // below folds them in once the tab is looked at again.
  document.addEventListener("visibilitychange", () => { if (!document.hidden) flush(); });
  loadState();
  updateShared();
}

// Point the last pane's filter at a pattern another panel built (can.js: "0x321 looks wrong,
// show me its raw frames"). The pane is scrolled into view because the panes column may be
// scrolled away from the row that was clicked.
//
// The pane's port, event channel and DATA chip follow the pattern: frames are data lines of one
// port, so on a pane showing another port, or hiding those, the pattern alone matched nothing.
//
// What it replaces is kept, and an empty pattern (unfilter) puts it back on every pane still
// showing what a click applied. A second click keeps the first stash, so unfilter goes back to
// the user's own filters; a pane whose box the user edited since is left as edited, and so is a
// port or an event channel changed since.
export function filterPaneTo(pattern, port = null) {
  if (!pattern) {
    for (const pane of panes) {
      if (pane.canFilter === null) continue;
      const restore = ownFilters(pane).regex === pane.canFilter;
      const prev = pane.canFilterPrev, clickedPort = pane.canFilterPort;
      pane.canFilter = null; pane.canFilterPort = null; pane.canFilterPrev = null;
      if (!restore) continue;
      leaveSeek(pane);
      if (clickedPort !== null && pane.port === clickedPort) setPanePort(pane, prev.port);
      if (!prev.data) setPaneData(pane, false);
      if (!prev.event) setPaneChannel(pane, "event", false);
      setPaneRegex(pane, prev.regex);
    }
    return;
  }
  const pane = panes[panes.length - 1];
  if (!pane) return;
  leaveSeek(pane);   // the click filters the pane's own view
  if (pane.canFilter === null || pane.regexSrc !== pane.canFilter) {
    pane.canFilterPrev = { regex: pane.regexSrc, port: pane.port, event: pane.channels.has("event"),
                           data: pane.data };
  }
  pane.canFilter = pattern;
  pane.canFilterPort = port;
  if (port !== null) setPanePort(pane, port);
  setPaneData(pane, true);   // and the event channel with it
  setPaneRegex(pane, pattern);
  if (pane.el.scrollIntoView) pane.el.scrollIntoView({ block: "nearest" });
}

// The three below set a filter and its control together; setPaneRegex also rebuilds and saves.
function setPanePort(pane, port) {
  pane.port = port;
  populatePortSelect(pane);
}

// Data lines are event lines, so DATA on turns EVT on and EVT off turns DATA off: neither chip
// ever reads on while the lines it stands for are hidden by the other.
function setPaneChannel(pane, ch, on) {
  if (on) pane.channels.add(ch); else pane.channels.delete(ch);
  if (ch === "event" && !on) pane.data = false;
  syncChips(pane);
}

function setPaneData(pane, on) {
  pane.data = on;
  if (on) pane.channels.add("event");
  syncChips(pane);
}

function syncChips(pane) {
  for (const chk of pane.el.querySelectorAll(".chk")) {
    const on = chk.dataset.ch === "data" ? pane.data : pane.channels.has(chk.dataset.ch);
    chk.classList.toggle("off", !on);
    chk.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

function setPaneRegex(pane, src) {
  pane.matchInput.value = src;
  applyRegex(pane, src);
  stopRegexTimer(pane);   // the typed-input debounce must not re-apply the old value
  refill(pane);
  persistState();
}

// Put the caret in a pane's regex box: the pane holding the focus, else the last one, which is
// also the one a CAN id click filters.
export function focusFilter() {
  const at = document.activeElement;
  const pane = panes.find((p) => at && at.closest && at.closest(".pane") === p.el) || panes[panes.length - 1];
  if (!pane) return;
  pane.matchInput.focus();
  pane.matchInput.select();
}

export { VIEW_MAX, REGEX_BUDGET_MS,
         panes, matches, rebuild, refill, refresh, catchUp, render, updateJump, scheduleFlush, setLineRate, takeRegexMs, refillRegexBudget, watchRegex,
         applyRegex, setAutoscroll, loadHistory, searchOlder, resetHistory, exportPane, seekPane, seekBack, loadNewer, goTo, showMoment, setTimeMode, fillPane,
         setKnownPorts, updateShared, initTerminal, clearAllGen };
