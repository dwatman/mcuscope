// app.js: `/` filter, `:` command and Space pause-all (SPEC 9.1), none of them taken from a
// field, a dialog or a focused button.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, FakeEl } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => { throw new Error("offline in tests"); };
await import(webuiUrl("app.js"));
const { panes } = await import(webuiUrl("terminal.js"));

let clicks = 0;
env.byId("pauseAllBtn").addEventListener("click", () => { clicks += 1; });
const body = document.body;

function press(key, { at = null, ...more } = {}) {
  if (at) at.focus(); else if (document.activeElement !== body) document.activeElement.blur();
  let taken = false;
  document.emit("keydown", { key, preventDefault() { taken = true; }, ...more });
  return taken;
}

test("/ goes to the regex box of the pane in use, else of the last pane", () => {
  env.byId("addPaneBtn").emit("click");
  const [first, last] = [panes[0], panes.at(-1)];
  assert.notEqual(first, last);
  assert.equal(press("/"), true, "the key itself must not be typed into the box");
  assert.equal(document.activeElement, last.matchInput);
  const inside = new FakeEl("button");
  first.el.className = "pane";
  first.el.appendChild(inside);
  press("/", { at: inside });
  assert.equal(document.activeElement, first.matchInput);
});

test(": goes to the command box", () => {
  assert.equal(press(":"), true);
  assert.equal(document.activeElement, env.byId("cmdInput"));
});

test("Space toggles pause-all once per press, and only with nothing focused", () => {
  clicks = 0;
  assert.equal(press(" "), true);
  assert.equal(clicks, 1);
  assert.equal(press(" ", { repeat: true }), true, "a held key must not scroll the page either");
  assert.equal(clicks, 1);
  assert.equal(press(" ", { at: new FakeEl("button") }), false, "that button's own key");
  assert.equal(press(" ", { at: new FakeEl("div") }), false, "a focused scrollback pages");
  assert.equal(clicks, 1);
});

test("a field, a modifier, an open dialog or a handled key keeps its keys", () => {
  clicks = 0;
  for (const key of ["/", ":", " "]) {
    for (const tag of ["input", "textarea", "select"]) {
      const at = new FakeEl(tag);
      assert.equal(press(key, { at }), false, `${key} in a ${tag}`);
      assert.equal(document.activeElement, at);
    }
    for (const mod of ["ctrlKey", "metaKey", "altKey", "isComposing", "defaultPrevented"]) {
      assert.equal(press(key, { [mod]: true }), false, `${key} with ${mod}`);
    }
    const dlg = new FakeEl("dialog");
    dlg.setAttribute("open", "");
    body.appendChild(dlg);
    assert.equal(press(key), false, `${key} under a dialog`);
    dlg.remove();
  }
  assert.equal(clicks, 0);
});

test("Space for a button that went away under the keyboard does not pause all", () => {
  const button = (over) => Object.assign(new FakeEl("button"), { isConnected: true }, over);
  const onIt = (el, by = 0) => {
    document.emit("focusin", { target: el });
    if (by) document.emit("click", { detail: by });
  };
  const lost = { "hidden": { hidden: true }, "disabled": { disabled: true }, "rebuilt": { isConnected: false },
                 "hidden with its strip": { checkVisibility: () => false } };
  for (const [how, over] of Object.entries(lost)) {
    clicks = 0;
    onIt(button(over));
    assert.equal(press(" "), true, how);
    assert.equal(clicks, 0, `${how}: the press was that button's`);
    press(" ");
    assert.equal(clicks, 1, `${how}: and only that one press`);
  }
  for (const [why, el, by] of [["still there, and left", button({ checkVisibility: () => true }), 0],
                               ["pressed with the mouse", button({ hidden: true }), 1],
                               ["a field, not a button", new FakeEl("input"), 0]]) {
    clicks = 0;
    onIt(el, by);
    press(" ");
    assert.equal(clicks, 1, why);
  }
});
