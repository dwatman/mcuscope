// settings.js: each session row offers export (db), bundle (zip) and delete, and each
// button fetches its own path. A shared handler would have both downloads hit one endpoint.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();

const CONFIG = {
  path: "/tmp/mcuscope.toml", exists: true, restart_required: false, token_set: false,
  server: { host: "127.0.0.1", port: 8558 },
  storage: { db_path: "/tmp/db", retention_days: 7, max_db_bytes: 0, min_sessions: 1,
             auto_session: false },
  ports: [],
  update: { check: false },
};

const SESSIONS = {
  sessions: [{ id: 7, name: "run 1", note: null, started_ts: 1700000000, ended_ts: 1700000060,
               auto: false, lines: 3 }],
  active: null,
};

const gets = [];
const asked = [];     // [method, url] of every request
let listed = SESSIONS;
globalThis.fetch = async (url, opt = {}) => {
  const u = String(url);
  gets.push(u);
  asked.push([opt.method || "GET", u]);
  if (u.includes("/devices")) return { ok: true, status: 200, json: async () => ({ devices: [] }) };
  if (u.includes("/sessions")) return { ok: true, status: 200, json: async () => listed };
  return { ok: true, status: 200, json: async () => CONFIG };
};

const { state } = await import(webuiUrl("state.js"));
const { initSettings } = await import(webuiUrl("settings.js"));

function rowButtons() {
  return env.byId("cfgSessionsBody").querySelectorAll("button");
}

initSettings();

async function openFresh() {
  env.byId("settingsDlg").removeAttribute("open");
  env.byId("settingsBtn").emit("click", {});
  await tick(0);
  await tick(0);
  await tick(0);
}

test("a session row offers export, bundle and delete, in that order", async () => {
  await openFresh();
  assert.deepEqual(rowButtons().map((b) => b.textContent), ["export", "bundle", "delete"]);
});

test("the bundle button downloads the zip endpoint, not the db export", async () => {
  await openFresh();
  gets.length = 0;
  rowButtons().find((b) => b.textContent === "bundle").emit("click", {});
  await tick(0);
  assert.ok(gets.some((u) => u.includes("/sessions/id:7/bundle")), "fetched the bundle path");
  assert.ok(!gets.some((u) => u.includes("/sessions/id:7/export")), "and not the db export");
});

for (const action of ["export", "bundle", "delete"]) {
  test(`${action} on a list read before a capture reset sends nothing and reads the list again`, async () => {
    let confirms = 0;
    globalThis.window.confirm = () => { confirms += 1; return true; };
    listed = SESSIONS;
    await openFresh();
    state.captureGen += 1;   // the daemon now serves another capture, whose ids restart at 1
    listed = { sessions: [{ ...SESSIONS.sessions[0], name: "new run" }], active: null };
    asked.length = 0;
    const press = () => rowButtons().find((b) => b.textContent === action).emit("click", {});
    press();
    await tick(0); await tick(0);
    assert.deepEqual(asked, [["GET", "/sessions?limit=50"]], "session 7 of the new capture is another run");
    assert.equal(confirms, 0);
    assert.match(env.byId("cfgSessionsErr").textContent, /capture was reset/);
    assert.match(env.byId("cfgSessionsBody").textContent, /new run/);

    asked.length = 0;
    press();
    await tick(0); await tick(0);
    assert.ok(asked.some(([, u]) => u.startsWith(action === "delete" ? "/sessions/7?" : "/sessions/id:7/")),
              "the list read since names the new capture's sessions");
  });
}
