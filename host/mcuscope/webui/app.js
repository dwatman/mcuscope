// MCUscope web UI (SPEC 9.1). Vanilla JS, no build step, no network fetches
// beyond this daemon. All API calls are root-relative so the page works unchanged
// whether it is served from 127.0.0.1 or across the LAN (bind mcuscoped to 0.0.0.0).

import { $, sidebar, state, hooks } from "./state.js";
import { initTheme } from "./theme.js";
import { refreshStatus, initStatusbar, flashDaemonError } from "./statusbar.js";
import { initSettings } from "./settings.js";
import { connectWs, setAuthFailed } from "./api.js";
import { canRows, canVisible, renderCan, initCan, setPaneFilter } from "./can.js";
import { initCmdBar } from "./cmdbar.js";
import { initPlots, resizePlots, scheduleResizeRedraw, applyHoverCursor, fillPlotMarkers } from "./plots.js";
import { filterPaneTo, focusFilter, initTerminal, showMoment } from "./terminal.js";
import { initExportDialog } from "./exportdlg.js";
import {
  CAN_CAP_DEFAULT, LAYOUT_KEY, SIDE_W_DEFAULT, clampSideW, nudgeCanCap, nudgeSideW, parseLayout, sideWidthFor,
} from "./layout.js";
import { setRadios, rovingRadios } from "./chrome.js";

// ---- cross-module hook wiring (breaks the plots<->digital and *->terminal cycles) ----
hooks.reapplyCursor = applyHoverCursor;   // digital panel hover re-projects the shared cursor
hooks.goToMoment = showMoment;            // a click on a chart or a lane moves the paused panes there
hooks.fillMarkers = fillPlotMarkers;       // a lane window reaching back needs the markers there too
hooks.authFailed = setAuthFailed;         // token prompt cancelled/exhausted: say so in the stream chip
hooks.reportError = flashDaemonError;     // e.g. a failed CSV export: flash the chip, reason in the strip
// Clicking a CAN id narrows a terminal pane to that id's raw frames. The hook goes this way
// round so the CAN table stays out of terminal.js's import graph.
setPaneFilter(filterPaneTo);

initTheme();
initStatusbar();

// ---- sidebar: section switch, collapse, resize (layout, no API) --------------------

const ws = $("workspace");

function setView(v) {
  sidebar.setAttribute("data-view", v);
  setRadios($("sideSeg"), (x) => x.dataset.view === v);
  // Plot charts sized to a hidden (0-width) container need a resize once shown.
  if (v !== "can") requestAnimationFrame(resizePlots);
  // The CAN timer skips work while hidden; repaint once on return so ages are current.
  if ((v === "can" || v === "both") && canRows.size) renderCan();
}
document.querySelectorAll("#sideSeg button").forEach((b) =>
  b.addEventListener("click", () => {
    setView(b.dataset.view);
    layout.view = b.dataset.view;
    saveLayout();
  }));
rovingRadios($("sideSeg"));

// The sidebar's view, width, expand, hide and CAN cap are remembered per browser, like the pane
// layout; layout.js validates what comes back, since localStorage is hand-editable and may
// have been written in a wider window.
const layout = (() => {
  try { return parseLayout(localStorage.getItem(LAYOUT_KEY)); } catch { return parseLayout(null); }
})();
function saveLayout() {
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout)); } catch { /* private mode */ }
}
function applySideWidth() {
  const w = sideWidthFor(layout, ws.clientWidth);
  const now = w === null ? SIDE_W_DEFAULT : w;
  ws.style.setProperty("--side-w", now + "px");
  // In px, like the value: without min and max a separator's range is 0..100.
  const r = $("resizer");
  r.setAttribute("aria-valuenow", String(now));
  r.setAttribute("aria-valuetext", now + " px");
  r.setAttribute("aria-valuemin", String(clampSideW(0, ws.clientWidth)));
  r.setAttribute("aria-valuemax", String(Math.max(now, clampSideW(Infinity, ws.clientWidth))));
  $("popoutBtn").textContent = layout.expanded ? "↔ restore" : "↔ expand";
}
sidebar.setAttribute("data-view", layout.view);
setRadios($("sideSeg"), (x) => x.dataset.view === layout.view);
if (layout.hidden) ws.classList.add("collapsed");
applySideWidth();
// A narrowed window re-clamps the sidebar (and re-derives the expanded share).
window.addEventListener("resize", applySideWidth);
function applyCanCap() {
  // No stored cap leaves the stylesheet's default (CAN_CAP_DEFAULT mirrors it).
  if (layout.canCap === null) sidebar.style.removeProperty("--can-h");
  else sidebar.style.setProperty("--can-h", layout.canCap + "%");
  const cap = layout.canCap === null ? CAN_CAP_DEFAULT : layout.canCap;
  const d = $("canPlotDivider");
  d.setAttribute("aria-valuenow", String(cap));
  d.setAttribute("aria-valuetext", "CAN table up to " + cap + " %");
}
applyCanCap();

// Each button hides the other, so focus follows to the one that undoes it; left on a hidden
// button it would drop to the page and a keyboard user would have to find the tab again.
$("collapseBtn").addEventListener("click", () => {
  ws.classList.add("collapsed");
  layout.hidden = true;
  saveLayout();
  $("reopenBtn").focus();
});
$("reopenBtn").addEventListener("click", () => {
  ws.classList.remove("collapsed");
  layout.hidden = false;
  saveLayout();
  $("collapseBtn").focus();
});
// Expand: widen the sidebar so the charts get more room; a second click restores the width
// it had before (the dragged one, else the default).
$("popoutBtn").addEventListener("click", () => {
  ws.classList.remove("collapsed");
  layout.hidden = false;
  layout.expanded = !layout.expanded;
  applySideWidth();
  saveLayout();
  requestAnimationFrame(resizePlots);
});

// The CSS var (--side-w/--can-h) is written immediately for smooth visual feedback while
// dragging; the expensive uPlot.setSize + lane repaint is coalesced to one per frame by
// scheduleResizeRedraw (plots.js), which the window resize handler shares.

const resizer = $("resizer");
let dragging = false;
let dragW = null;   // the width the drag last set, saved when it ends
resizer.addEventListener("pointerdown", (e) => {
  dragging = true; resizer.classList.add("drag"); resizer.setPointerCapture(e.pointerId);
});
resizer.addEventListener("pointermove", (e) => {
  if (!dragging) return;
  // Leave room for the terminal's 320px min column and the 6px divider, or the grid
  // overflows the viewport and the page scrolls sideways.
  dragW = clampSideW(ws.getBoundingClientRect().right - e.clientX, ws.clientWidth);
  ws.style.setProperty("--side-w", dragW + "px");
  scheduleResizeRedraw();
});
function endResizerDrag(e) {
  resizer.classList.remove("drag");
  try { resizer.releasePointerCapture(e.pointerId); } catch { /* not captured */ }
  if (dragging && dragW !== null) {
    // A dragged width is an explicit choice, so it ends the expanded state.
    layout.sideW = dragW;
    layout.expanded = false;
    applySideWidth();
    saveLayout();
  }
  dragging = false; dragW = null;
}
// pointercancel (touch taken over by a scroll or system gesture) and lostpointercapture end
// the drag too; one ending twice is harmless, the second finds nothing dragging.
for (const t of ["pointerup", "pointercancel", "lostpointercapture"]) resizer.addEventListener(t, endResizerDrag);
// The keyboard equivalent of a drag: Left/Right by 20 px, Shift for 100.
resizer.addEventListener("keydown", (e) => {
  const cur = sideWidthFor(layout, ws.clientWidth);
  const w = nudgeSideW(cur === null ? SIDE_W_DEFAULT : cur, e.key, e.shiftKey, ws.clientWidth);
  if (w === null) return;
  e.preventDefault();
  layout.sideW = w;
  layout.expanded = false;
  applySideWidth();
  saveLayout();
  scheduleResizeRedraw();
});
resizer.addEventListener("dblclick", () => {
  layout.sideW = null;
  layout.expanded = false;
  applySideWidth();
  saveLayout();
  scheduleResizeRedraw();
});

// In "both" mode a horizontal divider resizes CAN vs Plots (mirrors #resizer). The element
// is display:none outside both mode, so these handlers are inert there and attach freely.
const canPlotDivider = $("canPlotDivider");
const sideBody = document.querySelector(".side-body");
let cpDragging = false;
let cpCap = null;   // the cap the drag last set, as a percent of the sidebar body
canPlotDivider.addEventListener("pointerdown", (e) => {
  cpDragging = true; canPlotDivider.classList.add("drag"); canPlotDivider.setPointerCapture(e.pointerId);
});
canPlotDivider.addEventListener("pointermove", (e) => {
  if (!cpDragging) return;
  const rect = sideBody.getBoundingClientRect();
  const h = Math.max(40, Math.min(e.clientY - rect.top, rect.height - 80));
  // A percent, not pixels, so the cap still means the same split in a shorter window.
  cpCap = rect.height > 0 ? Math.min(95, Math.max(5, Math.round((h / rect.height) * 1000) / 10)) : null;
  sidebar.style.setProperty("--can-h", h + "px");
  scheduleResizeRedraw();
});
function endDividerDrag(e) {
  canPlotDivider.classList.remove("drag");
  try { canPlotDivider.releasePointerCapture(e.pointerId); } catch { /* not captured */ }
  if (cpDragging && cpCap !== null) {
    layout.canCap = cpCap;
    applyCanCap();
    saveLayout();
  }
  cpDragging = false; cpCap = null;
}
for (const t of ["pointerup", "pointercancel", "lostpointercapture"]) canPlotDivider.addEventListener(t, endDividerDrag);
// The keyboard equivalent of a drag: Up/Down by 5 percent, Shift for 20.
canPlotDivider.addEventListener("keydown", (e) => {
  const cap = nudgeCanCap(layout.canCap === null ? CAN_CAP_DEFAULT : layout.canCap, e.key, e.shiftKey);
  if (cap === null) return;
  e.preventDefault();
  layout.canCap = cap;
  applyCanCap();
  saveLayout();
  scheduleResizeRedraw();
});
canPlotDivider.addEventListener("dblclick", () => {
  layout.canCap = null;
  applyCanCap();
  saveLayout();
  scheduleResizeRedraw();
});

// ---- keyboard shortcuts (SPEC 9.1) --------------------------------------------------
//
// Three keys, none of them taken from a field being typed in or from an open dialog. Space acts
// only with nothing focused: on a focused button it is that button's own key, and in a
// scrollback it pages.
let keyed = null;   // the control the keyboard is on; a mouse click focuses one too, and leaves Space free
document.addEventListener("focusin", (e) => { keyed = e.target; });
document.addEventListener("click", (e) => { if (e.detail) keyed = null; });

// Whether the button the keyboard was on went away (hidden, disabled, its row rebuilt), which drops
// the focus to the page: the next Space was meant for it. Asked once, so a second press pauses.
function buttonLost() {
  const el = keyed;
  keyed = null;
  return !!el && el.tagName === "BUTTON" && (!el.isConnected || el.disabled
    || (el.checkVisibility ? !el.checkVisibility() : el.hidden));
}

document.addEventListener("keydown", (e) => {
  if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  if ([...document.querySelectorAll("dialog")].some((d) => d.hasAttribute("open"))) return;
  const at = document.activeElement;
  if (at && (["INPUT", "TEXTAREA", "SELECT"].includes(at.tagName) || at.isContentEditable)) return;
  if (e.key === "/") focusFilter();
  else if (e.key === ":") $("cmdInput").focus();
  else if (e.key === " " && !e.shiftKey && (!at || at === document.body)) {
    if (!e.repeat && !buttonLost()) $("pauseAllBtn").click();
  } else return;
  e.preventDefault();
});

// ---- boot --------------------------------------------------------------------------

initCmdBar();
initCan();
initPlots();
initTerminal();
initSettings();
initExportDialog();
// Open the socket first and queue live rows, then backfill and merge, so lines arriving
// between the /lines snapshot and the subscription are not lost (see api.js).
connectWs();
refreshStatus();
// Both polls idle in a hidden tab (nobody is looking at the status bar); the visibilitychange
// handler below refreshes immediately on return so the bar never shows stale state.
setInterval(() => { if (!document.hidden) refreshStatus(); }, 5000);   // port/version state changes rarely
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  refreshStatus();
  // The CAN timer also idles while hidden; repaint once so ages/counts are current.
  if (canVisible() && canRows.size) renderCan();
});
