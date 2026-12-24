// style.css and index.html, read as text: the contrast the theme promises and the accessible
// names the dialogs carry. Nothing here needs a DOM; a stub could not compute a colour anyway.

import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { webuiDir } from "./dom_stub.mjs";

const css = readFileSync(join(webuiDir(), "style.css"), "utf8");
const html = readFileSync(join(webuiDir(), "index.html"), "utf8");

function themeVars(name) {
  const block = css.split(`:root[data-theme="${name}"] {`)[1].split("}")[0];
  return Object.fromEntries([...block.matchAll(/--([\w-]+):\s*([^;]+);/g)].map((m) => [m[1], m[2].trim()]));
}
function lum(hex) {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((x) => (x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4));
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
}
function ratio(a, b) {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

for (const theme of ["light", "dark"]) {
  test(`${theme}: faint text passes AA on every surface and stays quieter than dim`, () => {
    const v = themeVars(theme);
    for (const bg of ["bg", "panel", "panel-2"]) {
      const r = ratio(v["text-faint"], v[bg]);
      assert.ok(r >= 4.5, `--text-faint on --${bg} is ${r.toFixed(2)}:1`);
    }
    assert.ok(ratio(v["text-dim"], v.panel) > ratio(v["text-faint"], v.panel) * 1.15,
      "a hint must not read as loud as a label");
  });
}

// An rgba() tint composited over an opaque #rrggbb surface, as the browser paints it.
function over(rgba, hex) {
  const [r, g, b, a] = rgba.match(/[\d.]+/g).map(Number);
  const base = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
  return "#" + [r, g, b].map((c, i) => Math.round(c * a + base[i] * (1 - a))
    .toString(16).padStart(2, "0")).join("");
}

test("the light accent passes AA as text on every surface, its own soft tint included", () => {
  const v = themeVars("light");
  for (const bg of ["bg", "panel", "panel-2"]) {
    for (const [label, surface] of [[bg, v[bg]], [`accent-soft over ${bg}`, over(v["accent-soft"], v[bg])]]) {
      const r = ratio(v.accent, surface);
      assert.ok(r >= 4.5, `accent on --${label} is ${r.toFixed(2)}:1`);
    }
  }
  assert.ok(ratio("#ffffff", v.accent) >= 4.5);
});

test("a lit window button or zoom chip is dark text on the dark accent, white on the light one", () => {
  assert.match(css, /\.plot-head button\.zoom \{[^}]*color: #04222a;/);
  assert.match(css, /\.plot-win button\.on \{ background: var\(--accent\); color: #04222a; \}/);
  assert.match(css, /:root\[data-theme="light"\] \.plot-win button\.on, :root\[data-theme="light"\] \.plot-head button\.zoom \{ color: #fff; \}/);
  assert.ok(ratio("#04222a", themeVars("dark").accent) >= 4.5);
});

test("the light theme has its own dialog scrim, and the chip hover card uses --shadow", () => {
  assert.match(css, /:root\[data-theme="light"\] dialog::backdrop \{ background: rgba\(20,30,40,\.35\); \}/);
  const tip = css.split(".chip[data-tip]:hover")[1].split("}")[0];
  assert.match(tip, /box-shadow: var\(--shadow\)/);
});

test("every dialog is named by its heading, and every describedby id exists", () => {
  const dialogs = [...html.matchAll(/<dialog id="(\w+)"([^>]*)>/g)];
  assert.deepEqual(dialogs.map((m) => m[1]), ["attachDlg", "sessionDlg", "settingsDlg", "exportDlg"]);
  for (const [, id, attrs] of dialogs) {
    const by = (attrs.match(/aria-labelledby="(\w+)"/) || [])[1];
    assert.ok(by, `${id} has no aria-labelledby`);
    assert.match(html, new RegExp(`<h3 id="${by}">`), `${id} points at a missing heading`);
  }
  const described = [...html.matchAll(/aria-describedby="(\w+)"/g)].map((m) => m[1]);
  assert.ok(described.length >= 12);
  for (const id of described) assert.match(html, new RegExp(`id="${id}"`), `aria-describedby="${id}" names nothing`);
});

test("the dialogs autofocus their first field, and the session button does not use window.prompt", () => {
  for (const id of ["devSel", "sesName", "cfgHost"]) assert.match(html, new RegExp(`id="${id}"[^>]*autofocus`));
  const statusbar = readFileSync(join(webuiDir(), "statusbar.js"), "utf8");
  assert.doesNotMatch(statusbar, /window\.prompt/);
});

test("section Saves start plain, the token confirmation is a note, the divider is focusable", () => {
  for (const id of ["cfgServerSave", "cfgStorageSave", "cfgUpdateSave", "cfgTokenSave", "cfgPortsSave"]) {
    assert.match(html, new RegExp(`<button class="btn" id="${id}">Save</button>`), id);
  }
  assert.match(html, /<div class="inline-note" id="cfgTokenNote" role="status"><\/div>/);
  assert.match(html, /id="resizer" tabindex="0" role="separator"/);
  assert.match(html, /<button class="reopen" id="reopenBtn"/);
});

// #rrggbb `a` mixed `t` (0..1) of the way toward `b`, as color-mix(in srgb) paints it.
function mix(a, b, t) {
  return "#" + [1, 3, 5].map((i) => Math.round(parseInt(a.slice(i, i + 2), 16) * (1 - t)
    + parseInt(b.slice(i, i + 2), 16) * t).toString(16).padStart(2, "0")).join("");
}

test("light: warning amber passes AA on every surface and on its own 10 percent badge tint", () => {
  const v = themeVars("light");
  for (const name of ["warn", "ch-marker"]) {
    for (const bg of ["bg", "panel", "panel-2"]) {
      for (const [label, surface] of [[bg, v[bg]], [`tint over ${bg}`, mix(v[bg], v[name], 0.1)]]) {
        const r = ratio(v[name], surface);
        assert.ok(r >= 4.5, `--${name} on ${label} is ${r.toFixed(2)}:1`);
      }
    }
  }
});

test("light: every port palette colour, deepened as the stylesheet does, passes AA on every surface", () => {
  const js = readFileSync(join(webuiDir(), "state.js"), "utf8");
  const palette = js.match(/const PORT_COLORS = \[([^\]]+)\]/)[1].match(/#[0-9a-f]{6}/gi);
  assert.equal(palette.length, 6);
  const rule = css.match(/:root\[data-theme="light"\] :is\(\.plot-head \.pport, \.dlane \.gut \.pt, \.cport\) \{\s*color: color-mix\(in srgb, var\(--pc\) (\d+)%, var\(--text\)\);/);
  assert.ok(rule, "the light theme's port tag rule");
  const v = themeVars("light");
  for (const c of palette) {
    const shown = mix(c, v.text, 1 - Number(rule[1]) / 100);
    for (const bg of ["bg", "panel", "panel-2"]) {
      const r = ratio(shown, v[bg]);
      assert.ok(r >= 4.5, `port ${c} shows as ${shown} on --${bg}, ${r.toFixed(2)}:1`);
    }
  }
  assert.match(css, /\.plot-head \.pport, \.dlane \.gut \.pt, \.cport \{ color: var\(--pc\); \}/);
  for (const f of ["plots.js", "digital.js", "can.js"]) {
    const src = readFileSync(join(webuiDir(), f), "utf8");
    assert.doesNotMatch(src, /style\.color = portColor/, `${f} sets the colour inline, past the theme rule`);
    assert.match(src, /setProperty\("--pc", portColor\(/, f);
  }
});

test("a channel chip reads at 4.5:1 on its own tint, lit or off, and so does the settings banner", () => {
  const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const mix = (a, b, p) => "#" + rgb(a).map((x, i) => Math.round(x * p + rgb(b)[i] * (1 - p)).toString(16).padStart(2, "0")).join("");
  assert.match(css, /\.chk:not\(\.off\) \{ background: color-mix\(in srgb, currentColor 16%, transparent\)/);
  assert.match(css, /\.chk\.off \{ color: var\(--text-faint\); \}/, "an opacity here takes it to 2.8:1");
  for (const theme of ["light", "dark"]) {
    const v = themeVars(theme);
    for (const ch of ["debug", "cmd", "ok", "event", "marker"]) {
      const c = v["ch-" + ch], r = ratio(c, mix(c, v.panel, 0.16));
      assert.ok(r >= 4.5, `${theme} ${ch} chip is ${r.toFixed(2)}:1`);
    }
  }
  assert.ok(ratio("#04222a", themeVars("dark").warn) >= 4.5);
  assert.ok(ratio("#ffffff", themeVars("light").warn) >= 4.5);
  assert.match(css, /\.dlg-banner \{[^}]*color: #04222a;/);
});
