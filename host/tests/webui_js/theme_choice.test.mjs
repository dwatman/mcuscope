// theme.js: which theme the page boots with.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

const env = installDom();
const { root } = await import(webuiUrl("state.js"));
const { initTheme } = await import(webuiUrl("theme.js"));

test("a saved theme wins over the system's, and anything else follows the system", () => {
  const boot = (saved, systemDark) => {
    env.store.clear();
    if (saved !== null) env.store.set("theme", saved);
    globalThis.matchMedia = () => ({ matches: systemDark });
    initTheme();
    return root.getAttribute("data-theme");
  };
  assert.equal(boot("dark", false), "dark");
  assert.equal(boot("light", true), "light");
  assert.equal(boot(null, true), "dark");
  assert.equal(boot("sepia", false), "light", "a hand-edited value is no theme");
});
