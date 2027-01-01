// statusbar.js: a capture that is stopped, unreadable or blocked says so in the status bar.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();
let status = null;   // null: nothing answers
const posts = [];
globalThis.fetch = async (path, opt) => {
  if (opt && opt.method === "POST") {
    posts.push([path, JSON.parse(opt.body)]);
    const { name = "run-a" } = JSON.parse(opt.body);
    return { ok: true, status: 200, json: async () => ({ session: { id: 9, name, auto: false } }) };
  }
  if (!status) throw new Error("connection refused");
  return { ok: true, status: 200, json: async () => status };
};
const { refreshStatus, initStatusbar } = await import(webuiUrl("statusbar.js"));
initStatusbar();

const plain = (s) => s.replace(/[\u2068\u2069]/g, "");
const badge = () => env.byId("captureBadge");
const button = () => env.byId("sessionBtn");
async function poll(over) {
  status = over && { version: "1", uptime_s: 1, ports: [], write_errors: 0, session: null,
                     db_content_bytes: 2048, db_size_bytes: 4096, capture_error: null,
                     db_read_error: null, db_locked_since: null, ...over };
  await refreshStatus();
}
const UNREAD = { db_read_error: "disk I/O error", db_content_bytes: 0, session: null };

test("each fault shows with its reason, and goes when it ends", async () => {
  await poll({});
  assert.equal(badge().hidden, true);
  for (const [over, text] of [
    [UNREAD, "capture unreadable: disk I/O error"],
    [{ capture_error: "the file was replaced" }, "capture stopped: the file was replaced"],
    [{ db_locked_since: 1760000000 }, "capture blocked: locked by another program"],
  ]) {
    await poll(over);
    assert.deepEqual([badge().hidden, plain(badge().textContent)], [false, text]);
    await poll({});
    assert.equal(badge().hidden, true, text);
  }
});

test("of several faults the worst is the text and the hover lists them all", async () => {
  await poll({ ...UNREAD, capture_error: "replaced", db_locked_since: 1760000000 });
  assert.equal(plain(badge().textContent), "capture stopped: replaced");
  assert.match(plain(badge().title), /stopped: replaced\n[^]*unreadable: disk I\/O error\n/);
  assert.doesNotMatch(badge().title, /blocked/, "once stopped, no line waits for a lock");
  await poll({ ...UNREAD, db_locked_since: 1760000000 });
  assert.match(plain(badge().title), /unreadable[^]*blocked: locked/);
});

test("a disk filling up is a warning, and ranks below every fault", async () => {
  await poll({ disk_full_in_s: null, disk_free_bytes: 5 * 1024 * 1024 });
  assert.equal(badge().hidden, true);
  const filling = { disk_full_in_s: 18500, disk_free_bytes: 5 * 1024 * 1024 };
  await poll(filling);
  assert.equal(plain(badge().textContent), "disk filling up: full in about 5h");
  assert.match(badge().title, /5\.0 MB free/);
  assert.equal(badge().classList.contains("warn"), true);
  await poll({ ...UNREAD, ...filling });
  assert.equal(plain(badge().textContent), "capture unreadable: disk I/O error");
  assert.match(plain(badge().title), /unreadable[^]*disk filling up/);
  assert.equal(badge().classList.contains("warn"), false);
});

test("the badge is written only when its text changes", async () => {
  await poll({});
  const el = badge();
  let writes = 0, value = el.textContent;
  Object.defineProperty(el, "textContent", { configurable: true, get: () => value,
                                             set: (v) => { writes++; value = v; } });
  try {
    await poll(UNREAD);
    await poll(UNREAD);
  } finally {
    delete el.textContent;
    el.textContent = value;
  }
  assert.equal(writes, 1, "a status role announces every write");
});

test("a daemon that stops answering takes the badge with it", async () => {
  await poll(UNREAD);
  await poll(null);
  assert.equal(badge().hidden, true);
});

test("an unread size is not shown as an empty capture", async () => {
  await poll({ lines_trimmed: 5, db_max_bytes: 4096 });
  assert.equal(env.byId("daemonDb").textContent, "db 2.0 kB / 4.0 kB");
  await poll({ ...UNREAD, lines_trimmed: 5, db_max_bytes: 4096 });
  assert.equal(env.byId("daemonDb").textContent, "");
  assert.doesNotMatch(env.byId("daemon").title, /\b0 B/);
  await poll({ capture_error: "replaced", db_content_bytes: 0, db_size_bytes: 0 });
  assert.doesNotMatch(env.byId("daemon").title, /\b0 B/);
});

test("an unread session keeps the stop button of the run last seen", async () => {
  await poll({ session: { id: 2, name: "run-a", auto: false, started_ts: 1 } });
  await poll(UNREAD);
  assert.equal(plain(button().textContent), "■ run-a");
  await poll({});
  assert.equal(button().textContent, "● session");
  await poll(UNREAD);
  assert.match(plain(button().title), /could not be read: disk I\/O error/);
  await poll({});
  assert.doesNotMatch(button().title, /could not be read/);
});

test("one unread figure does not hide the other", async () => {
  await poll({ session: { id: 2, name: "run-a", auto: false } });
  await poll({ ...UNREAD, session: { id: 3, name: "run-b", auto: false } });
  assert.equal(plain(button().textContent), "■ run-b");
  await poll({ ...UNREAD, db_content_bytes: 2048 });
  assert.match(env.byId("daemon").title, /db 2\.0 kB/);
});

test("a stop names its run, and its answer is on the button although no poll can read it", async () => {
  await poll({ session: { id: 2, name: "run-a", auto: false } });
  await poll(UNREAD);
  posts.length = 0;
  button().click();
  for (let i = 0; i < 4; i++) await tick();
  assert.deepEqual(posts, [["/sessions/stop", { id: 2 }]]);
  assert.equal(button().textContent, "● session");
});

test("so is the answer to a start", async () => {
  await poll({});
  await poll(UNREAD);
  button().click();
  env.byId("sesName").value = "run-c";
  env.byId("sesStart").click();
  for (let i = 0; i < 4; i++) await tick();
  assert.equal(plain(button().textContent), "■ run-c");
});

test("a port out of the capture has no bus load", async () => {
  const { noteBusFrame, busLoad, clearBuses } = await import(webuiUrl("canbus.js"));
  const F = { id: 0x100, ext: false, rtr: false, dlc: 1, hex: "00" };
  clearBuses();
  for (let s = 1000; s < 1016; s++) noteBusFrame("p", 1, F, s);
  const p = (connected) => [{ alias: "p", connected }];
  await poll({ now: 1009, ports: p(true) });
  assert.ok(busLoad("p", 1, 500, 1010.6).load > 0);
  for (const over of [{ ports: p(false) }, { ports: p(true), db_locked_since: 1011 }]) {
    await poll({ now: 1011, ...over });
    assert.equal(busLoad("p", 1, 500, 1012.6), null);
    await poll({ now: 1014, ports: p(true) });
    assert.equal(busLoad("p", 1, 500, 1016.6).atLeast, true);
  }
});
