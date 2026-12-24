// state.js navigates(): when a download leaves as a plain navigation, which cannot carry a token
// or see a refusal.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl } from "./dom_stub.mjs";

installDom();
const { navigates, promptForToken, resetTokenPrompt, setToken } = await import(webuiUrl("state.js"));

test("an export navigates until a token is wanted, and again once the prompt is re-armed", () => {
  const path = "/lines/export?format=csv";
  setToken(null);
  resetTokenPrompt();
  assert.equal(navigates(path), true);
  assert.equal(navigates("/lines?limit=5"), false, "only a streamed export does");
  globalThis.prompt = () => null;   // the user cancels
  assert.equal(promptForToken(null), null);
  assert.equal(navigates(path), false, "the daemon's 401 would be saved as the export");
  resetTokenPrompt();
  assert.equal(navigates(path), true);
  setToken("sekrit");
  assert.equal(navigates(path), false, "a navigation cannot send the token");
  setToken(null);
});
