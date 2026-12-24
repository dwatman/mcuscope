// style.css read as text: the sidebar buttons the narrow layout cannot honour (E-12), and the
// marker divider text that must shrink to an ellipsis (D-11). The stub has no layout; what
// these render as needs a real browser.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { webuiDir } from "./dom_stub.mjs";

const css = readFileSync(join(webuiDir(), "style.css"), "utf8");
const html = readFileSync(join(webuiDir(), "index.html"), "utf8");

// The body of `@media <query> {`, braces matched.
function mediaBody(query) {
  const start = css.indexOf(`@media ${query} {`);
  assert.ok(start >= 0, `no @media ${query}`);
  let depth = 0;
  for (let i = css.indexOf("{", start); i < css.length; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}" && --depth === 0) return [start, i + 1];
  }
  throw new Error("unbalanced @media block");
}
// [selector list, declarations] for each plain rule in `text`.
const rules = (text) => [...text.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)]
  .map((m) => [m[1].trim(), m[2]]);
const hides = (decl) => /display\s*:\s*none/.test(decl);

test("E-12: the narrow layout hides the collapse and expand buttons, and only the narrow layout", () => {
  const [a, b] = mediaBody("(max-width: 860px)");
  const narrow = rules(css.slice(a, b));
  for (const id of ["#collapseBtn", "#popoutBtn"]) {
    assert.ok(narrow.some(([sel, decl]) => sel.split(",").map((s) => s.trim()).includes(id) && hides(decl)),
      `${id} is clickable where the single column ignores it`);
  }
  const wide = rules(css.slice(0, a) + css.slice(b));
  assert.ok(!wide.some(([sel, decl]) => /#collapseBtn|#popoutBtn/.test(sel) && hides(decl)),
    "hidden in the wide layout too, where they work");
});

test("D-11: the marker divider can shrink and its text ends in an ellipsis", () => {
  const all = rules(css);
  const decl = (sel) => {
    const r = all.find(([s]) => s === sel);
    assert.ok(r, `no rule for ${sel}`);
    return r[1];
  };
  assert.match(decl(".ln.marker .divider"), /min-width\s*:\s*0/,
    "a flex item's min-width auto keeps it as wide as its text");
  const text = decl(".ln.marker .divider-text");
  assert.match(text, /min-width\s*:\s*0/);
  assert.match(text, /overflow\s*:\s*hidden/);
  assert.match(text, /text-overflow\s*:\s*ellipsis/);
});

test("the command bar wraps at every width, so it never widens the page", () => {
  const [a, b] = mediaBody("(max-width: 860px)");
  const r = rules(css.slice(0, a) + css.slice(b)).find(([sel]) => sel === ".cmd-row");
  assert.match(r[1], /flex-wrap\s*:\s*wrap/, "between 861 and about 911 px its controls did not fit");
});

test("the pane footer stays one line, so offering search older does not resize the pane", () => {
  const all = rules(css);
  const decl = (sel) => (all.find(([s]) => s === sel) || [])[1] || "";
  assert.match(decl(".term-footer"), /min-width\s*:\s*0/, "or the line widens the pane's grid and is cut off");
  assert.match(decl(".term-footer > *"), /white-space\s*:\s*nowrap/);
  assert.match(decl(".term-footer > *"), /flex\s*:\s*none/, "the pill and the button never shrink");
  assert.match(decl(".term-footer .spacer"), /flex\s*:\s*1\s+1\s+0/, "but the spacer still fills the line");
  for (const sel of [".term-footer .shown", ".term-footer .hint"]) {   // these give way, never the button
    assert.match(decl(sel), /flex\s*:\s*0\s+[1-9]\d*\s+auto/, sel);
    assert.match(decl(sel), /min-width\s*:\s*0/, sel);
    assert.match(decl(sel), /overflow\s*:\s*hidden/, sel);
    assert.match(decl(sel), /text-overflow\s*:\s*ellipsis/, sel);
  }
  assert.match(decl(".term-footer .older"), /padding-block\s*:\s*0/, "no taller than the pill");
});

test("a disconnected chip is not faded: opacity would trap its hover card under the toolbar", () => {
  for (const [sel, decl] of rules(css)) {
    if (!/\.chip(?![\w-])/.test(sel) || /::|button/.test(sel)) continue;
    assert.doesNotMatch(decl, /(?:^|[;\s])(?:opacity|filter|transform|isolation)\s*:/, sel);
  }
});

const declOf = (sel, text = css) => {
  const r = rules(text).find(([s]) => s === sel);
  assert.ok(r, `no rule for ${sel}`);
  return r[1];
};

// Measured in Chromium: at the 360 px default, pausing or zooming wrapped a head and moved the
// plot 56 px, so the second click of a double-click missed it.
test("what a pause or a zoom shows cannot re-wrap a chart's head or the CAN head", () => {
  const id = declOf(".plot-head .plot-id");
  assert.match(id, /flex\s*:\s*1 1 \d+px/, "a basis from its content moves with the content");
  assert.match(id, /min-width\s*:\s*0/);
  assert.match(id, /overflow\s*:\s*hidden/);
  assert.match(declOf(".can-head .can-id"), /flex\s*:\s*1 1 \d+px/);
  for (const sel of [".plot-head .pausebtn", ".can-head .pausebtn"]) {
    assert.match(declOf(sel), /min-width\s*:\s*\d+px/, "resume is wider than pause");
  }
  const head = html.match(/<div class="sub-head can-head">([\s\S]*?)<\/div>/)[1];
  assert.match(head, /^<div class="can-id">.*id="canPausedTag"/, "the paused tag sits in the fixed part");
});

test("no line of text can make the page wider than the window", () => {
  assert.match(declOf(".app"), /grid-template-columns\s*:\s*minmax\(0, 1fr\)/);
  const [a, b] = mediaBody("(max-width: 860px)");
  assert.match(declOf(".workspace", css.slice(a, b)), /minmax\(0, 1fr\) !important/);
  assert.match(declOf(".action-err #actionErrText"), /overflow-wrap\s*:\s*anywhere/, "a failure's reason is shown nowhere else");
});

test("a window too short for the panels scrolls instead of giving them no height", () => {
  const [a, b] = mediaBody("(max-height: 560px), (max-width: 600px) and (max-height: 900px)");
  const body = css.slice(a, b);
  assert.match(declOf("body", body), /overflow-y\s*:\s*auto/);
  assert.match(declOf(".workspace", body), /height\s*:\s*\d+px/);
});

test("a forced palette keeps the state and the trace colours drawn as a background", () => {
  const [a, b] = mediaBody("(forced-colors: active)");
  const body = css.slice(a, b);
  for (const sel of [".dot", ".swatch", ".dlane .gut .sw", ".plot-win button.on", ".seg button.on"]) {
    assert.ok(rules(body).some(([s, d]) => s.split(",").map((x) => x.trim()).includes(sel)
      && /forced-color-adjust\s*:\s*none/.test(d)), `${sel} vanishes under a contrast theme`);
  }
});
