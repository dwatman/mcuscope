import { HIDDEN_KEY, SESSION_WINDOW, WINDOWS_KEY, parseHidden, parseWindows } from "./layout.js";
import { windowSecs } from "./timewindow.js";

// ---- chart chrome: the colour store and the shared window selector -------------------
//
// The analog charts and the digital lanes share a colour palette, a native colour picker
// with a documented Firefox workaround, and a window selector. Here rather than
// in state.js, which every module reads, so colour persistence is not filed beside the
// auth token's retry budget.

const PLOT_WINDOWS = [[5, "5s"], [30, "30s"], [300, "5m"], [3600, "1h"], [SESSION_WINDOW, "session"]];
// What a chart, the digital panel and the history seed all come up showing. Shared so
// the seed pulls the span the UI is about to draw, rather than its own guess at it.
export const PLOT_WINDOW_DEFAULT = 30;
const PLOT_COLORS = ["#46c8d8", "#e0a458", "#b48ce8", "#5bd18b",
                     "#ef7a5e", "#6fb2ff", "#d888c0", "#c7d05b"];
// One store, keyed by channel/lane name and shared by both panels, so a name keeps its colour
// across ports. Effective colour = saved override, else the name's palette slot; only an
// override survives a reload, since slots go by first sight in this page (colorFor).
// Null-prototyped, like PLOT_TYPES in plots.js: the keys are device-supplied channel names,
// and SPEC 2.5's name grammar admits `toString` and `constructor`, which on a plain object
// would answer colorFor with an inherited function (a stroke value canvas silently ignores,
// so the lane draws in whatever colour the previous lane left) and made
// saveColor("__proto__", ...) a silent no-op. Only `#rrggbb` values load, the one form the
// picker writes, because localStorage is hand-editable and a canvas ignores a stroke it cannot
// parse (the lane then draws in whatever colour the previous lane left).
const COLOR_KEY = "mcuscope.colors";
function loadColors() {
  const store = Object.create(null);
  let parsed;
  try { parsed = JSON.parse(localStorage.getItem(COLOR_KEY) || "{}"); } catch { return store; }
  if (typeof parsed !== "object" || parsed === null) return store;
  for (const k of Object.keys(parsed)) {
    if (typeof parsed[k] === "string" && /^#[0-9a-f]{6}$/i.test(parsed[k])) store[k] = parsed[k];
  }
  return store;
}
const savedColors = loadColors();
export function saveColor(name, color) {
  savedColors[name] = color;
  try { localStorage.setItem(COLOR_KEY, JSON.stringify(savedColors)); } catch { /* private mode */ }
}
// Palette slots are handed out here, per name on first sight, rather than by each caller's own
// index: that index restarted in every chart and in the lanes, so a chart's first channel and
// the first digital lane were the same teal. Bounded against a device rotating names.
const paletteSlots = new Map();
const PALETTE_NAMES_MAX = 512;
let nextSlot = 0;
export function colorFor(name) {
  if (savedColors[name]) return savedColors[name];
  let slot = paletteSlots.get(name);
  if (slot === undefined) {
    if (paletteSlots.size >= PALETTE_NAMES_MAX) paletteSlots.clear();
    slot = nextSlot++ % PLOT_COLORS.length;
    paletteSlots.set(name, slot);
  }
  return PLOT_COLORS[slot];
}

// Normalise a colour string to a 6-digit hex for the <input type=color> picker (which
// rejects anything else); shared by the analog swatches and the digital lane swatches.
export function rgbToHex(c) { return c && c[0] === "#" ? c.slice(0, 7) : "#46c8d8"; }

// Open a native colour picker. The input must be IN the document: Chromium happily opens
// the dialog for a detached <input type=color>, but Firefox drives it from the element's
// layout frame, which a detached element does not have - so clicking a swatch there did
// nothing at all, with no picker and no error. Hidden rather than visible, and removed
// once the picker commits or the element loses focus.
export function openColorPicker(value, onInput, onChange) {
  const inp = document.createElement("input");
  inp.type = "color";
  inp.value = value;
  inp.style.cssText = "position:fixed;left:0;top:0;opacity:0;pointer-events:none";
  // An opacity:0 input is still focusable, so without this a leaked one lands at the top
  // of the tab order.
  inp.tabIndex = -1;
  document.body.appendChild(inp);
  const drop = () => {
    window.removeEventListener("focus", drop);
    if (inp.parentNode) inp.remove();
  };
  inp.oninput = () => onInput(inp.value);
  inp.onchange = () => { onChange(inp.value); drop(); };
  // Firefox fires neither on cancel; blur is the reliable "picker went away" signal.
  inp.onblur = drop;
  // ...except that neither showPicker() nor .click() moves focus to the input, so a
  // cancelled picker (Esc) fired no change and no blur and left the element in the
  // document forever, one per cancel. Focus returning to the window says the dialog closed.
  window.addEventListener("focus", drop);
  if (inp.showPicker) { try { inp.showPicker(); return; } catch { /* fall through */ } }
  inp.click();
}

// Which channels and lanes are switched off, per browser (SPEC 9.2). `kind` is "charts" or
// "lanes"; the key names the port and stream as well as the channel, so a name hidden on one
// board stays shown on another. Capped, since a solo hides a whole device-named set at a click.
const HIDDEN_MAX = 1000;
// Keys whose last write failed: what is stored there is older than what this page holds.
const refused = new Set();
function store(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); refused.delete(key); } catch { refused.add(key); }
}
let hidden = parseHidden(null);
// Read again before each write too: another tab may have stored its own since, and a write of
// what this one loaded would undo it.
function readHidden() {
  if (refused.has(HIDDEN_KEY)) return;
  try {
    const raw = localStorage.getItem(HIDDEN_KEY);
    if (raw !== null) hidden = parseHidden(raw);
  } catch { /* private mode: this page's own stand */ }
}
readHidden();
export function isHidden(kind, key) { return hidden[kind].has(key); }
// `entries` is [key, shown] for every row the click may have moved.
export function saveShown(kind, entries) {
  readHidden();
  const set = hidden[kind];
  for (const [key, shown] of entries) {
    if (shown) set.delete(key); else set.add(key);
  }
  for (const key of set) { if (set.size <= HIDDEN_MAX) break; set.delete(key); }
  store(HIDDEN_KEY, { charts: [...hidden.charts], lanes: [...hidden.lanes] });
}

// Every selector built so far -> {onSelect, secs, chip}. A shift-click drives them all,
// which is what makes "set the window everywhere" one click instead of one per chart plus
// one for the lanes; it is kept here so neither panel has to know the other has a selector.
const windowGroups = new Map();
// The last shift-clicked span: a group state, so a chart created later (a new stream, after
// clear-all or a capture reset, both of which keep it, as they keep the pause-all latch) takes it.
// Remembered per browser with each panel's own plain click, which a shift-click replaces.
const parseStoredWindows = (raw) =>
  parseWindows(raw, PLOT_WINDOWS.map(([secs]) => secs), PLOT_WINDOW_DEFAULT);
let windows = parseStoredWindows(null);
function readWindows() {   // before each write too, as readHidden
  if (refused.has(WINDOWS_KEY)) return;
  try {
    const raw = localStorage.getItem(WINDOWS_KEY);
    if (raw !== null) windows = parseStoredWindows(raw);
  } catch { /* private mode */ }
}
readWindows();
export function panelWindow(key) { return windows.own[key] ?? windows.group; }
// The widest span any panel may come up with: what the history seed asks for.
// `now` (epoch seconds) is where a whole-session span ends.
export function widestWindow(starts = [], now = 0) {
  return Math.max(...[windows.group, ...Object.values(windows.own)].map((w) => windowSecs(w, starts, now)));
}
// Whether any panel is remembered with a whole-session span.
export function showsSession() { return [windows.group, ...Object.values(windows.own)].includes(SESSION_WINDOW); }
function saveWindow(key, secs, all) {
  readWindows();
  if (all) { windows.group = secs; windows.own = Object.create(null); }
  else if (key === null) return;
  else if (secs === windows.group) delete windows.own[key];
  else windows.own[key] = secs;
  store(WINDOWS_KEY, windows);
}

// The shared drag zoom's chip text, or null while there is none. A selector whose surface is
// frozen on the zoom shows it in place of a lit span, since no span button is what that surface
// draws; a surface live under a standing zoom (a chart born after one surface resumed) follows
// its own span, and its selector says so.
let zoomText = null;
// plots.js owns the zoom (onZoomControls): `leave` drops it and keeps the freeze, `exit` also
// resumes. Registered rather than imported, since digital.js reaches these through here.
let zoomLeave = () => {};
let zoomExit = () => {};
export function onZoomControls({ leave, exit }) { zoomLeave = leave; zoomExit = exit; }
export function leaveZoom() { zoomLeave(); }
export function exitZoom() { zoomExit(); }

// Shared window selector for both the analog chart heads and the digital head.
// `current` is the selected seconds; `onSelect(secs, event)` fires on click; `onZoom()` says
// whether the surface draws a standing zoom (it is frozen). Picking a span also leaves a drag
// zoom, since the span is then what the panel should draw; the freeze stays, which is the pause
// button's to lift. The zoom's chip is `win.zoomChip`, for the caller to place beside the title: in
// the selector it widened the controls, which wrapped and moved the plot. `key` names the panel its picks are remembered under (panelWindow).
export function buildWindowButtons(current, onSelect, onZoom = () => true, key = null) {
  const win = document.createElement("div");
  win.className = "plot-win";
  win.setAttribute("role", "radiogroup");
  win.setAttribute("aria-label", "Time window");
  const group = { onSelect, onZoom, secs: current, chip: null };
  for (const [secs, label] of PLOT_WINDOWS) {
    const b = document.createElement("button");
    b.setAttribute("role", "radio");
    b.textContent = label;
    b.dataset.secs = String(secs);
    b.title = (secs === SESSION_WINDOW ? "Show everything since the session started" : `Show the last ${label}`)
      + "; shift-click to set every chart and the digital lanes";
    b.addEventListener("click", (e) => {
      saveWindow(key, secs, !!(e && e.shiftKey));
      const hit = e && e.shiftKey ? [...windowGroups.values()] : [group];
      for (const g of hit) { g.secs = secs; g.onSelect(secs, e); }
      zoomLeave();
      paintWindowGroups();
    });
    win.appendChild(b);
  }
  const chip = document.createElement("button");
  chip.className = "zoom";
  chip.hidden = true;
  chip.title = "Zoomed to the dragged range, with every chart and the lanes paused on it. "
    + "Click to return to the window, still paused (a double-click on a chart also resumes)";
  chip.addEventListener("click", () => { zoomLeave(); paintWindowGroups(); });
  win.zoomChip = chip;
  group.chip = chip;
  rovingRadios(win);
  windowGroups.set(win, group);
  paintWindowGroup(win, group);
  return win;
}

function paintWindowGroup(win, g) {
  const zoomed = zoomText !== null && g.onZoom();
  g.chip.hidden = !zoomed;
  if (zoomed) g.chip.textContent = zoomText + " ×";
  setRadios(win, (b) => !zoomed && Number(b.dataset.secs) === g.secs);   // on the zoom, no span is lit
}

// Also a surface's pause or resume: whether it draws a standing zoom follows its freeze.
export function paintWindowGroups() {
  for (const [win, g] of windowGroups) paintWindowGroup(win, g);
}

// Show the zoom chip on every selector frozen on it (text), or take it away and relight each
// span (null).
export function showZoom(text) {
  zoomText = text;
  paintWindowGroups();
}

// Clear-all destroys a chart's DOM; without this its onSelect would keep taking shift-clicks
// and writing the window onto a chart object that is no longer drawn.
export function dropWindowButtons(win) { windowGroups.delete(win); }

// ---- segmented controls and dialogs: keyboard behaviour shared by every module ----------

// A role="radiogroup" of buttons: `on` class, aria-checked and a roving tabindex, so the group
// is one tab stop landing on the checked button (else the first usable one). Every place that
// changes a group's selection paints it through here, or the tab stop goes stale.
export function setRadios(group, isOn) {
  const all = [...group.querySelectorAll("button")];
  let stop = null;
  for (const b of all) {
    const on = !!isOn(b);
    b.classList.toggle("on", on);
    b.setAttribute("aria-checked", on ? "true" : "false");
    b.tabIndex = -1;
    if (on && stop === null && !b.disabled && !b.hidden) stop = b;
  }
  stop = stop || all.find((b) => !b.disabled && !b.hidden);
  if (stop) stop.tabIndex = 0;
}

// Arrow keys move to the neighbouring usable button and select it, wrapping at either end, as
// native radios do. Click first, then focus: a click handler may move focus (cmd/raw focuses
// the command input), and the keyboard user is still in the group.
const ARROW_STEP = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 };
export function rovingRadios(group) {
  group.addEventListener("keydown", (e) => {
    const step = ARROW_STEP[e.key];
    if (!step) return;
    const items = [...group.querySelectorAll("button")].filter((b) => !b.disabled && !b.hidden);
    if (!items.length) return;
    e.preventDefault();
    const at = items.indexOf(e.target);
    const next = items[at < 0 ? 0 : (at + step + items.length) % items.length];
    next.click();
    next.focus();
  });
}

// Enter in a dialog presses its primary button: `pick(target)` names the button, or null for
// none. Never from a textarea (Enter is a newline there) or a button or link (Enter already
// activates that one, and Cancel must not submit).
export function enterSubmits(dlg, pick) {
  dlg.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing || e.defaultPrevented) return;
    const t = e.target;
    if (!t || t.tagName === "TEXTAREA" || t.tagName === "BUTTON" || t.tagName === "A") return;
    const btn = pick(t);
    if (!btn || btn.disabled) return;
    e.preventDefault();
    btn.click();
  });
}

// Alt-click (or Shift+Enter) on a channel/lane name: show only that one, or show them all
// again when it is already the only one shown. A 12-channel stream otherwise needs 11 clicks
// to look at one and 11 more to get back. Returns the new show map; nothing is mutated here,
// so the two callers (analog legend, lane gutter) apply it their own way.
export function soloShow(names, showMap, name) {
  const shown = names.filter((n) => showMap.get(n));
  const sole = shown.length === 1 && shown[0] === name;
  return new Map(names.map((n) => [n, sole || n === name]));
}
