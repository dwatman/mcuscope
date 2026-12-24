// statusbar.js: the formatters and the update badge, driven through a stubbed /status.
//
// The chip row is what tells a user the daemon is alive, so "healthy while dead" (REVIEW
// registry class 12) lives here: an unreachable daemon must say so rather than keep showing
// the last good reading.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick } from "./dom_stub.mjs";

const env = installDom();

let status = {};
let fail = false;
let failWrites = false;   // refuse every non-GET, while /status keeps answering
let hold = null;      // set to a promise to keep a poll in flight
let fetchCalls = 0;
let lastOpt = null;
let posted = [];      // [path, method] of every non-GET request
let devices = [];     // GET /devices answer
const BY_ID = "/dev/serial/by-id/usb-STMicroelectronics_STLINK-V3PWR_0031-if01";
globalThis.fetch = async (path, opt) => {
  fetchCalls += 1;
  lastOpt = opt;
  if (opt && opt.method && opt.method !== "GET") posted.push([path, opt.method, opt.body]);
  if (fail) throw new Error("connection refused");
  if (failWrites && opt && opt.method && opt.method !== "GET") throw new Error("no such port");
  if (hold) await hold;
  if (String(path).endsWith("/devices")) return { ok: true, status: 200, json: async () => ({ devices }) };
  return { ok: true, status: 200, json: async () => status };
};

const SB = await import(webuiUrl("statusbar.js"));
const { fmtBytes, refreshStatus, flashDaemonError, initStatusbar, portRate } = SB;
const hoverLine = () => env.byId("daemon").title.split("\n")[0];

const text = (id) => env.byId(id).textContent;

function baseStatus(over = {}) {
  return { version: "0.1.0", uptime_s: 0, db_size_bytes: 0, ports: [], write_errors: 0,
           session: null, ...over };
}

test("fmtBytes scales and rounds the way the settings dialog labels a cap", () => {
  assert.equal(fmtBytes(0), "0 B");
  assert.equal(fmtBytes(1023), "1023 B");
  assert.equal(fmtBytes(1024), "1.0 kB");
  assert.equal(fmtBytes(1536), "1.5 kB");
  assert.equal(fmtBytes(10 * 1024), "10 kB", "past 10 the fraction is dropped");
  assert.equal(fmtBytes(1024 ** 2), "1.0 MB");
  assert.equal(fmtBytes(1024 ** 3), "1.0 GB");
  assert.equal(fmtBytes(1024 ** 4), "1.0 TB");
  assert.equal(fmtBytes(1024 ** 5), "1024 TB", "TB is the last unit, so it keeps growing");
  assert.equal(fmtBytes(-1), "", "a nonsense size renders as nothing, not as '-1 B'");
  assert.equal(fmtBytes(NaN), "");
  assert.equal(fmtBytes(Infinity), "");
  assert.equal(fmtBytes(undefined), "");
});

test("fmtUptime steps through its units, in the daemon chip's hover", async () => {
  const shown = async (uptime) => {
    status = baseStatus({ uptime_s: uptime });
    await refreshStatus();
    return hoverLine().replace(/^mcuscoped 0\.1\.0, /, "").replace(/, db .*$/, "");
  };
  assert.equal(await shown(0), "up 0s");
  assert.equal(await shown(9.7), "up 9s", "seconds floor, they do not round up");
  assert.equal(await shown(59), "up 59s");
  assert.equal(await shown(60), "up 1m0s");
  assert.equal(await shown(3599), "up 59m59s");
  assert.equal(await shown(3600), "up 1h0m");
  assert.equal(await shown(86399), "up 23h59m");
  assert.equal(await shown(86400), "up 1d0h");
  assert.equal(await shown(90061), "up 1d1h");
  assert.equal(await shown(-5), "up 0s", "a clock that went backwards must not read negative");
});

test("the version sits by the brand; uptime and db size are the chip's hover", async () => {
  status = baseStatus({ version: "1.2.3", uptime_s: 61, db_size_bytes: 5 * 1024 * 1024,
                        db_content_bytes: 2 * 1024 * 1024 });
  await refreshStatus();
  assert.equal(text("brandVer"), "1.2.3");
  assert.equal(text("daemonVer"), "", "the version is not repeated on the chip");
  assert.equal(text("daemonHost"), "127.0.0.1:8558");
  assert.equal(text("daemonDb"), "", "an untrimmed capture's size is hover detail, not bar text");
  assert.equal(hoverLine(), "mcuscoped 1.2.3, up 1m1s, db 2.0 MB (5.0 MB on disk)");
  // config.py ignores a server.token key, so the hover names only the runtime route.
  const title = env.byId("daemon").title;
  assert.match(title, /--host 0\.0\.0\.0 and set MCUSCOPED_TOKEN/);
  assert.doesNotMatch(title, /server\.token|config\.toml/);

  // SPEC 3.4: the cap is enforced against content; after a trim the file keeps its freed pages,
  // so the file size beside the cap reads a working cap as five times over.
  status = baseStatus({ db_size_bytes: 5 * 1024 * 1024, db_content_bytes: 1024 * 1024 - 4096,
                        db_max_bytes: 1024 * 1024, lines_trimmed: 12 });
  await refreshStatus();
  assert.equal(text("daemonDb"), "db 1020 kB / 1.0 MB", "trimmed: content against the cap, as a warning");
  assert.equal(env.byId("daemonDb").classList.contains("drop"), true);
  assert.match(env.byId("daemonDb").title, /5\.0 MB on disk\. 12 of the oldest lines/);
  assert.equal(hoverLine(), "mcuscoped 0.1.0, up 0s, db 1020 kB / 1.0 MB (5.0 MB on disk)");
});

test("an unreachable daemon says so instead of holding the last good reading", async () => {
  status = baseStatus({ version: "1.2.3", uptime_s: 500, db_size_bytes: 5 * 1024 * 1024,
                        db_content_bytes: 5 * 1024 * 1024, lines_trimmed: 1,
                        ports: [{ alias: "mcu0", device: "/dev/ttyACM0", baud: 115200,
                                  connected: true }] });
  await refreshStatus();
  assert.equal(text("daemonVer"), "");
  assert.equal(text("daemonDb"), "db 5.0 MB");
  assert.equal(env.byId("ports").children.length, 1);

  fail = true;
  await refreshStatus();
  fail = false;
  assert.equal(text("daemonVer"), "daemon unreachable");
  assert.doesNotMatch(env.byId("daemon").title, /up 8m20s/, "a dead daemon's uptime must not linger");
  assert.equal(env.byId("daemonDot").className, "dot crit");
  // The per-port health surface, which this test is named for and used to skip entirely: a
  // green "connected" chip beside "daemon unreachable" is the class 12 shape.
  assert.equal(env.byId("ports").children.length, 0,
    "the port chips held their last good reading while the daemon was unreachable");
  assert.equal(text("ports"), "", "an unknown port list is not 'no ports attached'");
  assert.equal(text("daemonDb"), "",
    "the db size is as unknown as the rest of /status, not 5.0 MB");
});

const HINT = "click the name to change this port's settings";

test("a port chip shows alias, short port name, baud and drops; description and by-id are the hover", async () => {
  status = baseStatus({
    ports: [{ alias: "mcu0", device: BY_ID, resolved_device: "/dev/ttyACM0", description: "STLINK-V3PWR",
              baud: 115200, connected: true, rx_dropped: 3 },
            { alias: "mcu1", device: "COM3", resolved_device: "COM3", description: null,
              baud: 9600, connected: false, disconnect_reason: "no_device" },
            { alias: "mcu2", device: BY_ID, resolved_device: null, description: null,
              baud: 9600, connected: false }],
  });
  await refreshStatus();
  const chips = env.byId("ports").children;
  assert.equal(chips.length, 3);
  const iso = (t) => "\u2068" + t + "\u2069";   // device text is shown isolated (userText)
  assert.equal(chips[0].textContent, `mcu0${iso("/dev/ttyACM0")}@1152003 dropped×`,
    "the by-id path pushed the header buttons onto a second line; the chip shows the port it landed on");
  assert.equal(chips[0].dataset.tip, `${iso("STLINK-V3PWR")}\n${iso(BY_ID)}\n${HINT}`);
  assert.equal(chips[0].className, "chip");
  assert.equal(chips[0].children[0].className, "dot");
  assert.equal(chips[1].textContent, `mcu1${iso("COM3")}@9600no device↻×`,
    "a lost port says why on the chip and offers a reconnect");
  assert.equal(chips[1].dataset.tip, `device not present (power, cable, or still enumerating)\n${HINT}`,
    "a name equal to the device string is not repeated; a down port says why, in plain English");
  assert.equal(chips[1].className, "chip disc");
  assert.equal(chips[1].children[0].className, "dot off");
  assert.equal(chips[2].textContent, "mcu2@9600disconnected↻×", "never connected: no port name to show");
  assert.equal(chips[2].dataset.tip, `waiting for ${iso(BY_ID)}\n${HINT}`,
    "no reason reported yet: no empty trailing line");
  assert.ok(!chips[0].dataset.tip.includes("device not present"),
    "a connected chip carries no reason");

  // The reason alone must repaint the chips: the signature comparison skipping it left a
  // stale hover on a port whose failure had changed.
  status.ports[1].disconnect_reason = "open_failed";
  await refreshStatus();
  assert.equal(env.byId("ports").children[1].dataset.tip,
    `device present but the open failed (busy, or permissions)\n${HINT}`);

  status.ports[1].disconnect_detail = "[Errno 13] Permission denied";
  await refreshStatus();
  assert.equal(env.byId("ports").children[1].dataset.tip,
    `device present but the open failed (busy, or permissions)\n${iso("[Errno 13] Permission denied")}\n${HINT}`,
    "the detail alone repaints the chip too");

  status.ports[1].disconnect_reason = "connecting";
  await refreshStatus();
  assert.equal(env.byId("ports").children[1].dataset.tip,
    `opening the port for the first time\n${HINT}`,
    "the reason a port carries before its first open attempt resolves is glossed too");

  // An unknown reason must stay visible: a gloss table that only maps today's values
  // would blank the line for the next one.
  status.ports[1].disconnect_reason = "future_reason";
  await refreshStatus();
  assert.equal(env.byId("ports").children[1].dataset.tip, `future_reason\n${HINT}`);
});

test("the attach dialog attaches the port as picked; the bind box swaps in the by-id path", async () => {
  devices = [{ device: "/dev/ttyACM0", by_id: BY_ID, description: "STLINK-V3PWR" },
             { device: "COM3", by_id: null, description: "" }];
  initStatusbar();
  env.byId("attachBtn").emit("click", {});
  await tick(0);
  const sel = env.byId("devSel");
  assert.deepEqual(sel.children.slice(0, 2).map((o) => o.value), ["/dev/ttyACM0", "COM3"],
    "option values are the port names, not silently the by-id paths");
  sel.value = "/dev/ttyACM0";
  sel.emit("change", {});
  assert.equal(env.byId("bindRow").style.display, "", "a device with a by-id path offers binding");
  env.byId("aliasInput").value = "mcu0";
  env.byId("baudSel").value = "115200";   // the stub <select> has no default selection
  posted = [];
  env.byId("dlgAttach").emit("click", {});
  await tick(0);
  assert.deepEqual(posted[0].slice(0, 2), ["/ports", "POST"], env.byId("dlgErr").textContent);
  assert.equal(JSON.parse(posted[0][2]).device, "/dev/ttyACM0", "unticked: the port name as picked");

  env.byId("attachBtn").emit("click", {});
  await tick(0);
  assert.equal(env.byId("bindById").checked, false, "the box does not remember the last attach");
  sel.value = "/dev/ttyACM0";
  env.byId("baudSel").value = "115200";
  env.byId("bindById").checked = true;
  env.byId("aliasInput").value = "mcu0";
  posted = [];
  env.byId("dlgAttach").emit("click", {});
  await tick(0);
  assert.equal(JSON.parse(posted[0][2]).device, BY_ID, "ticked: the by-id path");

  env.byId("attachBtn").emit("click", {});
  await tick(0);
  // After a ticked attach, where remembering it is possible (the check above follows an
  // unticked one, and the stub's checkbox starts false).
  assert.equal(env.byId("bindById").checked, false, "the box remembered the last attach's tick");
  sel.value = "COM3";
  sel.emit("change", {});
  env.byId("baudSel").value = "115200";
  assert.equal(env.byId("bindRow").style.display, "none", "no by-id path (Windows): no box");
  env.byId("bindById").checked = true;   // stale tick from an earlier open cannot leak
  env.byId("aliasInput").value = "mcu1";
  posted = [];
  env.byId("dlgAttach").emit("click", {});
  await tick(0);
  assert.equal(JSON.parse(posted[0][2]).device, "COM3");
});

test("the dot is the connect switch: green disconnects (held, red), red reconnects", async () => {
  status = baseStatus({
    ports: [{ alias: "mcu0", device: "COM3", baud: 9600, connected: true }],
  });
  await refreshStatus();
  let dot = env.byId("ports").children[0].children[0];
  assert.equal(dot.tagName, "BUTTON");
  assert.match(dot.title, /^Disconnect mcu0/);
  posted = [];
  dot.click();
  await refreshStatus();
  assert.deepEqual(posted[0].slice(0, 2), ["/ports/mcu0/disconnect", "POST"]);

  status = baseStatus({
    ports: [{ alias: "mcu0", device: "COM3", baud: 9600, connected: false, held: true,
              disconnect_reason: "manual" }],
  });
  await refreshStatus();
  const chip = env.byId("ports").children[0];
  dot = chip.children[0];
  assert.equal(dot.className, "dot crit", "held is red, not the grey of a lost device");
  assert.equal(chip.className, "chip disc");
  assert.equal(chip.textContent, "mcu0@9600disconnected×",
    "held: no ↻ button, the dot is the reconnect control");
  assert.match(dot.title, /^Reconnect mcu0/);
  posted = [];
  dot.click();
  await refreshStatus();
  assert.deepEqual(posted[0].slice(0, 2), ["/ports/mcu0/reconnect", "POST"]);
});

test("a store-wide write error is surfaced on every port chip", async () => {
  // write_errors is store-wide (/status.write_errors), not per port, but a connected port
  // whose lines are not reaching the database is not healthy and a green dot said it was.
  status = baseStatus({
    ports: [{ alias: "mcu0", device: "/dev/ttyACM0", baud: 115200, connected: true }],
    write_errors: 2,
  });
  await refreshStatus();
  const chip = env.byId("ports").children[0];
  assert.match(chip.textContent, /2 write errors/);
  assert.equal(chip.children[0].className, "dot crit");

  status.write_errors = 1;
  await refreshStatus();
  const errTitle = () => env.byId("ports").children[0].children
    .find((c) => /write error/.test(c.textContent)).title;
  assert.match(env.byId("ports").children[0].textContent, /1 write error(?!s)/);
  assert.match(errTitle(), /disk full/, "an older daemon gives no reason");

  // The daemon's reason, as `mcu status` prints it; it can change while the count stands.
  for (const why of ["commit failed: database is locked", "commit failed: disk I/O error"]) {
    status.write_error_detail = why;
    await refreshStatus();
    assert.ok(errTitle().includes(why), errTitle());
    assert.doesNotMatch(errTitle(), /disk full/);
  }
});

test("a dead store writer is a broken state on every port chip", async () => {
  // /status carries writer_alive, but nothing a human looks at showed it: the chip stayed
  // green and rx kept climbing while not one line was being stored (REVIEW class 12).
  status = baseStatus({
    ports: [{ alias: "mcu0", device: "/dev/ttyACM0", baud: 115200, connected: true }],
    writer_alive: false,
  });
  await refreshStatus();
  let chip = env.byId("ports").children[0];
  assert.match(chip.textContent, /capture stopped/);
  assert.equal(chip.children[0].className, "dot crit");

  status.writer_alive = true;
  await refreshStatus();
  chip = env.byId("ports").children[0];
  assert.doesNotMatch(chip.textContent, /capture stopped/, "the chip must repaint when it recovers");
  assert.equal(chip.children[0].className, "dot");
});

test("the session chip distinguishes the daemon's automatic run from a named one", async () => {
  status = baseStatus({ session: { id: 1, name: "auto-2026", auto: true } });
  await refreshStatus();
  assert.equal(text("sessionBtn"), "● session");
  assert.match(env.byId("sessionBtn").title, /automatic run/);

  status = baseStatus({ session: { id: 2, name: "run-a", auto: false } });
  await refreshStatus();
  assert.equal(text("sessionBtn"), "■ \u2068run-a\u2069");
  assert.equal(env.byId("sessionBtn").classList.contains("primary"), true);
});

test("the update badge only shows a real release, and only over http(s)", async () => {
  status = baseStatus({ update: { available: false } });
  await refreshStatus();
  assert.equal(env.byId("updateBadge").hidden, true);

  status = baseStatus({ update: { available: true, latest: "9.9.9",
                                  url: "https://pypi.org/project/mcuscope/" } });
  await refreshStatus();
  assert.equal(env.byId("updateBadge").hidden, false);
  assert.equal(text("updateLink"), "update: 9.9.9");
  assert.equal(env.byId("updateLink").href, "https://pypi.org/project/mcuscope/");

  // Validate at the sink: this field names PyPI, but a "javascript:" value would execute
  // on click, and the guarantee must not live only in the daemon.
  for (const bad of ["javascript:alert(1)", "JavaScript:alert(1)", "data:text/html,x", "", null]) {
    status = baseStatus({ update: { available: true, latest: "9.9.9", url: bad } });
    await refreshStatus();
    assert.equal(env.byId("updateLink").href, "https://pypi.org/project/mcuscope/",
      `a ${JSON.stringify(bad)} href reached the DOM`);
  }
});

test("dismissing the badge hides that version, and only that version", async () => {
  initStatusbar();
  env.store.clear();
  status = baseStatus({ update: { available: true, latest: "9.9.9" } });
  await refreshStatus();
  assert.equal(env.byId("updateBadge").hidden, false);

  env.byId("updateDismiss").emit("click");
  assert.equal(env.store.get("mcuscope.updateDismissed"), "9.9.9");
  assert.equal(env.byId("updateBadge").hidden, true);
  await refreshStatus();
  assert.equal(env.byId("updateBadge").hidden, true, "a dismissed badge must stay hidden");

  // A newer release is different news: it shows again, so one dismissal can never
  // silence the next release. This is what replaced the day/week/month snooze ladder.
  status = baseStatus({ update: { available: true, latest: "9.9.10" } });
  await refreshStatus();
  assert.equal(env.byId("updateBadge").hidden, false);
  env.store.clear();
});

test("unusable dismissal storage must not hide news", async () => {
  status = baseStatus({ update: { available: true, latest: "9.9.9" } });
  // A stored value naming some other version says nothing about this one, and a render
  // fault here used to paint "daemon unreachable" over a daemon that had just answered.
  for (const stored of ["9.9.8", "", "{not json", "null"]) {
    env.store.set("mcuscope.updateDismissed", stored);
    await refreshStatus();
    assert.equal(text("brandVer"), "0.1.0", `${stored} broke the bar`);
    assert.equal(text("daemonVer"), "", `${stored} broke the bar`);
    assert.equal(env.byId("updateBadge").hidden, false, `${stored} hid the badge`);
  }
  env.store.clear();
});

test("a render fault is not an unreachable daemon", async () => {
  // The catch around the fetch also covered every render call, so one bad element or one
  // corrupt localStorage record painted "daemon unreachable" over a daemon that had just
  // answered - on every 5 s poll, for as long as the fault lasted (REVIEW class 12 inverted).
  status = baseStatus({ version: "1.2.3", ports: [] });
  await refreshStatus();
  assert.equal(text("daemonVer"), "");

  status = baseStatus({ version: "1.2.3", ports: 5 });   // renderPorts throws on ports.map
  await refreshStatus();
  assert.equal(text("daemonVer"), "",
    "a throw out of the rendering was reported as a dead daemon");
  assert.equal(env.byId("daemonDot").className, "dot ", "the health dot went critical on a bug");

  fail = true;                                            // ... and a real failure still says so
  await refreshStatus();
  fail = false;
  assert.equal(text("daemonVer"), "daemon unreachable");
});

test("the /status poll is one at a time, and carries a deadline", async () => {
  // A daemon that accepts the connection and then stalls answers nothing and closes nothing:
  // the 5 s interval piled overlapping fetches up for as long as it lasted.
  status = baseStatus({ version: "1.2.3" });
  await refreshStatus();
  let release;
  hold = new Promise((r) => { release = r; });
  fetchCalls = 0;

  const first = refreshStatus();
  const second = refreshStatus();
  assert.equal(fetchCalls, 1, "a second poll started while the first was still in flight");
  assert.equal(first, second, "concurrent callers must share the poll in flight");
  assert.ok(lastOpt && lastOpt.signal, "the poll carries no AbortSignal, so a stall never ends");
  assert.equal(lastOpt.signal.aborted, false, "the deadline must not fire on a prompt answer");

  release();
  hold = null;
  await first;
  await refreshStatus();
  assert.equal(fetchCalls, 2, "the guard was never cleared: no poll can run again");
});

test("a failure flashes the chip and stays readable in the strip until dismissed", async () => {
  initStatusbar();
  status = baseStatus();
  await refreshStatus();
  assert.match(env.byId("daemon").title, /^mcuscoped /, "the chip's normal hover, for the reason to stay out of");
  const strip = env.byId("actionErr");
  flashDaemonError("export failed: 503");
  assert.equal(env.byId("daemon").classList.contains("flash-err"), true);
  assert.equal(strip.hidden, false);
  assert.equal(text("actionErrText"), "export failed: 503");
  assert.doesNotMatch(env.byId("daemon").title, /export failed/,
    "the reason moved to the strip; a 2.5 s title was unreadable");

  flashDaemonError("history failed: offline");
  assert.equal(text("actionErrText"), "history failed: offline", "a newer failure replaces the old");

  env.byId("actionErrDismiss").emit("click", {});
  assert.equal(strip.hidden, true);
  assert.equal(text("actionErrText"), "");
});

test("a failed detach stays in the strip across polls; the next action that works clears it", async () => {
  const strip = env.byId("actionErr");
  status = baseStatus({ ports: [{ alias: "mcu0", device: "COM3", baud: 9600, connected: true }] });
  await refreshStatus();
  const detach = () => {
    const chip = env.byId("ports").children[0];
    chip.children[chip.children.length - 1].click();
  };
  failWrites = true;
  detach();
  await tick(0);
  failWrites = false;
  assert.equal(strip.hidden, false);
  assert.match(text("actionErrText"), /^detach mcu0 failed: /);

  await refreshStatus();
  await refreshStatus();
  assert.equal(strip.hidden, false,
    "a successful poll must not clear it: every action polls straight after, erasing its own failure");

  failWrites = true;
  env.byId("ports").children[0].children[0].click();   // the dot: disconnect
  await tick(0);
  failWrites = false;
  assert.match(text("actionErrText"), /^disconnect mcu0 failed: /, "the second failure replaced the first");

  detach();
  await tick(0);
  assert.equal(strip.hidden, true, "a detach that worked leaves no stale failure on screen");
  assert.equal(text("actionErrText"), "");
});

test("no ports attached is said in the bar, and a port chip replaces it", async () => {
  status = baseStatus({ ports: [] });
  await refreshStatus();
  assert.equal(text("ports"), "no ports attached");

  status = baseStatus({ ports: [{ alias: "sim", device: "sim://demo", resolved_device: "sim://demo",
                                  baud: 115200, connected: true, target: "sim" }] });
  await refreshStatus();
  const chip = env.byId("ports").children[0];
  assert.equal(env.byId("ports").children.length, 1, "the empty note must go with the first chip");
  assert.ok(!text("ports").includes("no ports attached"));
  assert.equal(chip.querySelectorAll(".target").length, 0,
    "a target equal to the alias is not printed twice (sim sim://demo sim)");
  assert.ok(chip.dataset.tip.includes("monitor reports: sim"), "the hover still says it");

  status = baseStatus({ ports: [] });
  await refreshStatus();
  assert.equal(text("ports"), "no ports attached", "the last detach brings the note back");
});

// The attach dialog's baud carried its lower bound only, so a value above the daemon's
// MAX_BAUD reached POST /ports and came back as a raw 422 after a round trip. Same omission
// as settings.js collectPorts had, and the same treatment.
test("the attach dialog refuses a baud above the daemon's bound", async () => {
  initStatusbar();
  env.byId("attachBtn").emit("click", {});
  for (let i = 0; i < 6; i++) await tick(0);   // the device list lands; Attach is held until then
  env.byId("aliasInput").value = "mcu0";
  env.byId("devSel").value = "custom";
  env.byId("devCustom").value = "socket://127.0.0.1:9900";
  env.byId("baudSel").value = "custom";
  env.byId("baudCustom").value = "200000000";   // MAX_BAUD is 100000000
  const before = fetchCalls;
  env.byId("dlgAttach").emit("click", {});
  await Promise.resolve();
  assert.equal(fetchCalls, before, "no POST /ports for a value the daemon answers 422 for");
  assert.match(env.byId("dlgErr").textContent, /1-100000000/,
    "the refusal names the bound, in the dialog's own wording");
});

test("a port that receives but cannot send is a broken state on its own chip", async () => {
  // /status carries write_failures and last_write_error per port, and mcu status calls this
  // DEGRADED; the browser drew a green dot and a climbing rx count (REVIEW class 12).
  status = baseStatus({
    ports: [{ alias: "mcu0", device: "/dev/ttyACM0", resolved_device: "/dev/ttyACM0",
              baud: 115200, connected: true, write_failures: 12,
              last_write_error: "Write timeout" }],
  });
  await refreshStatus();
  let chip = env.byId("ports").children[0];
  // The exact wording, not the .drop class: rx_dropped and write_errors wear that class too,
  // so a class-only assertion cannot tell the three apart.
  assert.match(chip.textContent, /12 write fails/);
  assert.equal(chip.children[0].className, "dot crit");
  const badge = chip.children.find((c) => c.textContent === "12 write fails");
  assert.equal(badge.title, "Write timeout", "the daemon's own error is the hover");

  status.ports[0].write_failures = 1;
  await refreshStatus();
  chip = env.byId("ports").children[0];
  assert.match(chip.textContent, /1 write fail(?!s)/, "the count alone must repaint the chip");

  // A capped or reset counter with a changed message left the old error in the hover.
  status.ports[0].last_write_error = "Device disconnected";
  await refreshStatus();
  chip = env.byId("ports").children[0];
  assert.equal(chip.children.find((c) => c.textContent === "1 write fail").title,
    "Device disconnected", "the message alone must repaint the chip, at an unchanged count");

  status.ports[0].write_failures = 0;
  status.ports[0].last_write_error = null;
  await refreshStatus();
  chip = env.byId("ports").children[0];
  assert.doesNotMatch(chip.textContent, /write fail/, "a recovered port goes back to healthy");
  assert.equal(chip.children[0].className, "dot");
});

test("a deterministic render fault is logged once, not on every poll", async () => {
  // The guard's own reasoning is that this runs every 5 s, so a fault that does not clear
  // would otherwise fill the console. A fresh module instance, because the flag latches for
  // the life of the page and the fault test above has already spent it.
  const fresh = await import(webuiUrl("statusbar.js") + "?once");
  const errors = [];
  const real = console.error;
  console.error = (...a) => errors.push(a);
  try {
    status = baseStatus({ version: "1.2.3", ports: 5 });   // renderPorts throws on ports.map
    await fresh.refreshStatus();
    await fresh.refreshStatus();
  } finally {
    console.error = real;
  }
  assert.equal(errors.length, 1,
    `a fault that does not clear was reported on every poll (${errors.length} times)`);
  assert.equal(errors[0][0], "status render failed:");
  assert.match(String(errors[0][1]), /TypeError/, "the render fault itself is what was logged");
});

test("the chip names the board behind the port, and a new board repaints it", async () => {
  // P3: the alias follows the cable, the target follows the board. The bench log has the
  // ST-LINK moved between two boards with the alias unchanged, which is exactly the case the
  // chip could not show. The trap is portsSig: without `target` in it the chip is only
  // rebuilt when something else moves, so the old board's name stays on screen indefinitely.
  status = baseStatus({ ports: [{ alias: "probe", device: "/dev/ttyACM0",
    resolved_device: "/dev/ttyACM0", baud: 115200, connected: true, target: "board-a" }] });
  await refreshStatus();
  let chip = env.byId("ports").children[0];
  assert.ok(chip.textContent.includes("board-a"), `chip reads ${chip.textContent}`);
  assert.ok(chip.dataset.tip.includes("monitor reports: board-a"));

  status.ports[0].target = "board-b";   // the probe was moved; nothing else changed
  await refreshStatus();
  chip = env.byId("ports").children[0];
  assert.ok(chip.textContent.includes("board-b"),
    "a target-only change must repaint the chip, or it names the wrong board for good");
  assert.ok(!chip.textContent.includes("board-a"));

  status.ports[0].target = null;              // a port that has not answered OK monitor
  await refreshStatus();
  chip = env.byId("ports").children[0];
  assert.equal(chip.querySelectorAll(".target").length, 0,
    "no target: no span, rather than an empty one or the word null");
  assert.ok(!chip.dataset.tip.includes("monitor reports"));
});

test("the chip says whether the port is actually saying anything", async () => {
  // P13: a connected port that is silent is normal on this bench, so "connected" alone does
  // not answer "is it talking". The figure is a delta between two polls, so the first poll
  // and a counter that went backwards have no answer rather than a wrong one.
  assert.equal(portRate(null, 100, 5), null, "the first poll has nothing to subtract");
  assert.equal(portRate(undefined, 100, 5), null);
  assert.equal(portRate(100, 50, 5), null, "a restarted daemon must not read as a negative rate");
  assert.equal(portRate(100, 100, 0), null, "two polls at the same instant divide by zero");
  assert.equal(portRate(100, 100, -5), null);
  assert.equal(portRate(100, 100, 5), 0, "connected and silent is 0/s, which is a real answer");
  assert.equal(portRate(100, 150, 5), 10);
  assert.equal(portRate(100, 151, 5), 10, "the figure is rounded, not truncated to a fraction");
  assert.equal(portRate(0, 7, 2), 4, "3.5 rounds up, as Math.round does");
  assert.equal(portRate(100, NaN, 5), null);

  status = baseStatus({ ports: [{ alias: "brd", device: "/dev/ttyACM0",
    resolved_device: "/dev/ttyACM0", baud: 115200, connected: true, lines_rx: 1000 }] });
  await refreshStatus();
  const rateCell = () => env.byId("ports").children[0].querySelectorAll(".rate")[0];
  assert.equal(rateCell().textContent, "",
    "the first poll for this port has no interval to divide by");

  // The chip is NOT rebuilt between polls (nothing in portsSig moved), so the rate has to be
  // written into the cell that is already on screen.
  const before = env.byId("ports").children[0];
  status.ports[0].lines_rx = 1500;
  await tick(5);           // two polls in the same millisecond have no interval to divide by
  await refreshStatus();
  assert.equal(env.byId("ports").children[0], before,
    "a figure that moves every poll must not be in the signature, or every poll drops focus");
  assert.match(rateCell().textContent, /^\d+\/s$/, `read ${rateCell().textContent}`);

  status.ports[0].lines_rx = 20;              // the daemon restarted under us
  await tick(5);
  await refreshStatus();
  assert.equal(rateCell().textContent, "", "a counter reset blanks the figure, not a negative");
});

test("a disconnected chip carries its reason, in the warning colour only when it is a fault", async () => {
  const shown = async (over) => {
    status = baseStatus({ ports: [{ alias: "m", device: "COM3", baud: 9600, connected: false, ...over }] });
    await refreshStatus();
    const why = env.byId("ports").children[0].children.find((c) => c.className.includes("why"));
    return why && [why.textContent, why.className.includes("drop")];
  };
  assert.deepEqual(await shown({ disconnect_reason: "open_failed" }), ["open failed", true]);
  assert.deepEqual(await shown({ disconnect_reason: "no_device" }), ["no device", true]);
  assert.deepEqual(await shown({ disconnect_reason: "read_error" }), ["link lost", true]);
  assert.deepEqual(await shown({ disconnect_reason: "connecting" }), ["opening", false]);
  assert.deepEqual(await shown({ disconnect_reason: "manual", held: true }), ["disconnected", false]);
  assert.deepEqual(await shown({ disconnect_reason: "future_reason" }), ["future_reason", true]);
  assert.equal(await shown({ connected: true, disconnect_reason: null }), undefined);
});
