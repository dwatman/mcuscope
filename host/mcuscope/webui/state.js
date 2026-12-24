// Shared primitives + mutable state for the web UI modules. Imported by every other
// module; imports only the import-free timewindow.js, so it stays the dependency-graph leaf.

import { newTickAnchors, noteTickAnchor } from "./timewindow.js";

const $ = (id) => document.getElementById(id);

// ---- access token (mcuscoped --token / MCUSCOPED_TOKEN, SPEC 3.1) -------------------
//
// A configured token gates every non-loopback API call and the WS handshake. The token
// itself is opaque to this module: it is just carried on requests and, on a 401,
// the user is prompted for it (window.prompt is enough here, no dedicated UI). The prompt
// is capped so a wrong token cannot loop forever; hooks.authFailed (wired by app.js) then
// surfaces the failure in the stream-health indicator.
const TOKEN_KEY = "mcuscope.token";
let authToken = null;
try { authToken = localStorage.getItem(TOKEN_KEY) || null; } catch { /* private mode */ }

function setToken(t) {
  authToken = t || null;
  try {
    if (authToken) localStorage.setItem(TOKEN_KEY, authToken);
    else localStorage.removeItem(TOKEN_KEY);
  } catch { /* private mode */ }
}

// The token the daemon last refused, and when. A background request goes without it for a minute:
// the 5 s poll repeating a rotated token would spend the daemon's failure budget, and its lockout
// (server.TOKEN_LOCKOUT_S) then refuses the right token too. A request with none costs nothing.
// Tried again after that, since a daemon restarted with its old token takes it again.
const REFUSED_HOLD_MS = 60000;
let refusedToken = null;
let refusedAt = 0;

function backgroundToken() {
  return authToken !== null && authToken === refusedToken
    && performance.now() - refusedAt < REFUSED_HOLD_MS ? null : authToken;
}

const TOKEN_PROMPT_MAX = 3;   // initial + up to 2 retries
let tokenPromptCount = 0;
let tokenGaveUp = false;

// Re-arm the prompt budget after the user supplies a token through the Settings dialog,
// so a previous cancel/give-up does not leave the page permanently unauthenticated.
function resetTokenPrompt() {
  tokenPromptCount = 0;
  tokenGaveUp = false;
}

// Ask the user for a token, remember it, and return it - or null if the user cancelled or
// the retry budget is spent (in which case authFailed fires exactly once). Shared by every
// HTTP 401 (authFetch, below), so concurrent refusals never double the prompt budget.
//
// `failedToken` is the token the caller's failed request actually carried (possibly null).
// Two HTTP requests can both be refused at once for the very same missing token (a refused WS
// handshake never prompts); without this check each would prompt in turn. If the stored token has already
// moved on from `failedToken` - because the other request just supplied one - that newer token
// is returned immediately, no prompt and no budget spent; the caller simply retries with it.
function promptForToken(failedToken) {
  if (authToken !== failedToken) return authToken;
  if (tokenGaveUp) return null;
  if (tokenPromptCount >= TOKEN_PROMPT_MAX) {
    tokenGaveUp = true;
    hooks.authFailed();
    return null;
  }
  tokenPromptCount++;
  const t = window.prompt("This daemon requires an access token");
  if (!t) {
    tokenGaveUp = true;
    hooks.authFailed();
    return null;
  }
  setToken(t);
  return t;
}

// A 401 on a request nobody asked for (the 5 s status poll, a backfill) opens no prompt: a
// window.prompt takes the keys of whatever is being typed, a marker say, and can store them as
// the token. It shows the token badge beside the daemon chip instead; a click on the badge, or
// the next request a user action makes, asks. Only a success hides it again: the token guard
// answers a wrong token's failures with 429 for a lockout minute, which says nothing of the token.
function setTokenNeeded(on) {
  const b = $("tokenBadge");
  if (b && b.hidden === on) b.hidden = !on;
}

function askForToken() {
  resetTokenPrompt();   // an explicit click asks even after an earlier cancel
  promptForToken(authToken);
}
{ const b = $("tokenBadge"); if (b) b.addEventListener("click", askForToken); }

// ---- API helpers (same-origin, root-relative) --------------------------------------

// fetch() with the Authorization header attached (when a token is set) and the shared
// 401-prompt-retry loop, so every caller (JSON api() calls, the CSV export blob fetch)
// gets the same auth behaviour instead of reimplementing it. `background`: see setTokenNeeded.
async function authFetch(path, opt, background = false) {
  opt = opt || {};
  let used = background ? backgroundToken() : authToken;
  if (used) opt.headers = { ...opt.headers, Authorization: "Bearer " + used };
  let r = await fetch(path, opt);
  const noteAnswer = () => {
    if (r.status === 401 && used) { refusedToken = used; refusedAt = performance.now(); }
    else if (r.ok && used === refusedToken) refusedToken = null;
  };
  noteAnswer();
  // A missing/invalid token: prompt once, retry with the freshly entered token, and if that
  // is also rejected let the loop continue up to the shared prompt budget in promptForToken.
  // Passing `used` lets a concurrent 401 for the same missing token short-circuit here
  // instead of prompting twice (see promptForToken).
  while (r.status === 401 && !background) {
    const t = promptForToken(used);
    if (!t) break;
    used = t;
    opt.headers = { ...opt.headers, Authorization: "Bearer " + t };
    r = await fetch(path, opt);
    noteAnswer();
  }
  if (r.status === 401) setTokenNeeded(true);
  else if (r.ok) setTokenNeeded(false);
  return r;
}

// `background: true` for a request no user action made (setTokenNeeded).
async function api(method, path, body, signal, { background = false } = {}) {
  const opt = { method, cache: "no-store" };
  if (signal) opt.signal = signal;   // caller-supplied AbortSignal (e.g. a client-side timeout)
  if (body !== undefined) {
    opt.headers = { "Content-Type": "application/json" };
    opt.body = JSON.stringify(body);
  }
  const r = await authFetch(path, opt, background);
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) {
    const err = new Error((data && data.error) ? data.error : `HTTP ${r.status}`);
    err.status = r.status;   // a caller telling one refusal from another keys on this, not the text
    throw err;
  }
  return data;
}

// What a surface says when a daemon request got no usable answer (the status chip, the command
// input, the Settings banner). A refusal (401 without the token, 429 locked out) comes from a
// daemon that is answering, so it is named as one, with the daemon's reason; "unreachable" is
// kept for a request that got no response at all (REVIEW class 70).
function offlineText(err) {
  return err && Number.isInteger(err.status) ? "daemon refused: " + userText(err.message)
    : "daemon unreachable";
}

// The daemon's `error` from a refused response, else `HTTP <status>`.
async function refusalText(r) {
  try { const data = await r.json(); if (data && data.error) return data.error; } catch { /* not JSON */ }
  return `HTTP ${r.status}`;
}

const root = document.documentElement;
const sidebar = $("sidebar");

// Mutable scalars shared across modules (explicit object; never implicit globals).
// The per-alias maps are null-prototyped: a port alias is wire data (config.ALIAS_RE
// allows `constructor`, `toString`, `valueOf`), and on a plain object those read back as
// Object.prototype members instead of "not attached".
// captureGen moves on every capture reset (api.js resetForDbReset): ids, sessions and windows
// read before it name the old capture.
export const state = { timeMode: "host", anchorTs: null, anchorTick: null, maxId: 0, knownAliases: [],
                       captureGen: 0,
                       sessionKnown: false,                // a /status poll has answered, or failed
                       sessionStarts: [],                  // host times the last few sessions started at, newest last
                       portEol: Object.create(null),       // alias -> the port's own eol, from /status
                       portTarget: Object.create(null) };  // alias -> `<name>` from OK monitor, null before it answers

export const buffer = [];          // shared client-side ring buffer feeding every pane
const BUFFER_MAX = 5000;   // shared backlog kept in memory
const BUFFER_SLACK = 512;  // overshoot tolerated before trimming (see pushBuffer)

// Cross-module callbacks wired in app.js to break import cycles (see there).
// The tick hooks are set by the module owning each decoder (plots.js: plotSampleTick and
// adhocTick, can.js: canTick), since this module is the dependency-graph leaf and cannot
// import them. Each returns the tick of a line its decoder accepts, else null; until a
// module loads, its lines carry no tick, which is the safe answer.
export const hooks = { reapplyCursor: () => {}, authFailed: () => {}, goToMoment: () => {}, fillMarkers: () => {}, reportError: () => {},
                       plotSampleTick: () => null, adhocTick: () => null, canTick: () => null };

// Text from outside the page (a session name, a device string) as the chrome shows it. Every
// default-ignorable code point (renders as nothing) and bidi control is shown as <U+XXXX>, so
// none can disguise the text it sits in, and the whole is wrapped in U+2068/U+2069 (first-strong
// isolate) so right-to-left text cannot reorder what is around it. One exception: an emoji
// presentation selector (U+FE0E/FE0F) right after a non-ASCII emoji stays, so a name like
// "\u2764\uFE0F" reads as written; after a letter or digit it is escaped like the rest.
const INVISIBLE_RE = /([^\P{Emoji}\0-\x7F][\uFE0E\uFE0F])|[\p{Default_Ignorable_Code_Point}\p{Bidi_Control}]/gu;
function userText(s) { return "\u2068" + writtenOut(s) + "\u2069"; }

// The same without the isolate, for text that ends its line: a marker or a sys row in a pane,
// where a selection would copy the two isolate characters too.
function writtenOut(s) {
  return String(s).replace(INVISIBLE_RE, (c, emoji) => emoji
    || `<U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")}>`);
}

// Bounds the daemon enforces on the values these dialogs send, mirrored client-side so the
// refusal is the dialog's own wording rather than a 422 after a round trip. Kept here, the
// shared leaf, so settings.js and statusbar.js cannot drift from each other.
// Mirrors config.MAX_BAUD and protocol.MAX_TIMEOUT_MS.
export const MAX_BAUD = 100_000_000;
export const MAX_TIMEOUT_MS = 300_000;

// How long a streamed export may take to send its headers. The daemon first looks through the
// range for what the file needs (a chart's definitions, a filter's first match), which takes
// seconds on a capture of millions of lines. It stops a filter at 30 s of that filter's own
// scanning, and four scans take turns (store.MATCH_WORKERS), so its answer can take 2 minutes.
export const EXPORT_TIMEOUT_MS = 150000;
// The client-side deadline on a request a dialog waits for: under app.js's 5 s status poll.
export const STATUS_TIMEOUT_MS = 2000;   // the page is served by the daemon it asks: 2 s is a stall

const PORT_COLORS = ["#46c8d8", "#e0a458", "#b48ce8", "#5bd18b", "#ef7a5e", "#6fb2ff"];
// Wire-keyed like canRows (256) and digitalLanes (64), and capped for the same reason: a
// capture carrying rotating aliases must not grow it forever. Past the cap the colour is
// still returned, just recomputed - it is a memo, not state.
const PORT_COLOR_MAX = 64;
const portColorCache = new Map();
function portColor(alias) {
  const s = alias || "";
  let c = portColorCache.get(s);
  if (c) return c;
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  c = PORT_COLORS[h % PORT_COLORS.length];
  if (portColorCache.size < PORT_COLOR_MAX) portColorCache.set(s, c);
  return c;
}

// The aliases of a capture that no longer exists are as stale as its rows (see api.js
// resetForDbReset, which drops every other wire-keyed model).
export function clearPortColors() { portColorCache.clear(); }

// A form field's value as a whole number, or NaN for anything else: optional minus, decimal
// digits, surrounding whitespace. parseInt() reads "1e9" as 1 and Number() reads "0x3E8",
// "1e3" and "1000.0" as 1000, so either lets a value the user can see is not a plain integer
// pass the bounds checks downstream. An empty field is NaN, not Number("") === 0, or a blank
// size cap would read as "unlimited".
function intField(text) {
  const s = String(text ?? "").trim();
  return /^-?[0-9]+$/.test(s) ? Number(s) : NaN;
}

// Extract the MCU tick (ms) a line carries, or null. Only CAN/plot events and firmware
// markers have one; !can and !p use a decimal tick, !ps a hex tick after the sid, and
// !m an optional "@<tick>" (host-side markers from `mcu mark` carry none).
// The tick must fit the SPEC 2.5 32-bit range. can.js and plots.js already bound theirs;
// this one did not, and it is the value that sets the sticky global state.anchorTick, so
// a single corrupt line ("!can 99999999999999999999 - 100 -") shifted every terminal
// timestamp and every chart x-axis for the rest of the session, recoverable only by
// "clear all".
function inTickRange(t) { return Number.isFinite(t) && t >= 0 && t <= 0xFFFFFFFF; }

// Mirror of protocol.is_decimal_token, exported so the four decoders that need it share one
// implementation. JS \d is ASCII-only, so the character set matches; the length cap is
// protocol.MAX_DECIMAL_DIGITS. The cap is not decoration: a zero-padded token passes a
// numeric range check ("0"x21 is 0), so it is the ONLY clause rejecting it - and every miss
// in these mirrors so far has been a bound dropped beside the character-set check it sits by.
const MAX_DECIMAL_DIGITS = 20;
function isDecimalToken(s) { return /^\d+$/.test(s) && s.length <= MAX_DECIMAL_DIGITS; }

// Memoized per row object: tick mode re-derives this for every visible row on every render
// (~30 rows at 30 fps), and a !ps line pays a full decodePlotSample each time. Rows are
// immutable, and resetForDbReset discards them wholesale.
//
// A null from a !ps line is NOT cached: that line is undecodable only until its !pd arrives,
// so caching the miss would leave it reading "-" for the life of the page.
function lineTick(row) {
  if (row.__tick !== undefined) return row.__tick;
  const t = computeTick(row);
  if (t !== null || splitTokens(row.raw)[0] !== "!ps") row.__tick = t;
  return t;
}

// The tokens of a line, as protocol.split_tokens reads them after normalize_line: one CR, LF or
// CRLF terminator dropped, then separated by runs of U+0020 only, so a tab or any other
// whitespace byte is part of a token (SPEC 2.1). The one tokenizer for every decoder here,
// plots.js and can.js.
function splitTokens(raw) {
  const body = raw.endsWith("\r\n") ? raw.slice(0, -2)
    : raw.endsWith("\n") || raw.endsWith("\r") ? raw.slice(0, -1) : raw;
  return body.split(" ").filter(Boolean);
}

function computeTick(row) {
  const r = row.raw;
  // `!m` is parsed on what the target sent only: a host marker (`mcu mark`, POST /marker) is
  // stored with dir "-" and its text is never a tick, whatever it starts with.
  if (row.chan === "marker") return row.dir === "-" ? null : markerTick(r);
  if (row.chan !== "event") return null;
  // Delegated, not mirrored: each decoder publishes the tick of the lines it accepts. A hand
  // copy of a decoder's gate here kept dropping clauses, and every clause it dropped let a
  // line the decoder rejects set the sticky state.anchorTick.
  const tag = splitTokens(r)[0];
  let t = null;
  if (tag === "!ps") t = hooks.plotSampleTick(row.port || "-", r);
  else if (tag === "!p") t = hooks.adhocTick(r);
  else if (/^!can[1-9]?$/.test(tag)) t = hooks.canTick(r);
  return t !== null && inTickRange(t) ? t : null;
}

// protocol.parse_marker: the line opens with "!m ", and the tick is the first token after it
// (runs of spaces only, so "!m \t@5 hi" has none) when that whole token is `@<digits>` and
// marker text follows it.
function markerTick(r) {
  if (!r.startsWith("!m ")) return null;
  const words = splitTokens(r);
  const m = /^@(\d+)$/.exec(words[1] || "");
  if (!m || words.length < 3 || !isDecimalToken(m[1])) return null;
  const t = +m[1];
  return inTickRange(t) ? t : null;
}

// Per-port anchors for the estimated tick of a line that carries none (timewindow.js). Fed by
// every ingested row and every history page; api.js clears it with the capture.
const tickAnchors = newTickAnchors();

// A row's own tick (lineTick), noted as an anchor for its port when it has one.
function noteRowTick(row) {
  const t = lineTick(row);
  if (t !== null) noteTickAnchor(tickAnchors, row.port || "-", row.id, row.ts, t);
  return t;
}

// Add a row to the shared buffer and advance the id/relative-time/tick anchors.
function pushBuffer(row) {
  if (state.anchorTs === null) state.anchorTs = row.ts;
  const t = noteRowTick(row);
  if (state.anchorTick === null && t !== null) state.anchorTick = t;
  buffer.push(row);
  if (row.id > state.maxId) state.maxId = row.id;
  // Trim in blocks, not one row per push: Array.shift is O(buffer length), so shifting
  // per row makes browser-side ingest cost grow with the backlog. Letting the buffer run
  // up to BUFFER_SLACK over the cap makes the trim amortized-constant instead; nothing
  // depends on the exact length (panes re-filter by id).
  if (buffer.length > BUFFER_MAX + BUFFER_SLACK) buffer.splice(0, buffer.length - BUFFER_MAX);
}

// Nearest sample x to a target value (data x is sorted ascending); snapping the cursor onto an
// actual sample keeps it from jittering between two neighbours as it re-applies.
function nearestX(xs, xval) {
  if (!xs || !xs.length) return null;
  if (xval <= xs[0]) return xs[0];
  const last = xs.length - 1;
  if (xval >= xs[last]) return xs[last];
  let lo = 0, hi = last;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (xs[mid] < xval) lo = mid + 1; else hi = mid - 1;
  }
  const a = xs[lo - 1], b = xs[lo];
  return (xval - a) <= (b - xval) ? a : b;
}

const PLOT_CAP = 100000;                       // points kept per channel (SPEC ~100k)
// Overshoot tolerated before a plot/digital ring is trimmed, for the same reason as
// BUFFER_SLACK above: splice(0,1) and shift() are O(length), so evicting one point per
// arriving sample once a ring is at cap costs O(PLOT_CAP) per sample. Measured at cap,
// that was ~0.5 ms/sample for a 3-channel chart and ~1.8 ms/sample for 8 digital lanes,
// on the same thread that renders the terminal. Trimming in blocks makes it amortized
// constant (~200x cheaper); nothing depends on the exact ring length.
const PLOT_SLACK = 4096;
// Extract a filename from a Content-Disposition header (RFC 6266 attachment; filename=...);
// falls back to the caller's default when absent or unparsable.
function filenameFromDisposition(header, fallback) {
  if (!header) return fallback;
  const star = /filename\*=UTF-8''([^;]+)/i.exec(header);
  if (star) { try { return decodeURIComponent(star[1]); } catch { /* fall through */ } }
  const plain = /filename="?([^";]+)"?/i.exec(header);
  return plain ? plain[1] : fallback;
}

// Hand a Blob to the browser to save as `name`, via a short-lived object URL and a
// synthetic anchor click. Shared by the API downloads below and can.js's client-side export.
function saveBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(url);
}

// A streaming export the browser can fetch on its own: the whole-range downloads, which have
// no size bound at all (SPEC 9.2 caps no row count; a 686k-line capture is 102 MB as jsonl).
// A session's `.db` export is one too: with no size cap configured the file is unbounded. The
// session BUNDLE is not: it stays on the fetch path, which reports its refusals directly.
function streamable(path) {
  const p = path.split("?")[0];
  return p.endsWith("/export") || p === "/can/frames";
}

const SESSION_DB = /^\/sessions\/([^/]+)\/export$/;

// Before a navigation, which cannot see a refusal (the browser saves the 4xx body under the
// export's name): throws the refusal, or `no reply from daemon` when no headers come within
// EXPORT_TIMEOUT_MS (STATUS_TIMEOUT_MS for a session `.db`). A streamed export is fetched and its body aborted once the headers say
// ok. A session `.db` is not: the daemon builds the whole copy before answering, so it is
// asked with `check=1`, which answers the refusal the navigation would get (a session since
// deleted, or with `wait=1` a full queue) without building (SPEC 3.4).
async function preflight(path) {
  const db = SESSION_DB.test(path.split("?")[0]);
  const ac = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; ac.abort(); },
                           db ? STATUS_TIMEOUT_MS : EXPORT_TIMEOUT_MS);
  try {
    const q = db ? path + (path.includes("?") ? "&" : "?") + "check=1&wait=1" : path;
    const r = await fetch(q, { cache: "no-store", signal: ac.signal });
    if (!r.ok) throw new Error(await refusalText(r));
    ac.abort();
  } catch (e) {
    throw timedOut ? new Error("no reply from daemon") : e;
  } finally {
    clearTimeout(timer);
  }
}

// Whether downloadPath called now takes the navigation path below. That path returns as soon
// as the anchor is clicked, before the daemon has answered, so its return does not say the
// download is away. Not after a 401 whose prompt was cancelled: the daemon wants a token this
// tab will not send, so a navigation would save the 401 body under the export's name.
function navigates(path) {
  return !authToken && !tokenGaveUp && streamable(path);
}

// Trigger a browser download. Returns null on success and the failure message otherwise, so
// the caller decides where a refusal is shown (inline in the export dialog, a toast from
// Settings) rather than every refusal becoming the same toast. `wanted()` false once the
// response is in (the dialog was cancelled) saves nothing and reports nothing.
//
// Two ways down. With a token configured the body is fetched through authFetch so the token
// rides the Authorization header instead of the URL and the server log, and is buffered into
// a Blob. With no token (the loopback default, and the only case that argument is about) a
// streaming export is preflighted, then goes out as a plain `<a download>` navigation: the
// browser streams it straight to disk with its own progress, instead of holding the entire
// response in the tab.
async function downloadPath(path, fallbackName, label, wanted = () => true) {
  try {
    if (navigates(path)) {
      await preflight(path);
      if (!wanted()) return null;
      const a = document.createElement("a");
      // A full session build pool answers 503, which a navigation cannot show: `wait=1` queues
      // it for a slot instead (SPEC 3.4). The fetch path below keeps the 503 and reports it.
      a.href = SESSION_DB.test(path.split("?")[0])
        ? path + (path.includes("?") ? "&" : "?") + "wait=1" : path;
      a.download = fallbackName;   // Content-Disposition still wins when the daemon sends one
      document.body.appendChild(a); a.click(); a.remove();
      return null;
    }
    const r = await authFetch(path, { cache: "no-store" });
    if (!r.ok) throw new Error(await refusalText(r));
    const blob = await r.blob();
    if (!wanted()) return null;
    saveBlob(blob, filenameFromDisposition(r.headers.get("Content-Disposition"), fallbackName));
    return null;
  } catch (e) {
    return `${label} failed: ${e.message}`;
  }
}

// Token accessor (not a live binding: a getter keeps `authToken` a private module var while
// still letting api.js read the current value, e.g. to build the WS URL).
function getToken() { return authToken; }

// ---- outgoing line ending (SPEC 3.4 `eol`) ------------------------------------------
//
// A browser-side preference, not a config key: it says what THIS page appends to what it
// sends, leaving the port's own setting alone. "" is "use the port default", and is sent
// by omitting the field entirely, so a browser that never touched the setting posts the
// same body it always did; the command bar shows the port's own value for it (cmdbar.js).
// Validated on read as well as on write, because localStorage is hand-editable and an
// unknown value must not reach the daemon as a 422.
const EOL_KEY = "mcuscope.eol";
// protocol.EOL_BYTES as [value, label], in the order every line-ending select offers them.
const EOL_CHOICES = [["lf", "LF"], ["crlf", "CRLF"], ["none", "none"]];
const DEFAULT_EOL = "lf";   // protocol.DEFAULT_EOL: a port's eol when nothing says otherwise
const isEol = (v) => EOL_CHOICES.some(([c]) => c === v);

function fillEolOptions(sel) {
  for (const [value, label] of EOL_CHOICES) {
    const o = document.createElement("option");
    o.value = value;
    o.textContent = label;
    sel.appendChild(o);
  }
}

let sendEol = "";
try {
  const saved = localStorage.getItem(EOL_KEY);
  if (isEol(saved)) sendEol = saved;
} catch { /* private mode */ }

function getEol() { return sendEol; }

function setEol(value) {
  sendEol = isEol(value) ? value : "";
  try {
    if (sendEol) localStorage.setItem(EOL_KEY, sendEol);
    else localStorage.removeItem(EOL_KEY);
  } catch { /* private mode */ }
}

// Spread into a /send or /cmd body: `{...eolField()}` adds nothing on "port default".
function eolField() { return sendEol ? { eol: sendEol } : {}; }

// ---- send mode per port ---------------------------------------------------------------
//
// cmd (seq + wait) only makes sense against a target speaking the monitor protocol; a plain
// console answers every line with a timeout. A pick is remembered per alias; a port never
// picked for defaults from whether it has answered `OK monitor` (state.portTarget).
const MODE_KEY = "mcuscope.cmdMode";
const MODE_CHOICES = ["cmd", "raw"];
// Null-prototyped for the same reason as state.portEol: the key is a port alias off the
// wire, and `cmdModes["constructor"]` on a plain object answers a function, which `??`
// happily accepts as a remembered mode.
const cmdModes = Object.create(null);
try {
  const saved = JSON.parse(localStorage.getItem(MODE_KEY));
  if (saved && typeof saved === "object") {
    for (const [k, v] of Object.entries(saved)) if (MODE_CHOICES.includes(v)) cmdModes[k] = v;
  }
} catch { /* private mode or hand-edited */ }

function getCmdMode(alias) {
  return cmdModes[alias] ?? (state.portTarget[alias] ? "cmd" : "raw");
}

function setCmdModeFor(alias, mode) {
  if (!MODE_CHOICES.includes(mode)) return;
  cmdModes[alias] = mode;
  try { localStorage.setItem(MODE_KEY, JSON.stringify(cmdModes)); } catch { /* private mode */ }
}

export { $, api, root, sidebar, intField, lineTick, isDecimalToken, splitTokens, pushBuffer,
         userText, writtenOut, offlineText, noteRowTick, tickAnchors, nearestX, portColor,
         BUFFER_MAX, BUFFER_SLACK, PLOT_CAP, PLOT_SLACK, downloadPath, navigates, saveBlob,
         getToken, backgroundToken, setToken, promptForToken, resetTokenPrompt,
         getEol, setEol, eolField, isEol, fillEolOptions, DEFAULT_EOL, getCmdMode, setCmdModeFor };

