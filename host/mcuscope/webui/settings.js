// Settings page (SPEC 9.1 / 3.3.1): edits the saved config file via GET/PUT /config/*.
// A dialog, matching the attach dialog's idiom exactly (same markup pattern, same CSS
// classes). Also owns the persistent "restart daemon to apply" badge in the status bar,
// since restart_required is carried on every /config response.

import { $, api, hooks, state, intField, getToken, setToken, resetTokenPrompt, downloadPath, navigates,
         MAX_BAUD, isEol, fillEolOptions, DEFAULT_EOL, userText, offlineText } from "./state.js";
import { reconnectStream } from "./api.js";
import { fmtBytes, STATUS_TIMEOUT_MS } from "./statusbar.js";
import { enterSubmits } from "./chrome.js";

let cfg = null;              // last config seen (GET or a save's own refresh)
let devicesCache = [];       // GET /devices, refreshed each time the dialog opens

function reportIfFailed(msg) { if (msg) hooks.reportError(msg); }

// ---- restart badge ------------------------------------------------------------------

function setBadge(restart) {
  const b = $("restartBadge");
  if (b) b.hidden = !restart;
}

// Bumped by every GET /config issued: only the newest read writes `cfg` and the badge, so an
// older answer landing late cannot put back a state the file has left.
let cfgGen = 0;

// Re-fetch the saved config (path/exists/sections/token_set/restart_required) and update
// the badge. Callers that also want the fresh fields re-rendered call the render* helpers
// themselves; this just keeps `cfg` and the badge current. Returns this read's answer, or null
// when it failed, even though `cfg` keeps the last known state for the badge.
let configError = null;   // why the last /config read failed, for the read-only banner

async function refreshConfig(signal) {
  const gen = ++cfgGen;
  try {
    const got = await api("GET", "/config", undefined, signal);
    if (gen === cfgGen) { cfg = got; setBadge(got.restart_required); }
    return got;
  } catch (e) {
    configError = e;
    return null;
  }
}

// The discovered devices, and the refusal when there is no list: an empty list is not "no
// devices" when the daemon could not enumerate them.
async function loadDevices(signal) {
  try {
    return { devices: (await api("GET", "/devices", undefined, signal)).devices || [], error: "" };
  } catch (e) {
    const why = e.name === "TimeoutError" ? "no reply from daemon" : e.message;
    return { devices: [], error: "could not list devices: " + why };
  }
}

// ---- unsaved edits ---------------------------------------------------------------------
//
// A section is dirty while its fields differ from what was last rendered into them (a render
// follows every successful save), so an edit typed back to the saved value is clean again.
// PlotJuggler applies as it changes and Sessions has no fields, so neither can hold unsaved
// typing. Read-only (daemon unreachable), only the token can be saved, so only it counts.

const SECTIONS = [
  { sec: "cfgSecServer", save: "cfgServerSave", name: "Server",
    read: () => [$("cfgHost").value, $("cfgPort").value] },
  { sec: "cfgSecStorage", save: "cfgStorageSave", name: "Storage",
    read: () => [$("cfgDbPath").value, $("cfgRetention").value, $("cfgMaxDb").value,
                 $("cfgMinSessions").value, $("cfgAutoSession").checked] },
  { sec: "cfgSecUpdate", save: "cfgUpdateSave", name: "Updates",
    read: () => [$("cfgUpdateCheck").checked] },
  { sec: "cfgSecToken", save: "cfgTokenSave", name: "Access token",
    read: () => [$("cfgToken").value] },
  { sec: "cfgSecPorts", save: "cfgPortsSave", name: "Ports", read: () => portsSnapshot() },
];
const PORTS = SECTIONS[4];
const cleanAs = new Map();   // section id -> its fields as last rendered
let readOnly = false;

function isDirty(s) {
  if (readOnly && s.sec !== "cfgSecToken") return false;
  return cleanAs.has(s.sec) && JSON.stringify(s.read()) !== cleanAs.get(s.sec);
}

function paintDirty(s) {
  const dirty = isDirty(s);
  $(s.sec).classList.toggle("dirty", dirty);
  $(s.save).classList.toggle("primary", dirty);
  $(s.save).textContent = dirty ? "Save *" : "Save";
}

function markClean(s) {
  cleanAs.set(s.sec, JSON.stringify(s.read()));
  paintDirty(s);
}

// The names of the sections holding unsaved edits, in dialog order.
export function dirtySections() {
  return SECTIONS.filter(isDirty).map((s) => s.name);
}

// With the daemon unreachable nothing but the browser-side token can be saved.
const DAEMON_CONTROLS = ["cfgServerSave", "cfgStorageSave", "cfgUpdateSave", "cfgPjSave",
                         "cfgPortsSave", "cfgPortAdd"];
// The fields those saves write, held with them: the dialog now opens before /config answers
// (SPEC 9.1), and anything typed into a live field meanwhile is overwritten by the render of
// the file's own values, with the section then reading clean. The token section is not here:
// it is browser-side and is most useful exactly when the daemon is unreachable.
const DAEMON_FIELDS = ["cfgHost", "cfgPort", "cfgDbPath", "cfgRetention", "cfgMaxDb",
                       "cfgMinSessions", "cfgAutoSession", "cfgUpdateCheck", "cfgPjEnabled",
                       "cfgPjDest"];
function setReadOnly(on) {
  readOnly = on;
  for (const id of DAEMON_CONTROLS) $(id).disabled = on;
  for (const id of DAEMON_FIELDS) $(id).disabled = on;
  // The port rows are rendered, so they are held control by control; a load re-renders them.
  for (const sel of ["input", "select", "button"]) {
    for (const el of $("cfgPortsBody").querySelectorAll(sel)) el.disabled = on;
  }
  SECTIONS.forEach(paintDirty);
}

// ---- render --------------------------------------------------------------------------

function renderMeta() {
  $("cfgPath").textContent = cfg.path + (cfg.exists ? "" : "  (not created yet - saving will create it)");
  $("cfgAuth").textContent = cfg.token_set ? "auth: token set" : "auth: token not set";
}

// ---- client access token (browser-side; the daemon's token is set at start) ----------

function renderToken() {
  $("cfgToken").value = getToken() || "";
  $("cfgToken").placeholder = getToken() ? "" : "(none stored)";
  $("cfgTokenNote").textContent = "";
  markClean(SECTIONS[3]);
}

// Store (or clear) the token this browser sends, re-arm the 401 prompt budget, and
// reconnect the stream so a previously failed page recovers without a reload.
function applyToken(value) {
  setToken(value);
  resetTokenPrompt();
  reconnectStream();
  renderToken();
  const note = $("cfgTokenNote");
  note.textContent = value ? "saved; reconnecting stream" : "cleared; reconnecting stream";
  setTimeout(() => { if (note.textContent.endsWith("reconnecting stream")) note.textContent = ""; }, 2500);
}

function renderServer() {
  $("cfgHost").value = cfg.server.host;
  $("cfgPort").value = cfg.server.port;
  $("cfgServerErr").textContent = "";
  markClean(SECTIONS[0]);
}

// The cap is stored in bytes but edited in MB: nobody wants to type 536870912, and a
// mistyped byte figure is exactly the way to set a cap far lower than intended.
const MB = 1024 * 1024;
// The saved cap and the whole MB it was rendered as. A cap that is not a whole MiB (a hand
// edit) is sent back as these bytes while the field still reads `mb`, not re-rounded.
let capShown = { mb: 0, bytes: 0 };

function renderStorage() {
  $("cfgDbPath").value = cfg.storage.db_path || "";
  $("cfgRetention").value = cfg.storage.retention_days;
  const bytes = cfg.storage.max_db_bytes || 0;
  capShown = { mb: bytes ? Math.max(1, Math.round(bytes / MB)) : 0, bytes };
  $("cfgMaxDb").value = capShown.mb;
  $("cfgMinSessions").value = cfg.storage.min_sessions;
  $("cfgAutoSession").checked = cfg.storage.auto_session !== false;
  $("cfgStorageErr").textContent = "";
  markClean(SECTIONS[1]);
  renderDbNow();
}

// The cap field's hint carries what the capture occupies now, so a cap is set against a real
// number instead of a guess; lines the cap has already trimmed are in its title.
const CAP_TITLE = "Past the cap the oldest lines are trimmed";
let dbNowGen = 0;   // only the newest fill writes; the read-only open bumps it too
async function renderDbNow() {
  const el = $("cfgDbNow");
  if (!el) return;
  const gen = ++dbNowGen;
  try {
    const s = await api("GET", "/status");
    if (gen !== dbNowGen) return;
    renderWarnings(s.config_warnings);
    // Content, not file size: the cap is enforced against db_content_bytes (SPEC 3.4).
    el.textContent = `0 = no cap; now ${fmtBytes(s.db_content_bytes)}`;
    const disk = fmtBytes(s.db_size_bytes);
    el.title = CAP_TITLE + (disk ? `; ${disk} on disk` : "")
      + (s.lines_trimmed ? `; ${s.lines_trimmed} trimmed so far` : "");
  } catch {
    if (gen !== dbNowGen) return;
    el.textContent = "0 = no cap";
    el.title = CAP_TITLE;
    renderWarnings(null);
  }
}

// What the daemon ignored when it loaded the config file (/status config_warnings, absent
// from an older daemon), one line each; hidden when there is none.
function renderWarnings(list) {
  const box = $("cfgWarnings");
  box.textContent = "";
  const warnings = Array.isArray(list) ? list : [];
  for (const w of warnings) {
    const li = document.createElement("li");
    li.textContent = String(w);
    box.appendChild(li);
  }
  box.hidden = !warnings.length;
}

// ---- update check (SPEC 3.6) ---------------------------------------------------------

// PlotJuggler stream (SPEC 3.7): the checkbox and destination drive the RUNTIME state
// immediately via PUT /plotjuggler; "Save as default" writes the config file too. The
// section renders from GET /plotjuggler, not the saved config, because the live state
// is what the controls change.
// Bumped by every open's GET and every apply: only the newest request writes the controls, so a
// GET answered after a toggle cannot put back the state from before it, even when a second toggle
// has brought the checkbox back to what it read when the GET left.
let pjGen = 0;

async function renderPj() {
  const err = $("cfgPjErr");
  err.textContent = "";
  // The GET lands after the dialog is open: each control takes the answer only while it still
  // reads what it did when the request left.
  const enabled = $("cfgPjEnabled").checked, dest = $("cfgPjDest").value;
  const gen = ++pjGen;
  try {
    const st = await api("GET", "/plotjuggler");
    if (gen !== pjGen) return;
    if ($("cfgPjEnabled").checked === enabled) $("cfgPjEnabled").checked = st.enabled;
    if ($("cfgPjDest").value === dest) $("cfgPjDest").value = st.dest;
  } catch (e) {
    if (gen === pjGen) err.textContent = e.message;
  }
}

async function applyPj() {
  const err = $("cfgPjErr");
  err.textContent = "";
  const gen = ++pjGen;
  try {
    const dest = $("cfgPjDest").value.trim();
    const enabled = $("cfgPjEnabled").checked;
    const st = await api("PUT", "/plotjuggler", { enabled, dest: dest || null });
    // Echo the daemon's answer, so a kept-previous dest (blank field) becomes visible; not
    // over a control changed while the PUT was out (that change sent a PUT of its own).
    if ($("cfgPjEnabled").checked === enabled) $("cfgPjEnabled").checked = st.enabled;
    if ($("cfgPjDest").value.trim() === dest) $("cfgPjDest").value = st.dest;
    return true;
  } catch (e) {
    if (gen !== pjGen) return false;   // a newer apply sent the whole state again
    err.textContent = e.message;
    // A refused change left the daemon on its old state; re-sync the checkbox so it
    // does not show a stream the daemon refused. The dest field keeps the user's
    // typing: reverting it would eat the value they are mid-correcting.
    const shown = $("cfgPjEnabled").checked;
    try {
      const st = await api("GET", "/plotjuggler");
      if (gen === pjGen && $("cfgPjEnabled").checked === shown) $("cfgPjEnabled").checked = st.enabled;
    } catch { /* daemon unreachable: the inline error already says so */ }
    return false;
  }
}

async function savePjDefault() {
  const btn = $("cfgPjSave"); const err = $("cfgPjErr");
  btn.disabled = true;
  const gen = openGen;
  try {
    if (!(await applyPj())) return;   // never save a state the daemon refused to run
    await putConfig("plotjuggler", {
      enabled: $("cfgPjEnabled").checked, dest: $("cfgPjDest").value.trim(),
    });
  } catch (e) {
    if (gen === openGen) err.textContent = e.message;
  } finally {
    btn.disabled = false;
  }
}

function renderUpdateCheck() {
  const box = $("cfgUpdateCheck");
  if (!box) return;
  box.checked = !cfg.update || cfg.update.check !== false;
  $("cfgUpdateErr").textContent = "";
  markClean(SECTIONS[2]);
  renderUpdateNow();
}

// What the daemon last learned, so the setting is not a black box: a check that is on but
// has never produced a result (env veto, offline, or simply too soon) says so.
let updateNowGen = 0;   // a render with checks off must not be overwritten by an older read
async function renderUpdateNow() {
  const el = $("cfgUpdateNow");
  if (!el) return;
  const gen = ++updateNowGen;
  if (!$("cfgUpdateCheck").checked) {
    el.textContent = "checks are off; the daemon makes no outbound request";
    return;
  }
  try {
    const s = await api("GET", "/status");
    if (gen !== updateNowGen) return;
    if (!s.update) {
      // Either nothing has run yet (the first check is seconds after startup) or the
      // environment veto is in force, which the daemon deliberately does not distinguish;
      // the checkbox hint's title names the veto.
      el.textContent = "not checked yet in this daemon run";
    } else if (s.update.available) {
      el.textContent = `${s.update.latest} is available (running ${s.version})`;
    } else {
      el.textContent = `${s.version} is the newest release (checked ${fmtWhen(s.update.checked_at)})`;
    }
  } catch {
    if (gen === updateNowGen) el.textContent = "";
  }
}

// ---- sessions (archive or delete a recorded run) -------------------------------------

function fmtWhen(ts) {
  return ts ? new Date(ts * 1000).toLocaleString() : "";
}

// A session `.db` export sent as a navigation: the daemon builds the whole copy before it
// answers (about 5 s for a 600k-line run), and until then the browser shows nothing, so a
// second click would build it twice. A build longer than the hold is reported by the
// browser's own download bar once it starts.
const EXPORT_HOLD_MS = 5000;
// path -> {end, views, timer}: performance.now() the hold ends (monotonic, so a clock step
// cannot stretch it), and every rendered [button, note] showing it. By path, not per button: a
// table re-render (a delete, a reopen) must not hand back a live button during the build.
const holds = new Map();

// A held or busy button is aria-disabled, not disabled: a browser drops the focus of a control
// it disables, so a keyboard user's next Tab would start over from the top of the page.
function setBusy(btn, on) { btn.setAttribute("aria-disabled", on ? "true" : "false"); }
const busy = (btn) => btn.getAttribute("aria-disabled") === "true";

function isHeld(path) { const h = holds.get(path); return !!h && h.end > performance.now(); }

// path -> every rendered button of a fetched download still out (the token path). Held until
// it is saved, with no note and no hold after: a re-rendered row must not start a second fetch.
const fetching = new Map();
function joinFetch(path, btn) {
  const views = fetching.get(path);
  if (views) { views.add(btn); setBusy(btn, true); }
}

// Brings every view of the path's hold up to date; the entry goes once the hold has ended.
function syncHold(path) {
  const h = holds.get(path);
  clearTimeout(h.timer);
  const left = h.end - performance.now();
  for (const [btn, note] of h.views) { setBusy(btn, left > 0); note.hidden = left <= 0; }
  if (left > 0) h.timer = setTimeout(() => syncHold(path), left);
  else holds.delete(path);
}

// Holds the path until `end` (0 releases it), adding [btn, note] to its views if given.
function holdPath(path, end, view) {
  const h = holds.get(path) || { views: new Set(), timer: null };
  h.end = end;
  if (view) h.views.add(view);
  holds.set(path, h);
  syncHold(path);
}

// `capture` is the state.captureGen the row was listed under (refuseStale).
function sessionRow(sess, capture) {
  const tr = document.createElement("tr");
  const running = sess.ended_ts === null;

  const nameTd = document.createElement("td");
  nameTd.textContent = userText(sess.name);
  if (sess.note) nameTd.title = userText(sess.note);
  const tags = [sess.auto ? "auto" : null, running ? "recording" : null].filter(Boolean);
  if (tags.length) {
    const tag = document.createElement("span");
    tag.className = "dim";
    tag.textContent = "  " + tags.join(", ");
    nameTd.appendChild(tag);
  }

  const whenTd = document.createElement("td");
  whenTd.textContent = fmtWhen(sess.started_ts);

  const linesTd = document.createElement("td");
  linesTd.textContent = sess.lines;

  const actTd = document.createElement("td");
  const exportBtn = document.createElement("button");
  exportBtn.type = "button"; exportBtn.className = "iconbtn"; exportBtn.textContent = "export";
  exportBtn.title = "download this run as a standalone capture database";
  // After the delete button, so no button moves under the pointer while it shows.
  const note = document.createElement("span");
  note.className = "dim"; note.setAttribute("role", "status"); note.hidden = true;
  note.textContent = "preparing download...";
  // downloadPath returns the failure message rather than reporting it: from here there is no
  // dialog to put it in, so it becomes the same chip flash every other background failure does.
  // The button is held until a fetched download is saved, so a double click downloads once. A
  // navigation is away before the daemon answers, so it is held EXPORT_HOLD_MS longer instead,
  // by path from the click: a re-render during the preflight must not hand back a live button.
  const download = (btn, path, name, label) => btn.addEventListener("click", async () => {
    if (busy(btn)) return;   // a row rendered during a hold or a fetch is busy too (holdPath, joinFetch)
    if (refuseStale(capture)) return;
    setBusy(btn, true);
    const nav = navigates(path);   // before the call, which decides in this same tick
    // Provisional, the longest the preflight can take plus the hold; made exact below.
    if (nav) holdPath(path, performance.now() + STATUS_TIMEOUT_MS + EXPORT_HOLD_MS, [btn, note]);
    else fetching.set(path, new Set([btn]));
    let away = false;
    try {
      const err = await downloadPath(path, name, label);
      reportIfFailed(err);
      away = !err;
    } finally {
      if (nav) holdPath(path, away ? performance.now() + EXPORT_HOLD_MS : 0);   // btn is a view
      else {
        for (const b of fetching.get(path)) setBusy(b, false);
        fetching.delete(path);
      }
    }
  });
  const dbPath = `/sessions/id:${sess.id}/export`;   // id: a bare number can be another's name
  download(exportBtn, dbPath, `${sess.name}.db`, "session export");
  if (isHeld(dbPath)) holdPath(dbPath, holds.get(dbPath).end, [exportBtn, note]);
  joinFetch(dbPath, exportBtn);

  const bundleBtn = document.createElement("button");
  bundleBtn.type = "button"; bundleBtn.className = "iconbtn"; bundleBtn.textContent = "bundle";
  bundleBtn.title = "download this run as a zip: capture db, lines, plot and CAN CSVs";
  const bundlePath = `/sessions/id:${sess.id}/bundle`;
  download(bundleBtn, bundlePath, "bundle.zip", "bundle export");
  joinFetch(bundlePath, bundleBtn);

  const delBtn = document.createElement("button");
  delBtn.type = "button"; delBtn.className = "iconbtn"; delBtn.textContent = "delete";
  delBtn.title = "delete this run's captured lines (not recoverable)";
  delBtn.addEventListener("click", () => deleteSession(sess, capture));

  actTd.append(exportBtn, bundleBtn, delBtn, note);
  tr.append(nameTd, whenTd, linesTd, actTd);
  return tr;
}

// A capture reset restarts the session ids, so a row listed before it would act on another run:
// nothing is sent, and the list is read again.
function refuseStale(capture) {
  if (capture === state.captureGen) return false;
  renderSessions().then(() => {
    const err = $("cfgSessionsErr");
    if (!err.textContent) err.textContent = "the capture was reset since this list was read; nothing was done, and the list is now current";
  });
  return true;
}

// Deleting the data is destructive and irreversible, so the confirm names the run and the
// number of lines rather than asking a generic "are you sure?".
async function deleteSession(sess, capture) {
  if (refuseStale(capture)) return;
  const err = $("cfgSessionsErr");
  err.textContent = "";
  if (!window.confirm(`Delete "${userText(sess.name)}" and its ${sess.lines} captured lines?\n\nThis cannot be undone.`)) return;
  const gen = sessionsGen;   // a fill started meanwhile (a reopen) owns the error line
  try {
    await api("DELETE", `/sessions/${sess.id}?data=true`);
    await renderSessions();
    renderDbNow();
  } catch (e) {
    if (gen === sessionsGen) err.textContent = e.message;
  }
}

let sessionsGen = 0;   // only the newest of overlapping fills writes the table
async function renderSessions() {
  const tbody = $("cfgSessionsBody");
  if (!tbody) return;
  const gen = ++sessionsGen, capture = state.captureGen;   // before the request: see refuseStale
  tbody.textContent = "";
  $("cfgSessionsErr").textContent = "";
  let sessions = [];
  try {
    sessions = (await api("GET", "/sessions?limit=50")).sessions || [];
  } catch (e) {
    if (gen === sessionsGen) $("cfgSessionsErr").textContent = e.message;
    return;
  }
  if (gen !== sessionsGen) return;
  if (!sessions.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4; td.className = "dim";
    td.textContent = "no sessions yet: the session button in the status bar starts one";
    tr.appendChild(td); tbody.appendChild(tr);
    return;
  }
  for (const sess of sessions) tbody.appendChild(sessionRow(sess, capture));
}

// One <select> per ports-table row, same idiom as the attach dialog's device dropdown:
// discovered devices plus a "custom..." free-text fallback so an unplugged/remote device
// can still be entered by path. A device with a by-id path gets a second, "bound" entry
// (the dialog's bind box, as a row): the saved value is whichever the user picked, never
// silently swapped for the other.
function buildDeviceSelect(current) {
  const sel = document.createElement("select");
  sel.className = "mini";
  let matched = false;
  for (const d of devicesCache) {
    const desc = d.description || d.vid_pid || "";
    const label = desc ? `${userText(d.device)}  -  ${userText(desc)}` : userText(d.device);
    const opt = document.createElement("option");
    opt.value = d.device;
    opt.textContent = label;
    if (opt.value === current) matched = true;
    sel.appendChild(opt);
    if (d.by_id) {
      const bound = document.createElement("option");
      bound.value = d.by_id;
      bound.textContent = label + "  (bound to this device)";
      if (bound.value === current) matched = true;
      sel.appendChild(bound);
    }
  }
  const custom = document.createElement("option");
  custom.value = "custom";
  custom.textContent = "custom...";
  sel.appendChild(custom);
  sel.value = matched ? current : "custom";
  return sel;
}

function addPortRow(pc) {
  pc = pc || { alias: "", device: "", serial_number: "", baud: 115200, autoconnect: false,
               identify: true };
  const tr = document.createElement("tr");

  const aliasTd = document.createElement("td");
  const aliasInput = document.createElement("input");
  aliasInput.className = "mini"; aliasInput.value = pc.alias || ""; aliasInput.placeholder = "board";
  aliasInput.setAttribute("aria-label", "alias");
  aliasTd.appendChild(aliasInput);

  const devTd = document.createElement("td");
  const devSel = buildDeviceSelect(pc.device || "");
  devSel.setAttribute("aria-label", "device");
  const devCustom = document.createElement("input");
  devCustom.className = "mini";
  devCustom.setAttribute("aria-label", "device path");
  devCustom.placeholder = "socket://host:port, /dev/ttyACM0, COM7";
  devCustom.value = devSel.value === "custom" ? (pc.device || "") : "";
  devCustom.style.display = devSel.value === "custom" ? "" : "none";
  devSel.addEventListener("change", () => {
    devCustom.style.display = devSel.value === "custom" ? "" : "none";
  });
  devTd.appendChild(devSel); devTd.appendChild(devCustom);

  const snTd = document.createElement("td");
  const snInput = document.createElement("input");
  snInput.className = "mini"; snInput.value = pc.serial_number || ""; snInput.placeholder = "(optional)";
  snInput.setAttribute("aria-label", "serial number");
  snTd.appendChild(snInput);

  const baudTd = document.createElement("td");
  const baudInput = document.createElement("input");
  baudInput.className = "mini"; baudInput.type = "number"; baudInput.min = "1";
  baudInput.value = pc.baud || 115200;
  baudInput.setAttribute("aria-label", "baud");
  baudTd.appendChild(baudInput);

  // GET /config reports every saved port's eol (a bad hand-written value already reads as the
  // loader's lf), so the row shows it and the save sends it back unchanged unless edited.
  const eolTd = document.createElement("td");
  const eolSel = document.createElement("select");
  eolSel.className = "mini";
  eolSel.setAttribute("aria-label", "line ending");
  fillEolOptions(eolSel);
  eolSel.value = isEol(pc.eol) ? pc.eol : DEFAULT_EOL;
  eolTd.appendChild(eolSel);

  const autoTd = document.createElement("td");
  const autoInput = document.createElement("input");
  autoInput.type = "checkbox"; autoInput.checked = !!pc.autoconnect;
  autoInput.setAttribute("aria-label", "autoconnect");
  autoTd.appendChild(autoInput);

  // Off, the daemon sends nothing on connect: a console that is not a monitor gets no ping.
  const idTd = document.createElement("td");
  const idInput = document.createElement("input");
  idInput.type = "checkbox"; idInput.checked = pc.identify !== false;
  idInput.setAttribute("aria-label", "identify");
  idTd.appendChild(idInput);

  const rmTd = document.createElement("td");
  const rmBtn = document.createElement("button");
  rmBtn.type = "button"; rmBtn.className = "iconbtn"; rmBtn.textContent = "remove";
  // Removing a row saves nothing until Save, which the section's dirty mark then says.
  rmBtn.addEventListener("click", () => { tr.remove(); paintDirty(PORTS); });
  rmTd.appendChild(rmBtn);

  tr.append(aliasTd, devTd, snTd, baudTd, eolTd, autoTd, idTd, rmTd);
  tr._fields = { aliasInput, devSel, devCustom, snInput, baudInput, eolSel, autoInput, idInput };
  tr._saved = pc.alias || null;   // the alias the file holds; null for a "+ port" row
  tr._initial = JSON.stringify(rowValues(tr));
  $("cfgPortsBody").appendChild(tr);
  return tr;
}

function rowValues(tr) {
  const f = tr._fields;
  return [f.aliasInput.value, f.devSel.value, f.devCustom.value, f.snInput.value,
          f.baudInput.value, f.eolSel.value, f.autoInput.checked, f.idInput.checked];
}

// The one row a save drops: a "+ port" row nobody has typed into.
function untouchedNewRow(tr) {
  return tr._saved === null && JSON.stringify(rowValues(tr)) === tr._initial;
}

function renderPortsTable() {
  const tbody = $("cfgPortsBody");
  tbody.textContent = "";
  for (const pc of cfg.ports || []) addPortRow(pc);
  $("cfgPortsErr").textContent = "";
  markClean(PORTS);
}

// The rows as typed, minus the rows a save drops, so an untouched "+ port" row is not an
// unsaved edit.
function portsSnapshot() {
  return Array.from($("cfgPortsBody").querySelectorAll("tr"))
    .filter((tr) => !untouchedNewRow(tr)).map(rowValues);
}

function rowDeviceValue(tr) {
  const f = tr._fields;
  return f.devSel.value === "custom" ? f.devCustom.value.trim() : f.devSel.value;
}

// An untouched "+ port" row is dropped; a row with no alias otherwise is refused, since saving
// without it would delete a saved port or lose what was typed. Everything else is sent as typed
// and the daemon applies the same validation the config loader does. Returns null once it has
// named a refusal in `err`, so the caller saves nothing.
function collectPorts(err) {
  const rows = Array.from($("cfgPortsBody").querySelectorAll("tr"));
  const ports = [];
  for (const tr of rows) {
    if (untouchedNewRow(tr)) continue;
    const f = tr._fields;
    const alias = f.aliasInput.value.trim();
    if (!alias) {
      err.textContent = tr._saved === null ? "a new port row has no alias"
        : `port "${userText(tr._saved)}": the alias is empty; use remove to delete a port`;
      return null;
    }
    const entry = { alias, autoconnect: f.autoInput.checked, identify: f.idInput.checked,
                    eol: f.eolSel.value };
    const device = rowDeviceValue(tr);
    if (device) entry.device = device;
    const serial_number = f.snInput.value.trim();
    if (serial_number) entry.serial_number = serial_number;
    // A dropped baud is not "leave it alone": the field is omitted from the PUT and the
    // daemon applies its own default (115200), so clearing the box used to save a silent
    // baud change on a 921600 port. Named like every other numeric field in this dialog.
    // Both bounds, mirroring ConfigPortEntry.baud (gt=0, le=MAX_BAUD): the upper one was
    // omitted, so an over-large baud reached the daemon and came back as a raw 422.
    const baud = intField(f.baudInput.value);
    if (!Number.isFinite(baud) || baud < 1 || baud > MAX_BAUD) {
      err.textContent = `port "${alias}": Baud must be 1-${MAX_BAUD}`;
      return null;
    }
    entry.baud = baud;
    ports.push(entry);
  }
  return ports;
}

// ---- save handlers ---------------------------------------------------------------------

// The config revision the open dialog's fields were loaded at, sent with every save so a file
// changed since (another tab, a hand edit) is refused with 409 rather than overwritten (SPEC
// 3.3.1). Moved on by each save's own answer only: a re-read after a save must not adopt a
// newer file that the other sections were never rendered from. Undefined from an older daemon,
// which JSON.stringify then leaves out of the body.
let revision;

// Saves run one at a time: a second fired while the first is out would carry the revision the
// first is about to replace, and get a 409 of its own making.
let putChain = Promise.resolve();
function putConfig(section, body) {
  const p = putChain.then(() => putConfigNow(section, body));
  putChain = p.catch(() => {});   // a refused save must not stop the ones queued behind it
  return p;
}

// A refusal propagates as the daemon wrote it: the 409 text already says to reload the file
// (SPEC 3.3.1), and a second instruction beside it in other words reads as a conflicting one.
// The fields are left as typed; closing the dialog asks before discarding them.
async function putConfigNow(section, body) {
  const gen = openGen;
  const answer = await api("PUT", `/config/${section}`, { ...body, revision });
  // Not into a dialog reopened meanwhile: its fields came from its own GET, which may predate
  // this save, and adopting the newer revision would let them overwrite it unrefused.
  if (gen === openGen && answer && answer.revision != null) revision = answer.revision;
  return answer;
}

// One section's PUT and what follows it; `onSaved` runs once the daemon accepted it. Afterwards
// the section is re-rendered from the re-read config, except:
// - in a dialog reopened meanwhile nothing is written: its own GET rendered it.
// - fields edited while the PUT was out keep that typing, unsaved against what was sent.
// - when the re-read fails the fields stay as typed (they are what was saved); `answer`'s
//   restart_required still raises the badge then.
async function saveSection(s, section, body, render, err, onSaved) {
  const btn = $(s.save);
  const gen = openGen, sent = JSON.stringify(s.read());
  btn.disabled = true;
  try {
    const answer = await putConfig(section, body);
    if (gen === openGen && onSaved) onSaved();
    const fresh = await refreshConfig();
    if (gen !== openGen) return;
    if (fresh && JSON.stringify(s.read()) === sent) { render(); return; }
    if (!fresh) {
      if (answer && answer.restart_required) setBadge(true);
      err.textContent = "saved; could not re-read the config";
    }
    cleanAs.set(s.sec, sent);
    paintDirty(s);
  } catch (e) {
    if (gen === openGen) err.textContent = e.message;
  } finally {
    btn.disabled = false;
  }
}

async function saveServer() {
  const err = $("cfgServerErr");
  err.textContent = "";
  const host = $("cfgHost").value.trim();
  const port = intField($("cfgPort").value);
  if (!host) { err.textContent = "Bind host is required"; return; }
  if (!Number.isFinite(port) || port < 1 || port > 65535) { err.textContent = "Port must be 1-65535"; return; }
  await saveSection(SECTIONS[0], "server", { host, port }, renderServer, err);
}

// config.py's storage bounds (RETENTION_DAYS_MAX, MIN_SESSIONS_MAX, MAX_DB_BYTES_MAX, all
// 2**63 - 1), which the loader and PUT /config/storage share: any value the file holds saves.
// `< 2 ** 63` is exact in a double where `<= 2 ** 63 - 1` is not.
const storageInt = (v, min) => Number.isFinite(v) && v >= min && v < 2 ** 63;

async function saveStorage() {
  const err = $("cfgStorageErr");
  err.textContent = "";
  const db_path = $("cfgDbPath").value.trim();
  const retention_days = intField($("cfgRetention").value);
  if (!storageInt(retention_days, 1)) {
    err.textContent = "Retention must be a whole number of days, 1 or more"; return;
  }
  // A cap is 0 (none) or at least 1 MiB, which any whole MB above 0 is.
  const capMb = intField($("cfgMaxDb").value);
  if (!storageInt(capMb * MB, 0)) {
    err.textContent = "Size cap must be a whole number of MB, 0 for none"; return;
  }
  const max_db_bytes = capMb === capShown.mb ? capShown.bytes : capMb * MB;
  const min_sessions = intField($("cfgMinSessions").value);
  if (!storageInt(min_sessions, 0)) {
    err.textContent = "Keep newest sessions must be a whole number, 0 or more"; return;
  }
  const body = { db_path, retention_days, max_db_bytes, min_sessions,
                 auto_session: $("cfgAutoSession").checked };
  await saveSection(SECTIONS[1], "storage", body, renderStorage, err, () => {
    capShown = { mb: capMb, bytes: max_db_bytes };
    renderSessions();   // a shorter retention may have deleted some
  });
}

async function saveUpdateCheck() {
  const err = $("cfgUpdateErr");
  err.textContent = "";
  await saveSection(SECTIONS[2], "update", { check: $("cfgUpdateCheck").checked },
                    renderUpdateCheck, err);
}

async function savePorts() {
  const err = $("cfgPortsErr");
  err.textContent = "";
  const ports = collectPorts(err);
  if (ports === null) return;
  await saveSection(PORTS, "ports", { ports }, renderPortsTable, err);
}

// ---- dialog open/close (mirrors the attach dialog in statusbar.js) -------------------

const dlg = $("settingsDlg");

let openGen = 0;   // a second click while the first open is loading supersedes it
async function openSettings() {
  const gen = ++openGen;
  // Open from the click, read-only until the answers land: opened after the awaits (up to
  // STATUS_TIMEOUT_MS), the dialog took focus from wherever the user had gone meanwhile.
  if (!dlg.hasAttribute("open")) {
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
    renderToken();   // live from the click: the load renders it again only while it is untouched
  }
  setReadOnly(true);
  $("cfgOffline").hidden = true;
  $("cfgPath").textContent = "loading...";
  // A deadline, so a daemon that accepts and never answers opens the read-only dialog
  // (SPEC 9.1) instead of nothing.
  const signal = AbortSignal.timeout(STATUS_TIMEOUT_MS);
  const [loaded, devices] = await Promise.all([refreshConfig(signal), loadDevices(signal)]);
  if (gen !== openGen) return;   // a later open, or a close, owns the dialog now
  // This open's own answers: an overlapping open's refresh may have landed after this one.
  if (loaded) cfg = loaded;
  devicesCache = devices.devices;
  // The token field is live while the rest loads; what was typed there meanwhile stays.
  const tokenTyped = isDirty(SECTIONS[3]);
  setReadOnly(!loaded);
  // The fields were held as the dialog opened, so the first of them could not take its focus. Only
  // while nothing has it: the user may be in the token field by now.
  if (loaded && (!document.activeElement || document.activeElement === document.body
      || document.activeElement === dlg)) $("cfgHost").focus();
  revision = loaded ? loaded.revision : undefined;
  if (!loaded) {
    // A fixed banner, not a line in the scrolling body: the reason nothing can be saved must
    // stay in view. No focus move either: this runs seconds after the click, on a dialog the
    // user may be typing in, and with the fields held a moved caret landed out of sight.
    $("cfgOffline").textContent = offlineText(configError)
      + ": settings are read-only; the access token still works";
    $("cfgOffline").hidden = false;
    $("cfgPath").textContent = "";
    $("cfgAuth").textContent = "";
    dbNowGen++;   // an earlier open's /status read must not fill this one
    renderWarnings(null);
    if (!tokenTyped) renderToken();   // entering a token is most useful when requests fail
    return;
  }
  renderMeta(); renderServer(); renderStorage(); renderPortsTable();
  if (!tokenTyped) renderToken();
  if (devices.error) $("cfgPortsErr").textContent = devices.error;
  renderUpdateCheck(); renderSessions(); renderPj();
}

// Escape and the x both come here, so unsaved edits are never dropped without asking.
function closeSettings() {
  const dirty = dirtySections();
  if (dirty.length && !window.confirm(`Close Settings and discard unsaved changes to ${dirty.join(", ")}?`)) return;
  openGen++;   // an open still loading must not fill a closed dialog
  if (typeof dlg.close === "function") dlg.close();
  else dlg.removeAttribute("open");
}

// Enter saves the section the field is in (PlotJuggler applies on change and has none).
function sectionSave(target) {
  const sec = target.closest ? target.closest(".cfg-sec") : null;
  const s = sec && SECTIONS.find((x) => x.sec === sec.id);
  return s ? $(s.save) : null;
}

export function initSettings() {
  $("settingsBtn").addEventListener("click", openSettings);
  $("setClose").addEventListener("click", closeSettings);
  dlg.addEventListener("cancel", (e) => { e.preventDefault(); closeSettings(); });
  $("cfgTokenSave").addEventListener("click", () => applyToken($("cfgToken").value.trim() || null));
  $("cfgTokenClear").addEventListener("click", () => applyToken(null));
  $("cfgServerSave").addEventListener("click", saveServer);
  $("cfgStorageSave").addEventListener("click", saveStorage);
  $("cfgUpdateSave").addEventListener("click", saveUpdateCheck);
  $("cfgPjEnabled").addEventListener("change", applyPj);
  $("cfgPjDest").addEventListener("change", applyPj);
  $("cfgPjSave").addEventListener("click", savePjDefault);
  $("cfgPortsSave").addEventListener("click", savePorts);
  $("cfgPortAdd").addEventListener("click", () => addPortRow());
  for (const s of SECTIONS) {
    $(s.sec).addEventListener("input", () => paintDirty(s));
    $(s.sec).addEventListener("change", () => paintDirty(s));
  }
  enterSubmits(dlg, sectionSave);
  refreshConfig();   // prime the restart badge before the dialog is ever opened
}

// Turn off, in `ports`, the reconnect of every other alias of `entry`'s device: at start the daemon
// attaches the first of two and refuses the rest, so a renamed port came back under its old name.
async function yieldTwins(ports, entry) {
  let devices = [];
  try { devices = (await api("GET", "/devices")).devices || []; } catch { /* compared as written */ }
  const keyOf = ({ device: named, serial_number: sn }) => {
    const com = /^(?:\\\\\.\\)?(com\d+)$/i.exec(named || "");   // as the daemon compares them
    const device = com ? com[1].toUpperCase() : named;
    const d = devices.find((x) => (sn ? x.serial_number === sn : device && (x.device === device || x.by_id === device)));
    return d ? d.device : sn ? "serial " + sn : device;
  };
  const key = keyOf(entry);
  if (!key || key.includes("://")) return;   // two connections to one URL are allowed
  ports.forEach((p, i) => {
    if (p.alias !== entry.alias && p.autoconnect && keyOf(p) === key) ports[i] = { ...p, autoconnect: false };
  });
}

// Called by the attach dialog's "reconnect automatically" checkbox after a successful runtime
// attach: merge (replace-by-alias) the newly attached port into the saved ports list and
// write it back. Best-effort: a failure here does not undo the runtime attach, it just
// means the config file was not updated, surfaced via the existing daemon-chip flash
// rather than a dedicated UI (this is a side effect of attach, not the primary action).
// `autoconnect` false is the box unticked on a port the file had it ticked for.
export async function saveAttachedPortToConfig(alias, device, baud, eol, serialNumber,
                                               identify = true, autoconnect = true) {
  try {
    const gen = ++cfgGen;   // a read like refreshConfig's: only the newest writes the badge
    const current = await api("GET", "/config");
    if (gen === cfgGen) setBadge(current.restart_required);
    const ports = [...(current.ports || [])];
    // The same values the attach itself used: saving a port that was just attached as crlf
    // and having it come back as lf on the next daemon start is the 2026-09-04 defect.
    const entry = { alias, baud, autoconnect, identify };
    if (device) entry.device = device;
    if (eol) entry.eol = eol;
    if (serialNumber) entry.serial_number = serialNumber;
    const at = ports.findIndex((p) => p.alias === alias);
    if (at < 0) ports.push(entry); else ports[at] = entry;
    if (autoconnect) await yieldTwins(ports, entry);
    await api("PUT", "/config/ports", { ports, revision: current.revision });
  } catch (e) {
    hooks.reportError("save to config failed: " + e.message);
    return;
  }
  // The badge only; a failed re-read is not a failed save.
  await refreshConfig();
}
