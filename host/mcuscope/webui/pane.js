// ---- the terminal pane model, with no DOM in it -------------------------------------
//
// The shape lives here, once, so a pane can be built without index.html's <template>.
// terminal.js adds the real elements and the listeners, the test stub adds fake ones, and
// neither restates what a pane *is* - a hand-transcribed mirror of these fields drifted.

export const ALL_CHANS = ["debug", "cmd", "resp", "event", "marker", "sys"];

// A plot sample or definition, or a CAN frame: the lines the DATA chip shows (mirrors
// render.is_data_row, which is the daemon's `data=0`). The charts and the CAN table decode them,
// and at a sensor's rate they bury the text around them.
const DATA_LINE = /^!(?:p|pd|ps|can[1-9]?)(?: |$)/;
export function isDataRow(row) {
  return row.chan === "event" && DATA_LINE.test(row.raw);
}

// A pattern that spends longer than this matching one flush is dropped and never re-armed
// (a catastrophic backtrack would otherwise wedge the tab).
export const REGEX_BUDGET_MS = 250;

// `els` carries the pane's elements - real ones from the template, fakes under test.
// Everything else is the pane's state, and defaults the same way in both.
export function newPaneModel(cfg = {}, els = {}) {
  const channels = new Set(cfg.channels || ALL_CHANS);   // an empty list is a pane with every chip off
  return {
    ...els,
    port: cfg.port || "all",
    channels,
    data: cfg.data === true && channels.has("event"),   // whether isDataRow lines show
    regex: null,
    regexSrc: "",
    regexDropped: false,  // the budget dropped the pattern since the rows were last selected
    regexSlow: null,      // a source that blew the matching budget; never armed again
    regexBudget: REGEX_BUDGET_MS,
    autoscroll: true,
    regexTimer: null,
    rows: [],             // this pane's filtered lines (data, not DOM); virtualized on render
    queue: [],            // rows waiting for the next flush
    load: 0,              // rows it had to draw or match since the rate window opened (api.js countLoad)
    pending: 0,           // matching rows seen while paused (shown on the jump button)
    pendingDirty: false,  // `pending` moved since the last flush; refresh the jump button
    winFirst: 0,          // index range currently rendered into the DOM
    winLast: 0,
    viewH: 0,             // cached scrollback height in px; 0 means "measure again"
    domEls: null,         // the elements currently rendered, in order (see shiftWindow)
    heldEls: [],          // rows drawn off the window for a selection that ends in them (terminal.js drawWindow)
    clearId: 0,           // "cleared" boundary: rebuild ignores buffered lines up to this id
    clearGen: 0,          // bumped by each clear, so a backfill in flight can see one happened
    frozenId: 0,          // paused-at boundary: rebuild ignores buffered lines past this id
    fedId: 0,             // newest row fed to this pane or rebuilt over, matched or not (drawnTop)
    frozenRows: null,     // rows the freeze covers, snapshotted at pause; null while live
    frozenAnchors: null,  // {gen, map}: the tick anchors its estimates read, snapshotted with them
    selfScroll: false,    // a scroll event the code's own move fires is coming (terminal.js render)
    seenTop: 0,           // the scroll offset the last scroll event reported
    historyBusy: false,   // a scroll-to-top page fetch is in flight (see terminal.js loadHistory)
    historyDone: false,   // the capture has nothing older for this filter, or the budget is spent
    historySpent: false,  // the budget ended the walk with older lines left in the capture
    historyLoaded: 0,     // rows pulled from the capture past the live set, against HISTORY_MAX
    historyNext: null,    // upper bound for the next page; null means "below the oldest row"
    historyGen: 0,        // bumped when the rows are replaced; a page fetched before that is dropped
    historyMiss: 0,       // lines the walk has read since a page last landed a row (paneHint)
    seek: null,           // the jump the pane is showing, not its own newest lines (terminal.js seekPane)
    markId: null,         // the line a jump or a chart click landed on, drawn highlighted
    canFilter: null,      // the pattern a CAN id click applied (terminal.js filterPaneTo)
    canFilterPort: null,  // the port it applied
    canFilterPrev: null,  // {regex, port, event, data} it replaced, which unfilter puts back
    sizeObs: null,        // the ResizeObserver on its scrollback (terminal.js createPane)
    tsCol: null,          // timestamp column width {mode, ch} (see tsColumnWidth)
    tickZero: null,       // the state.anchorTick its tick stamps were drawn at (terminal.js render)
    scope: null,          // the footer's running counts of the buffer (terminal.js scopeCounts)
    rowPorts: new Set(),  // the boards its rows come from (terminal.js showsPortTag)
    tagged: false,        // whether the rendered rows carry the port tag
  };
}

// ---- one regex dialect for the pane and its export ------------------------------------
//
// A pane filters with JavaScript's RegExp (compiled with the `s` flag, so `.` also matches an
// embedded CR as Python's does), while its export and history pages send the same source to the
// daemon's `regex` module. The constructs below read differently in the two, or are refused by
// only one, so the pane refuses them rather than show one set of lines and export another.
// tests/regex_dialect_cases.json runs the accepted forms through both engines.
// The daemon compiles with regex.ASCII, where \d \w \b are ASCII as in JavaScript; \s is
// not, so asciiSpaces rewrites it before the pane compiles.
const SAME_LETTER_ESCAPES = "bBdDfnrsStvwW";

// The first construct the two engines read differently, as the text to name it by, or null.
export function regexDialectIssue(src) {
  let inClass = false;
  for (let i = 0; i < src.length; i++) {
    const c = src[i];
    if (c === "\\") {
      const n = src[i + 1];
      if (n === undefined) return null;   // a trailing backslash: RegExp refuses it itself
      if (n === "x" && /^[0-9A-Fa-f]{2}$/.test(src.slice(i + 2, i + 4))) { i += 3; continue; }
      if (n === "u" && /^[0-9A-Fa-f]{4}$/.test(src.slice(i + 2, i + 6))) { i += 5; continue; }
      if (/[A-Za-z]/.test(n) && !SAME_LETTER_ESCAPES.includes(n)) return "\\" + n;
      // A backreference to a missing group is octal in JS and an error in `regex`; \0 is NUL
      // (or octal) in both.
      if (/[1-9]/.test(n)) return "\\" + n;
      i += 1;
      continue;
    }
    if (inClass) {
      if (c === "[" && src[i + 1] === ":") return "[:";   // a POSIX class in `regex`
      if (c === "]") inClass = false;
      continue;
    }
    if (c === "[") {
      inClass = true;
      const j = src[i + 1] === "^" ? i + 2 : i + 1;
      if (src[j] === "]") return src.slice(i, j + 1);   // JS: empty class; `regex`: a literal ]
      i = j - 1;
      continue;
    }
    if (c === "{" && src[i + 1] === ",") return "{,";     // `regex`: {0,n}; JS: literal text
  }
  return null;
}

// JavaScript's \s also matches U+00A0, U+FEFF, U+2028 and the other Unicode spaces, while the
// daemon's ASCII \s is [\t\n\v\f\r ] alone: `src` with each \s and \S spelled as that set.
// In a class the set is written space first and range last, so a `-` after it stays a literal.
export function asciiSpaces(src) {
  let out = "", inClass = false;
  for (let i = 0; i < src.length; i++) {
    const c = src[i];
    if (c === "\\") {
      const n = src[i + 1];
      if (n === "s") out += inClass ? " \\t-\\r" : "[\\t-\\r ]";
      else if (n === "S") out += inClass ? "\\0-\\x08\\x0e-\\x1f!-\\uffff" : "[^\\t-\\r ]";
      else out += c + (n ?? "");
      i += 1;
      continue;
    }
    if (inClass) { if (c === "]") inClass = false; }
    else if (c === "[") {
      inClass = true;
      const j = src[i + 1] === "^" ? i + 2 : i + 1;
      out += src.slice(i, j);   // a `]` right after the opener is refused by regexDialectIssue
      i = j - 1;
      continue;
    }
    out += c;
  }
  return out;
}

// A pane config read back from localStorage, which is hand-editable: each field of the wrong
// type falls back to the default a fresh pane takes, and unknown channel names are dropped.
export function paneCfgFromStorage(c) {
  const o = c && typeof c === "object" ? c : {};
  const port = (v) => (typeof v === "string" && v ? v : "all");
  const text = (v) => (typeof v === "string" ? v : "");
  // What `unfilter` puts back, only for a pane still holding what a CAN id click applied.
  const k = o.can && typeof o.can === "object" ? o.can : null;
  const prev = k && k.prev && typeof k.prev === "object" ? k.prev : null;
  const clicked = prev !== null && text(k.pattern) !== "" && k.pattern === o.regex;
  // Every chip off is a choice and stays; names none of which this version has are not one.
  const stored = Array.isArray(o.channels) ? o.channels : ALL_CHANS;
  const known = stored.filter((ch) => ALL_CHANS.includes(ch));
  return {
    port: port(o.port),
    channels: known.length || !stored.length ? known : ALL_CHANS,
    data: o.data === true,
    regex: text(o.regex),
    slow: o.slow === true,
    can: !clicked ? null : {
      pattern: k.pattern,
      port: typeof k.port === "string" ? k.port : null,
      prev: { regex: text(prev.regex), port: port(prev.port), event: prev.event !== false,
              data: prev.data === true },
    },
  };
}

// The timestamp column's width in ch; the scrollback is monospace, so a stamp's length is its
// width. It only grows within one time base, so rows stay aligned when a stamp gains a digit
// and scrolling never narrows it; another time base starts again from its own stamps.
// Returns `prev` itself while unchanged, so the caller writes the style only on growth.
export function tsColumnWidth(prev, mode, text) {
  if (prev && prev.mode === mode && text.length <= prev.ch) return prev;
  return { mode, ch: text.length };
}

// What an empty pane says, so a filter that hides everything never looks like a dead page.
// `total` is the rows past the clear point (and within a freeze), `scoped` those that pass
// the port and channel filters, `hidden` those only the DATA chip leaves out, `ports` the number
// of attached ports. Both counts are of lines
// this page has loaded, never of the capture, so the text says "loaded". Returns {text, title}:
// one short line for the pane and the longer explanation for its tooltip, or null when a pane
// with these counts would not be empty.
export function emptyPaneText({ total, scoped, cleared, ports, port, channels, regex, hidden = 0 }) {
  const say = (text, title = "") => ({ text, title });
  if (!total) {
    if (cleared) return say("Cleared (view only)", "Clear empties this view; the capture keeps every line.");
    if (!ports) {
      return say("No ports attached: + Attach one",
        "Attach a serial port with + Attach above, or start the daemon as mcuscoped --sim "
        + "for the zero-hardware demo.");
    }
    return say("Waiting for the first line");
  }
  if (!channels) return say("No channels ticked: tick one above");
  if (!scoped && hidden) {
    return say(`${hiddenDataText(hidden)}: tick data above to show them`, DATA_TITLE);
  }
  if (!scoped) {
    return port !== "all" ? say(`No loaded lines from ${port} on these channels`, OLDER_TITLE)
      : say(total === 1 ? "The 1 loaded line is not on a ticked channel"
        : `None of the ${total} loaded lines are on a ticked channel`, OLDER_TITLE);
  }
  if (!regex) return null;
  if (hidden) return say(`No match; ${hidden} data ${hidden === 1 ? "line" : "lines"} not searched: tick data above`, DATA_TITLE);
  return say(scoped === 1 ? "The 1 loaded line does not match"
    : `None of the ${scoped} loaded lines match`, OLDER_TITLE);
}

export const hiddenDataText = (n) => `${n} data ${n === 1 ? "line" : "lines"} hidden`;
export const DATA_TITLE = "Plot and CAN data (!p, !pd, !ps, !can), counted over the lines loaded into this page. "
  + "The charts and the CAN table show them decoded, and the capture keeps every line; press data above to see them here.";

const OLDER_TITLE = "The count is of the lines loaded into this page. While the footer offers search older, "
  + "the capture may hold older ones that match.";

// The footer's hint: how to copy a clipped line while live, and whether scrolling to the top
// of a paused pane will pull older lines from the capture.
// A walk that read HISTORY_HOPS pages its filter emptied stops with the view still at the top,
// where no scroll event can ask again, so the hint then names what it read and the footer's
// "search older" button (terminal.js) walks on.
// `scrolls` is whether the view can still be scrolled up to its top: a pane too short to scroll
// (an empty one included), or already there, has only the button to ask with.
// `loaded` is the shared buffer, which a live pane showing no line walks from (historyIdTo).
export function paneHint(pane, scrolls = true, loaded = []) {
  if (pane.autoscroll) {
    return offersOlder(pane, scrolls, loaded) ? "older lines not loaded" : "dbl-click a line to copy";
  }
  if (pane.seek && pane.seek.loading) return "loading lines...";
  if (pane.seek && pane.seek.newerBusy) return "loading newer lines...";
  if (pane.historyBusy) return "loading older lines...";
  if (pane.seek && (scrolls || offersNewer(pane, scrolls))) return seekHint(pane, scrolls);
  if (pane.historySpent) return `view limit reached (${HISTORY_MAX} lines); older lines are in the capture`;
  if (historyIdTo(pane) === null) return "no older lines to load";
  if (pane.historyMiss) return `no match in the last ${pane.historyMiss} lines`;
  return scrolls ? "scroll to the top for older lines" : "older lines not loaded";
}

// The hint of a pane showing a jump, which pages both ways, away from its top.
function seekHint(pane, scrolls) {
  const s = pane.seek;
  if (offersNewer(pane)) return `no match in the next ${s.newerMiss} lines`;
  if (!scrolls) return historyIdTo(pane) === null ? "newer lines not loaded" : "older and newer lines not loaded";
  if (s.newerSpent) return `view limit reached (${HISTORY_MAX} lines); go to a later time for more`;
  return s.newerNext === null ? "scroll up for older lines, latest for newer" : "scroll up or down for more lines";
}

// Whether the footer offers "search newer": where no scroll event can ask for the next page down.
// The rows do not overflow the pane, or its filter emptied the last walk with the view at the bottom.
export function offersNewer(pane, scrolls = true) {
  const s = pane.seek;
  return !!s && !s.loading && !s.newerBusy && s.newerNext !== null && (!scrolls || s.newerMiss > 0);
}

// Whether the footer offers "search older": where scrolling cannot ask for the next page. On a
// live pane that is one showing no line, which the button pauses first (terminal.js).
export function offersOlder(pane, scrolls, loaded = []) {
  const stuck = pane.autoscroll ? !pane.rows.some(isLine) : pane.historyMiss > 0 || !scrolls;
  return stuck && historyIdTo(pane, loaded) !== null;
}

const isLine = (r) => r.chan !== "gap";

// A divider row standing in for lines deliberately not loaded. An ordinary row to the panes,
// id just below the oldest row it precedes so it sorts into place, with its own `chan` to
// keep it out of the CAN/plot decoders and out of every channel filter (terminal.js matches
// and buildLine give it the marker's divider treatment). Shared by the reconnect backfill
// (api.js), the scroll-to-top history paging (terminal.js) and the stream's shed notice
// (api.js, `why` "shed by the live stream"). The hole is ids `lo` up to the divider's own id,
// exact while the capture's ids are contiguous.
export function gapRow(oldest, gap, why = "not loaded") {
  return { id: oldest.id - 1, ts: oldest.ts, port: oldest.port, chan: "gap",
           raw: `gap: ${lineCount(gap)} ${why}`, lo: oldest.id - gap, why };
}

const lineCount = (n) => `${n} ${n === 1 ? "line" : "lines"}`;

// A gap divider's tooltip: where the lines went and how to read them, since the divider alone
// leaves the reader to guess whether they were lost (the page never deletes them; only retention
// or a purge can).
// A shed hole sits mid-pane, where scrolling up loads nothing into it, so only the reconnect
// and history dividers, which sit at the top of what the pane holds, name the scroll.
export function gapTitle(g) {
  if (!Number.isInteger(g.lo) || !Number.isInteger(g.id)) return g.raw;   // not one of gapRow's
  const n = lineCount(g.id - g.lo + 1);
  if (g.why === "not loaded") {
    return `${n} not loaded into this page, but kept in the capture unless retention or a purge `
      + "has removed them since. Scrolling to the top of the pane, or its search older button, "
      + "loads them while this divider is "
      + "its oldest row; an export includes them.";
  }
  return `${n} missing here because the page fell behind the live stream. They stay in the `
    + "capture unless retention or a purge has removed them since, and an export includes them.";
}

// A leading divider once history paging has fetched every id from `oldestServedId` up to it:
// what is left of its hole (above the clear point `floor`), as a divider for ahead of the page
// with the page's oldest `ts`, or null once the page reached the hole's bottom.
// A divider wholly below the page (a second one, with no line shown between them) stands as it is.
export function narrowGap(g, oldestServedId, floor, ts) {
  if (g.id < oldestServedId - 1) return g;
  const n = oldestServedId - Math.max(g.lo, floor + 1);
  return n > 0 ? gapRow({ id: oldestServedId, ts, port: g.port }, n, g.why) : null;
}

// ---- scroll-to-top history paging ---------------------------------------------------
//
// A pane starts from the shared buffer (a ring of the newest BUFFER_MAX lines) and pulls
// older pages from the capture when scrolled to its top. One page per top hit; the rows go
// into the pane only, not the shared buffer, so a rebuild (filter change, resume) drops
// them and the next top hit starts over from the buffer's oldest row.
export const HISTORY_PAGE = 200;
export const HISTORY_MAX = 5000;   // rows a pane may hold from the capture past the live set
export const HISTORY_HOPS = 5;     // pages one top hit may walk when the filter empties them

// The id paging stops above: the clear point, but not under a jump. That was asked for by time or
// line, so it shows lines from before the clear too.
export function historyFloor(pane) { return pane.seek ? 0 : pane.clearId || 0; }

// The upper bound (inclusive) for the next page, or null when there is nothing to ask for:
// no lines yet, a fetch in flight, the walk finished, or the oldest line is the first past the
// pane's clear point (a cleared pane must not refill with what it cleared; the capture's first
// line when never cleared). A divider ahead of the oldest line (a shed or reconnect gap) names
// rows the capture holds, so the page is bounded by that line and paging fills the hole.
// A pane showing no line has only been filtered empty: the capture may match further back, so
// the walk starts in the newest divider's hole, or else below the oldest line of its snapshot.
// The snapshot holds the buffer whole, so on a fast stream it can lie past the freeze entirely.
// A live pane has no snapshot: `loaded`, the buffer a pause would snapshot, stands in for it.
export function historyIdTo(pane, loaded = []) {
  if (pane.historyBusy || pane.historyDone || (pane.seek && pane.seek.loading)) return null;
  const floor = historyFloor(pane) + 1;
  if (pane.historyNext != null) return pane.historyNext >= floor ? pane.historyNext : null;
  let oldest = pane.rows.find(isLine);
  if (!oldest) {
    if (!pane.channels.size) return null;   // no line of any age can match
    if (pane.rows.length) return pane.rows[pane.rows.length - 1].id;
    oldest = (pane.autoscroll ? loaded : pane.frozenRows || []).find(isLine);
    if (!pane.autoscroll && oldest && oldest.id > pane.frozenId) return pane.frozenId >= floor ? pane.frozenId : null;
  }
  return oldest && oldest.id > floor ? oldest.id - 1 : null;
}

// What a fetched page does to the pane. `lines` is the page as served (newest first) after
// the pane's own filter, `served` its row count before that filter, `truncated` the
// envelope flag, `loaded` the rows earlier pages pulled, `oldestServedId` the smallest id
// the server answered with (null for an empty page), `floor` the pane's clear point. Returns the
// rows to prepend in capture order, whether the walk is finished, whether that was the budget with
// lines left below (`spent`), and where the next page's upper bound sits: below the served page rather than below the kept rows, or a page the filter emptied
// would be asked for again forever.
export function planHistoryPage({ lines, truncated, served, loaded, oldestServedId, floor = 0 }) {
  const rows = lines.slice().reverse();
  // Served short of the page and not clamped: the capture holds nothing older.
  const exhausted = !truncated && served < HISTORY_PAGE;
  const full = loaded + rows.length >= HISTORY_MAX;
  // A divider ahead of the page, as the backfill marks a gap it did not close. The count is
  // exact while the capture's ids are contiguous, as the backfill's own is; a page ending one
  // row past the floor leaves nothing unloaded, so it gets no divider ("gap: 0 lines").
  const spent = full && !exhausted && rows.length > 0 && rows[0].id - 1 > floor;
  if (spent) rows.unshift(gapRow(rows[0], rows[0].id - 1 - floor));
  return { rows, done: exhausted || full, spent,
           nextIdTo: oldestServedId == null ? null : oldestServedId - 1 };
}

// ---- jumping to a line or a time ----------------------------------------------------
//
// A jump (terminal.js seekPane) replaces a paused pane's rows with a page of the capture either
// side of one line, and pages on from there both ways. These are its decisions.

// The index of the pane's row nearest host time `ts` (epoch seconds), or -1 where the rows loaded do
// not reach it: past either end while the capture may hold more, or inside a gap's divider. `maxId`
// is the newest line there is. By distance, not by search: a clock step takes `ts` back.
export function nearestRow(pane, ts, maxId) {
  let at = -1, first = null, last = null;
  pane.rows.forEach((r, i) => {
    if (!isLine(r)) return;
    if (first === null) first = r;
    last = r;
    if (at < 0 || Math.abs(r.ts - ts) < Math.abs(pane.rows[at].ts - ts)) at = i;
  });
  if (at < 0) return -1;
  if (ts < first.ts && historyIdTo(pane) !== null) return -1;
  if (ts > last.ts && (pane.seek ? pane.seek.newerNext !== null || maxId > pane.frozenId : maxId > pane.frozenId)) return -1;
  const beyond = pane.rows[ts > pane.rows[at].ts ? at + 1 : at - 1];
  return beyond && !isLine(beyond) ? -1 : at;
}

// planHistoryPage for the way down: `lines` as served (oldest first) after the pane's own filter,
// `newestServedId` the largest id served. `nextSinceId` is the next page's lower bound
// (exclusive), or null where the walk ends: at the pane's freeze, or with the budget `spent`.
export function planNewerPage({ lines, truncated, served, loaded, newestServedId }) {
  const exhausted = newestServedId == null || (!truncated && served < HISTORY_PAGE);
  const spent = !exhausted && loaded + lines.length >= HISTORY_MAX;
  return { nextSinceId: exhausted || spent ? null : newestServedId, spent };
}

const CLOCK_RE = /^(?:(\d{4})-(\d\d)-(\d\d)[T ]+)?(\d\d?):(\d\d)(?::(\d\d)(?:\.(\d{1,6}))?)?$/;

// What the "go to" box holds: {id} for `#1234`, {ts} for a host time in the forms `mcu lines
// --from` takes, or null. A time with no date is the latest one not after `now` (epoch seconds),
// so 23:50 typed after midnight is last night's.
export function parseMoment(text, now) {
  const s = text.trim();
  if (/^#[1-9]\d{0,14}$/.test(s)) return { id: Number(s.slice(1)) };
  const m = CLOCK_RE.exec(s);
  if (!m) return null;
  const [y, mo, d, h, mi, sec] = m.slice(1, 7).map((v) => (v === undefined ? 0 : Number(v)));
  if (h > 23 || mi > 59 || sec > 59) return null;
  const at = new Date(now * 1000);
  if (m[1]) {
    at.setFullYear(y, mo - 1, d);
    if (at.getMonth() !== mo - 1 || at.getDate() !== d) return null;   // 02-31 rolls over
  }
  const clock = () => at.setHours(h, mi, sec, 0) / 1000 + Number("0." + (m[7] || "0"));
  let ts = clock();
  if (!m[1] && ts > now) { at.setDate(at.getDate() - 1); ts = clock(); }
  return { ts };
}

// A line's host date and time in the form parseMoment reads.
export function momentText(ts) {
  const d = new Date(ts * 1000);
  const p = (n, w = 2) => String(n).padStart(w, "0");
  return `${p(d.getFullYear(), 4)}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${hostTime(ts)}`;
}

// ---- colour codes, levels and copied text --------------------------------------------
//
// Mirrors render.SGR: the one escape sequence whose meaning a pane shows. Any other control byte
// stays in the text as it came.
const SGR_G = /\x1b\[([0-9;:]*)m/g;

export function withoutSgr(raw) { return raw.includes("\x1b") ? raw.replace(SGR_G, "") : raw; }

// SPEC 3.4: a pattern matches a line as captured, or with its colour codes removed. `test` runs
// the pattern on one text, so the caller keeps its matching budget.
export function matchesRaw(test, raw) {
  if (test(raw)) return true;
  const plain = withoutSgr(raw);
  return plain !== raw && test(plain);
}

// The foreground colour a sequence leaves in force: a colour number 0..15 (30-37, then 90-97),
// null for the default. Everything else (bold, backgrounds, 256-colour and RGB values past the
// first 16) is read past, so its parameters are never taken for a colour of their own.
function sgrColour(params, cur) {
  const ps = params.split(";");
  for (let i = 0; i < ps.length; i++) {
    const sub = ps[i].split(":");
    const n = Number(sub[0] || 0);
    if (n === 0 || n === 39) cur = null;
    else if (n >= 30 && n <= 37) cur = n - 30;
    else if (n >= 90 && n <= 97) cur = n - 82;
    else if (n === 38 || n === 48) {
      const args = sub.length > 1 ? sub.slice(1) : ps.slice(i + 1);
      if (n === 38) cur = args[0] === "5" && args[1] !== "" && Number(args[1]) < 16 ? Number(args[1]) : null;
      if (sub.length === 1) i += args[0] === "5" ? 2 : args[0] === "2" ? 4 : 0;
    }
  }
  return cur;
}

// A line as its text without colour codes and the runs of it that carry a colour: {text, runs},
// each run {from, to, colour}. `at` maps an index into `raw` to one into `text`.
export function sgrRuns(raw) {
  if (!raw.includes("\x1b")) return { text: raw, runs: [], at: (i) => i };
  let text = "", last = 0, colour = null;
  const runs = [], cuts = [];
  const take = (part) => {
    if (part && colour !== null) runs.push({ from: text.length, to: text.length + part.length, colour });
    text += part;
  };
  for (const m of raw.matchAll(SGR_G)) {
    take(raw.slice(last, m.index));
    last = m.index + m[0].length;
    cuts.push([m.index, last]);
    colour = sgrColour(m[1], colour);
  }
  take(raw.slice(last));
  const at = (i) => {
    let gone = 0;
    for (const [from, to] of cuts) if (from < i) gone += Math.min(i, to) - from;
    return i - gone;
  };
  return { text, runs, at };
}

// `text` cut at every edge of `runs` and of `mark` ({from, to} or null): [{text, colour, mark}].
export function textPieces(text, runs, mark) {
  const edges = new Set([0, text.length]);
  for (const r of runs) edges.add(r.from).add(r.to);
  if (mark) edges.add(mark.from).add(mark.to);
  const cuts = [...edges].sort((a, b) => a - b);
  const out = [];
  for (let i = 0; i + 1 < cuts.length; i++) {
    const from = cuts[i], to = cuts[i + 1];
    const run = runs.find((r) => r.from <= from && r.to >= to);
    out.push({ text: text.slice(from, to), colour: run ? run.colour : null,
               mark: !!mark && mark.from <= from && mark.to >= to });
  }
  return out;
}

// The level a line of firmware text names, "err", "warn" or null, for its tint (SPEC 9.1). A
// fixed list: words in capitals, and the level prefixes of ESP-IDF, Zephyr and `[E]` loggers.
const LEVEL_ERR = /\b(?:ERROR|ERR|FAIL|FAILED|FAILURE|ASSERT|FAULT|PANIC|FATAL)\b|\[E\]|<err>|^E \(\d+\)/;
const LEVEL_WARN = /\b(?:WARNING|WARN|WRN)\b|\[W\]|<wrn>|^W \(\d+\)/;
export function lineLevel(text) {
  return LEVEL_ERR.test(text) ? "err" : LEVEL_WARN.test(text) ? "warn" : null;
}

// Mirrors render._BREAKS: every line boundary inside a line, as an escape, so a row stays a line.
const BREAKS_G = /[\n\v\f\r\x1c-\x1e\x85\u2028\u2029]/g;
const hex = (c) => {
  const n = c.charCodeAt(0);
  return n < 0x100 ? "\\x" + n.toString(16).padStart(2, "0") : "\\u" + n.toString(16).padStart(4, "0");
};

// Host time of day with milliseconds, as render.fmt_ts prints it.
export function hostTime(ts) {
  const d = new Date(ts * 1000);
  const p = (n, w = 2) => String(n).padStart(w, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
}

// A row as `mcu lines` prints it (render.fmt_line), less its colour codes: what copying gives.
export function copyLine(row, showPort) {
  const port = showPort ? `[${row.port || "-"}] ` : "";
  return `${hostTime(row.ts)} ${port}${String(row.chan).padStart(6)}| `
    + withoutSgr(row.raw).replace(BREAKS_G, hex);
}
