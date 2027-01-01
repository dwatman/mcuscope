// Minimal browser stand-ins so the web UI's ESM modules can be imported under `node --test`.
//
// The webui is plain ESM with no build step, but several modules touch the DOM at module
// scope (state.js takes document.documentElement, statusbar.js and settings.js resolve a
// <dialog> by id). installDom() must therefore run BEFORE the first dynamic import; the
// import statements in a test file are hoisted, so every test loads the UI with
// `await import(webuiUrl("..."))` instead.
//
// The fakes are deliberately thin: enough shape for the modules to load and for the pure
// logic to be driven end to end, not a DOM implementation. Where a real DOM would return
// null (querySelector with no match) these return a detached element instead, because the
// UI code assumes the elements declared in index.html exist and a null there would only
// test the stub. A `<select>` is the exception to "thin": it reads a value no option carries
// as "", as a browser does, and index.html's selects come with their static options.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

// pane.js is DOM-free, so it is safe to import statically here - before installDom().
import { newPaneModel } from "../../mcuscope/webui/pane.js";

const WEBUI = new URL("../../mcuscope/webui/", import.meta.url);

// URL of a webui module, for `await import(webuiUrl("api.js"))`.
export function webuiUrl(name) {
  return new URL(name, WEBUI).href;
}

export function webuiDir() {
  return fileURLToPath(WEBUI);
}

// The page's long one-shot timers (the 5 s "connection held" check, the reconnect backoff, a
// result's hide delay) must not hold the process open once the tests are done: node waits for
// each before it exits. Such a timer still fires while a test runs. A shorter one stays as it is,
// since a test may await it; one that awaits a long one is reported cancelled, so fake its clock.
const LONG_TIMER_MS = 1000;
const nodeSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => {
  const timer = nodeSetTimeout(fn, ms, ...args);
  return ms >= LONG_TIMER_MS ? timer.unref() : timer;
};

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...cs) { for (const c of cs) this.set.add(c); }
  remove(...cs) { for (const c of cs) this.set.delete(c); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) {
    const on = force === undefined ? !this.set.has(c) : !!force;
    if (on) this.set.add(c); else this.set.delete(c);
    return on;
  }
  get value() { return [...this.set].join(" "); }
}

class FakeStyle {
  setProperty(k, v) { this[k] = v; }
  removeProperty(k) { delete this[k]; }
  getPropertyValue(k) { return this[k] === undefined ? "" : String(this[k]); }
}

// A "2d context": every drawing call is a no-op, so digital.js can render its lanes.
function fakeContext() {
  const noop = () => {};
  return new Proxy({ canvas: null, fillStyle: "", strokeStyle: "", lineWidth: 1, font: "",
                     textAlign: "", textBaseline: "", globalAlpha: 1 }, {
    get(t, k) {
      if (k in t) return t[k];
      return noop;                       // beginPath, moveTo, stroke, fillText, ...
    },
    set(t, k, v) { t[k] = v; return true; },
  });
}

// Matches only what the UI actually uses: ".class", "tag", "#id" and "tag.class".
function selectorTest(sel) {
  const parts = sel.trim().split(/(?=[.#])/);
  return (el) => parts.every((p) => {
    if (p[0] === ".") return el.className.split(/\s+/).includes(p.slice(1));
    if (p[0] === "#") return el.id === p.slice(1);
    return el.tagName === p.toUpperCase();
  });
}

// index.html's `<select id>`s: id -> [[value attribute or null, text, selected], ...].
const SELECTS = new Map();
{
  const html = readFileSync(new URL("index.html", WEBUI), "utf-8");
  for (const [, attrs, body] of html.matchAll(/<select\b([^>]*)>([\s\S]*?)<\/select>/g)) {
    const id = /\bid="([^"]*)"/.exec(attrs);
    if (!id) continue;
    SELECTS.set(id[1], [...body.matchAll(/<option\b([^>]*)>([^<]*)<\/option>/g)].map(([, a, t]) => {
      const v = /\bvalue="([^"]*)"/.exec(a);
      return [v ? v[1] : null, t, /\bselected\b/.test(a)];
    }));
  }
}

let focusedEl = null;   // what focus() last took; document.activeElement reads it

export class FakeEl {
  constructor(tag = "div") {
    this.tagName = String(tag).toUpperCase();
    this.id = "";
    this.className = "";
    this.children = [];
    this.parentNode = null;
    this.style = new FakeStyle();
    this.classList = new FakeClassList();
    this.dataset = {};
    this.attrs = new Map();
    this.handlers = new Map();
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this._value = this.tagName === "OPTION" ? null : "";
    this._selOpt = null;     // SELECT: the option a value assignment picked
    this._blank = false;     // SELECT: a value no option carries was assigned since the last change
    this.title = "";
    this.href = "";
    this.download = "";
    this.clientWidth = 0;
    this.clientHeight = 300;
    this.offsetHeight = 0;
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this._text = "";
    if (this.tagName === "CANVAS") {
      this.width = 300; this.height = 150;
      const ctx = fakeContext(); ctx.canvas = this;
      this.getContext = () => ctx;
    }
  }

  // A browser's value rules for OPTION (the text when no value is set) and SELECT (the picked
  // option's value, "" once a value no option carries is assigned, else the last option marked
  // selected, else the first). Any change to a select's options re-runs the browser's
  // selectedness algorithm, which drops a blank pick.
  get value() {
    if (this.tagName === "OPTION") return this._value === null ? this.textContent : this._value;
    if (this.tagName !== "SELECT") return this._value;
    const opts = this.options;
    if (this._selOpt && opts.includes(this._selOpt)) return this._selOpt.value;
    if (this._blank) return "";
    const pick = opts.findLast((o) => o.selected) || opts[0];
    return pick ? pick.value : "";
  }
  set value(v) {
    if (this.tagName !== "SELECT") { this._value = v === undefined || v === null ? "" : String(v); return; }
    this._selOpt = this.options.find((o) => o.value === String(v)) || null;
    this._blank = !this._selOpt;
  }
  get options() { return this.descendants().filter((c) => c.tagName === "OPTION"); }
  _changed() { this._blank = false; }

  // Assigning textContent is the UI's "empty me" idiom, so it clears children too; reading it
  // back concatenates the subtree, which is how the CAN table assertions read rendered cells.
  set textContent(v) {
    this._text = v === undefined || v === null ? "" : String(v); this.children = []; this._changed();
  }
  get textContent() {
    if (!this.children.length) return this._text;
    return this.children.map((c) => c.textContent).join("");
  }

  appendChild(c) {
    this._text = "";
    // Appending a DocumentFragment splices its children in and leaves the fragment empty,
    // which is how render() gets one reflow per pane.
    if (c.tagName === "#DOCUMENT-FRAGMENT") {
      const kids = c.children;
      c.children = [];
      for (const k of kids) { k.parentNode = this; this.children.push(k); }
      this._changed();
      return c;
    }
    c.parentNode = this;
    this.children.push(c);
    this._changed();
    return c;
  }
  insertBefore(c, ref) {
    if (!ref) { this.appendChild(c); return c; }
    const after = this.children.splice(this.children.indexOf(ref));
    this.appendChild(c);
    this.children.push(...after);
    return c;
  }
  append(...cs) { for (const c of cs) this.appendChild(c); }
  replaceChildren(...cs) {
    this.children = []; this._text = ""; this._changed();
    for (const c of cs) this.appendChild(c);
  }
  remove() {
    const p = this.parentNode;
    if (!p) return;
    const i = p.children.indexOf(this);
    if (i >= 0) p.children.splice(i, 1);
    this.parentNode = null;
    p._changed();
  }

  get firstElementChild() {
    // <template>.content.firstElementChild is cloned for each terminal pane; there is no
    // markup here, so hand back an element rather than undefined.
    return this.children[0] || new FakeEl("div");
  }
  get content() {
    if (!this._content) this._content = new FakeEl("#document-fragment");
    return this._content;
  }

  descendants(out = []) {
    for (const c of this.children) { out.push(c); c.descendants(out); }
    return out;
  }
  querySelectorAll(sel) { return this.descendants().filter(selectorTest(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || new FakeEl("div"); }

  cloneNode(deep) {
    const c = new FakeEl(this.tagName);
    c.className = this.className;
    c.id = this.id;
    c._text = this._text;
    // Attributes travel with a clone, data-* among them (a template's channel buttons).
    c.dataset = { ...this.dataset };
    c.attrs = new Map(this.attrs);
    if (this.tagName === "OPTION") c._value = this._value;
    if (deep) for (const ch of this.children) c.appendChild(ch.cloneNode(true));
    return c;
  }

  addEventListener(type, fn) {
    if (!this.handlers.has(type)) this.handlers.set(type, []);
    this.handlers.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const a = this.handlers.get(type) || [];
    const i = a.indexOf(fn);
    if (i >= 0) a.splice(i, 1);
  }
  // Test-side trigger for a handler the UI registered.
  emit(type, ev = {}) { for (const fn of [...(this.handlers.get(type) || [])]) fn(ev); }

  setAttribute(k, v) { this.attrs.set(k, String(v)); }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  removeAttribute(k) { this.attrs.delete(k); }
  hasAttribute(k) { return this.attrs.has(k); }

  getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  closest(sel) {
    const match = selectorTest(sel);
    for (let el = this; el; el = el.parentNode) if (el.tagName && match(el)) return el;
    return null;
  }
  contains(n) { return n === this || this.descendants().includes(n); }
  // document.activeElement, for the UI code that moves focus only where the user has not.
  // Elements resolved by id are detached here, so a test asking about "focus inside this
  // dialog" appends the field to the dialog first, as index.html has it.
  focus() { focusedEl = this; }
  blur() { if (focusedEl === this) focusedEl = null; }
  setSelectionRange() {}   // caret parking (cmdbar history walk); nothing here observes it
  select() {}
  click() { this.emit("click", {}); }
  setPointerCapture() {}
  releasePointerCapture() {}
  scrollTo() {}
  showModal() { this.attrs.set("open", ""); }
  close() { this.attrs.delete("open"); }
}

// Install document / localStorage / matchMedia / timers and friends on globalThis.
// Returns the handles a test needs to drive or inspect the UI.
export function installDom() {
  const els = new Map();        // id -> element, so $("x") is stable across calls
  const byId = (id) => {
    if (!els.has(id)) {
      const opts = SELECTS.get(id);
      const el = new FakeEl(opts ? "select" : "div");
      el.id = id;
      for (const [value, text, selected] of opts || []) {
        const o = new FakeEl("option");
        if (value !== null) o.value = value;
        o.textContent = text;
        o.selected = selected;
        el.appendChild(o);
      }
      els.set(id, el);
    }
    return els.get(id);
  };

  const documentElement = new FakeEl("html");
  const body = new FakeEl("body");

  focusedEl = null;
  const doc = {
    documentElement,
    body,
    hidden: false,
    get activeElement() { return focusedEl || body; },   // as a browser reports it
    handlers: new Map(),
    getElementById: byId,
    createElement: (tag) => new FakeEl(tag),
    createDocumentFragment: () => new FakeEl("#document-fragment"),
    createTextNode: (t) => { const e = new FakeEl("#text"); e.textContent = t; return e; },
    querySelector: (sel) => body.querySelector(sel),
    querySelectorAll: (sel) => body.querySelectorAll(sel),
    elementFromPoint: () => null,
    addEventListener(type, fn) {
      if (!this.handlers.has(type)) this.handlers.set(type, []);
      this.handlers.get(type).push(fn);
    },
    removeEventListener() {},
    emit(type, ev = {}) { for (const fn of [...(this.handlers.get(type) || [])]) fn(ev); },
  };

  const store = new Map();
  const localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
    key: (i) => [...store.keys()][i] ?? null,
    get length() { return store.size; },
  };

  // Timers are captured, not armed: api.js, can.js and plots.js each start a repeating
  // interval at module scope, which would keep the test process alive forever. Tests invoke
  // the captured callbacks when they want a tick.
  const intervals = [];
  const frames = [];
  const sockets = [];
  const blobs = [];

  globalThis.document = doc;
  globalThis.window = globalThis;
  globalThis.localStorage = localStorage;
  globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {},
                                   addListener() {}, removeListener() {} });
  globalThis.location = { protocol: "http:", host: "127.0.0.1:8558",
                          href: "http://127.0.0.1:8558/", origin: "http://127.0.0.1:8558" };
  globalThis.getComputedStyle = () => new FakeStyle();
  globalThis.addEventListener = () => {};
  globalThis.removeEventListener = () => {};
  globalThis.prompt = () => null;
  globalThis.alert = () => {};
  globalThis.confirm = () => false;
  globalThis.requestAnimationFrame = (fn) => frames.push(fn);
  globalThis.cancelAnimationFrame = () => {};
  globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
  globalThis.clearInterval = () => {};
  globalThis.Blob = class FakeBlob {
    constructor(parts, opt) { this.parts = parts || []; this.type = (opt && opt.type) || ""; }
    text() { return Promise.resolve(this.parts.join("")); }
  };
  URL.createObjectURL = (b) => { blobs.push(b); return "blob:fake/" + blobs.length; };
  URL.revokeObjectURL = () => {};
  globalThis.WebSocket = class FakeWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.onopen = null; this.onmessage = null; this.onclose = null; this.onerror = null;
      sockets.push(this);
    }
    send() {}
    close() { this.readyState = 3; }
  };
  // uPlot is a vendored global in index.html. Charts only build when the canvas has a
  // non-zero width, which a FakeEl never has, so this exists to keep the reference valid.
  globalThis.uPlot = class FakeUplot {
    constructor(opts, data) { this.opts = opts; this.data = data; this.width = 0; this.series = opts.series; }
    setData(d) { this.data = d; }
    setSize() {}
    setCursor() {}
    destroy() {}
    valToPos() { return 0; }
  };
  globalThis.uPlot.paths = { stepped: () => () => null };
  // digital.js joins uPlot's "plots" cursor-sync group; keep the subscriber so a test can
  // publish into it, the way a hovered chart would.
  const syncSubs = [];
  globalThis.uPlot.sync = () => ({ sub: (s) => syncSubs.push(s), subs: syncSubs });

  // Run the queued animation frames, and any a frame queues, as the browser's next frames would.
  const runFrames = () => { while (frames.length) frames.shift()(); };
  return { document: doc, body, documentElement, byId, localStorage, store,
           intervals, frames, runFrames, sockets, blobs, syncSubs };
}

// A terminal pane that routeLiveRow / rebuild / render / flush can operate on, without
// index.html's <template>. The pane's own shape comes from the real constructor; what is
// left here is the fake elements, which are the stub's job and nobody else's.
export function makePane(over = {}) {
  const el = new FakeEl("div");
  const scrollEl = new FakeEl("div");
  const vlist = new FakeEl("div");
  scrollEl.appendChild(vlist);
  const els = {
    el, scrollEl, vlist,
    portSel: new FakeEl("select"),
    matchInput: new FakeEl("input"),
    pill: new FakeEl("span"),
    jumpBtn: new FakeEl("button"),
    shownEl: new FakeEl("span"),
    hintEl: new FakeEl("span"),
  };
  return { ...newPaneModel({ data: true }, els), ...over };   // every row shows, unless a test hides some
}

// index.html's pane template for createPane, which builds a real pane from it. Flattened, since
// createPane looks its elements up by class, and with each chip's channel (`data-ch`).
export function installPaneTpl(env) {
  const tpl = readFileSync(new URL("index.html", WEBUI), "utf8")
    .match(/<template id="paneTpl">([\s\S]*?)<\/template>/)[1];
  const root = new FakeEl("div");
  for (const m of tpl.matchAll(/<(\w+)[^>]*\bclass="([^"]+)"[^>]*>/g)) {
    const el = new FakeEl(m[1]);
    el.className = m[2];
    const ch = /\bdata-ch="(\w+)"/.exec(m[0]);
    if (ch) el.dataset.ch = ch[1];
    root.appendChild(el);
  }
  if (!root.children.some((el) => el.dataset.ch)) throw new Error("no channel chip in the pane template");
  env.byId("paneTpl").content.appendChild(root);
}

// Runs `fn` with every match of the pattern `source` costing `ms` on a faked performance.now and
// finding nothing, and returns how many there were. A pattern that really backtracks for `ms`
// costs the runner's own time, by an amount that differs 25-fold between machines.
export function withSlowRegex(source, ms, fn) {
  const { test, exec } = RegExp.prototype;
  const now = performance.now;
  let clock = now.call(performance), matches = 0;
  const slow = (real, none) => function (s) {
    if (this.source !== source) return real.call(this, s);
    matches += 1;
    clock += ms;
    return none;
  };
  performance.now = () => clock;
  RegExp.prototype.test = slow(test, false);
  RegExp.prototype.exec = slow(exec, null);
  try { fn(); } finally {
    Object.assign(RegExp.prototype, { test, exec });
    performance.now = now;
  }
  return matches;
}

// What elementFromPoint hits over a rendered terminal line: a cell inside the line's `.ln` div,
// which carries its row as terminal.js's render leaves it.
export function lineCell(row) {
  const ln = new FakeEl("div");
  ln.className = "ln " + (row.chan || "debug");
  ln.__row = row;
  return ln.appendChild(new FakeEl("span"));
}

// A capture row as the daemon serves it (SPEC 3.4 /lines).
export function makeRow(id, over = {}) {
  return { id, ts: 1000 + id * 0.001, port: "p1", chan: "debug", raw: "line " + id, ...over };
}

// Let queued microtasks and timer callbacks run.
export function tick(ms = 0) {
  return new Promise((r) => setTimeout(r, ms));
}
