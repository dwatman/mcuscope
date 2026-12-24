// statusbar.js: ending a named run offers its bundle and points Export at it (SPEC 9.1). The
// session the daemon opens next is automatic, and Export preselected that one.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
const RUN = { id: 3, name: "run-A", auto: false };
let status = { version: "0.5.0", uptime_s: 0, db_size_bytes: 0, ports: [], write_errors: 0, session: RUN };
let asked = [];
let bundle = 200;
let stop = 200;
globalThis.fetch = async (url, opt = {}) => {
  const u = String(url);
  asked.push(u);
  const answer = (body, code = 200) => ({ ok: code === 200, status: code, headers: { get: () => null },
                                          json: async () => body, blob: async () => new Blob(["zip"]) });
  if (u === "/sessions/stop") return stop === 200 ? answer({ session: RUN }) : answer({ error: "no session is running" }, 400);
  if (u === "/sessions" && opt.method === "POST") return answer({ session: { id: 5, name: "run-B" } });
  if (u.startsWith("/sessions?")) {
    return answer({ sessions: [{ id: 4, name: "auto-x", lines: 2, ended_ts: null, auto: true }, { ...RUN, lines: 231, ended_ts: 9 }] });
  }
  if (u.startsWith("/sessions/id:3/bundle")) return bundle === 200 ? answer({}) : answer({ error: "disk full" }, bundle);
  return answer(status);
};

const { state } = await import(webuiUrl("state.js"));
const { initStatusbar, refreshStatus } = await import(webuiUrl("statusbar.js"));
const { loadRange, saveRange, preferSession } = await import(webuiUrl("exportrange.js"));
initStatusbar();
env.byId("sessionDone").hidden = true;   // as index.html has it
async function settle() { for (let i = 0; i < 8; i++) await tick(0); }
const strip = env.byId("sessionDone");
const text = () => env.byId("sessionDoneText").textContent.replace(/[\u2068\u2069]/g, "");

async function endRun() {
  status = { ...status, session: RUN };
  await refreshStatus();
  asked = [];
  status = { ...status, session: { id: 4, name: "auto-x", auto: true } };
  env.byId("sessionBtn").emit("click", {});
  await settle();
}

test("ending a run names it with its line count and preselects it in Export", async () => {
  saveRange({ mode: "clock", session: null, fromTs: 1, toTs: 2 });
  await endRun();
  assert.equal(strip.hidden, false);
  assert.equal(text(), "run-A ended, 231 lines");
  assert.deepEqual([loadRange().mode, loadRange().session], ["session", "3"]);
});

test("the download saves the run's bundle and takes the offer away; a refusal keeps it", async () => {
  await endRun();
  bundle = 500;
  env.byId("sessionDoneGet").emit("click", {});
  await settle();
  assert.equal(strip.hidden, false);
  assert.match(env.byId("actionErrText").textContent, /disk full/);
  bundle = 200;
  env.byId("sessionDoneGet").emit("click", {});
  await settle();
  assert.equal(asked.filter((u) => u.startsWith("/sessions/id:3/bundle")).length, 2);
  assert.equal(strip.hidden, true);
});

test("dismissing, starting another run and a capture reset each take the offer away", async () => {
  await endRun();
  env.byId("sessionDoneDismiss").emit("click", {});
  assert.equal(strip.hidden, true);

  await endRun();
  env.byId("sessionBtn").emit("click", {});
  env.byId("sesName").value = "run-B";
  env.byId("sesStart").emit("click", {});
  await settle();
  assert.equal(strip.hidden, true);
  assert.equal(loadRange().session, null, "Export goes back to the open run, now run-B");

  await endRun();
  state.captureGen += 1;
  asked = [];
  env.byId("sessionDoneGet").emit("click", {});   // ahead of the poll that takes it away
  await settle();
  assert.deepEqual(asked, [], "the bundle of a session of the replaced capture");
  assert.equal(strip.hidden, true);

  await endRun();
  state.captureGen += 1;
  await refreshStatus();
  assert.equal(strip.hidden, true, "session 3 of a new capture is another run");
});

test("a refused stop offers nothing", async () => {
  env.byId("sessionDoneDismiss").emit("click", {});
  stop = 400;
  await endRun();
  stop = 200;
  assert.equal(strip.hidden, true);
});

test("a run started by another client ends the offer, dismissed or not", async () => {
  for (const dismiss of [false, true]) {
    await endRun();
    if (dismiss) env.byId("sessionDoneDismiss").emit("click", {});
    await refreshStatus();
    assert.equal(loadRange().session, "3", "the automatic session after it changes nothing");
    status = { ...status, session: { id: 6, name: "cli-run", auto: false } };
    await refreshStatus();
    assert.equal(strip.hidden, true);
    assert.equal(loadRange().session, null);
  }
});

test("exporting the offered run does not hold Export to it once another run starts", async () => {
  // What an earlier Export stored must not come back either.
  for (const older of [{ mode: "clock", session: null, fromTs: 1, toTs: 2 },
                       { mode: "session", session: "2", fromTs: null, toTs: null }]) {
    preferSession(null);
    saveRange(older);
    await endRun();
    saveRange(loadRange());   // the dialog's Export, with what it preselected
    assert.equal(loadRange().session, "3");
    const stored = JSON.parse(env.store.get("mcuscope.exportRange"));
    assert.deepEqual([stored.mode, stored.session], ["session", null], "a reload finds the open session");
    status = { ...status, session: { id: 6, name: "cli-run", auto: false } };
    await refreshStatus();
    assert.deepEqual([loadRange().mode, loadRange().session], ["session", null]);
  }
});

test("an Export of another choice, and a late poll naming an older run, are left alone", async () => {
  await endRun();
  status = { ...status, session: { id: 2, name: "older", auto: false } };
  await refreshStatus();
  assert.equal(strip.hidden, false);
  assert.equal(loadRange().session, "3");
  saveRange({ mode: "session", session: "2", fromTs: null, toTs: null });
  status = { ...status, session: { id: 6, name: "cli-run", auto: false } };
  await refreshStatus();
  assert.equal(strip.hidden, true);
  assert.equal(loadRange().session, "2");
});

test("the focus never falls to the page, nor onto a button, when the strip hides under it", async () => {
  await endRun();
  env.byId("sessionDoneDismiss").focus();
  env.byId("sessionDoneDismiss").emit("click", {});
  assert.equal(document.activeElement, env.byId("brand"));

  // A browser drops the focus of a button that is disabled while the bundle is fetched.
  for (const [code, lands] of [[500, "sessionDoneGet"], [200, "brand"]]) {
    await endRun();
    bundle = code;
    env.byId("sessionDoneGet").focus();
    env.byId("sessionDoneGet").emit("click", {});
    document.body.focus();
    await settle();
    assert.equal(document.activeElement, env.byId(lands), String(code));
  }
});
