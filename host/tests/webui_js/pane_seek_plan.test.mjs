// pane.js, jumping to a line or a time: what the "go to" box accepts, how the walk down pages, and
// what the footer says of a pane showing a jump.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, makePane, makeRow } from "./dom_stub.mjs";
import { parseMoment, momentText, planNewerPage, offersNewer, historyIdTo, paneHint, HISTORY_PAGE, HISTORY_MAX }
  from "../../mcuscope/webui/pane.js";

installDom();

const at = (...a) => new Date(...a) / 1000;
const NOW = at(2026, 4, 20, 14, 30, 0);

test("the go-to box takes a line id, a time of day, or a date and time", () => {
  assert.deepEqual(parseMoment(" #1234 ", NOW), { id: 1234 });
  assert.deepEqual(parseMoment("14:05", NOW), { ts: at(2026, 4, 20, 14, 5, 0) });
  assert.deepEqual(parseMoment("9:05:07", NOW), { ts: at(2026, 4, 20, 9, 5, 7) });
  assert.equal(parseMoment("14:05:30.25", NOW).ts, at(2026, 4, 20, 14, 5, 30) + 0.25);
  assert.deepEqual(parseMoment("2026-01-31 08:00", NOW), { ts: at(2026, 0, 31, 8, 0, 0) });
  assert.deepEqual(parseMoment("2026-01-31T08:00:01", NOW), { ts: at(2026, 0, 31, 8, 0, 1) });
});

test("a time of day still to come today is yesterday's", () => {
  assert.deepEqual(parseMoment("23:50", NOW), { ts: at(2026, 4, 19, 23, 50, 0) });
  assert.deepEqual(parseMoment("14:30:00", NOW), { ts: NOW }, "now is not in the future");
});

test("anything else in the go-to box is refused", () => {
  for (const bad of ["", "nope", "#", "#0", "#12x", "1234", "24:00", "12:60", "12:00:60", "14", "-5m",
                     "2026-02-31 10:00", "2026-13-01 10:00", "2026-01-31", "12:00:00.1234567"]) {
    assert.equal(parseMoment(bad, NOW), null, bad);
  }
});

test("the text a jump leaves in the box goes back to the same moment", () => {
  const ts = at(2026, 0, 31, 8, 0, 1) + 0.25;
  assert.equal(momentText(ts), "2026-01-31 08:00:01.250");
  assert.equal(parseMoment(momentText(ts), NOW).ts, ts);
});

test("planNewerPage walks on from the newest line served, and ends on a short page or the budget", () => {
  const page = { lines: [makeRow(5)], truncated: false, served: HISTORY_PAGE, loaded: 0, newestServedId: 300 };
  assert.deepEqual(planNewerPage(page), { nextSinceId: 300, spent: false });
  assert.deepEqual(planNewerPage({ ...page, lines: [] }), { nextSinceId: 300, spent: false }, "a page the filter emptied walks on");
  assert.deepEqual(planNewerPage({ ...page, served: 3 }), { nextSinceId: null, spent: false });
  assert.deepEqual(planNewerPage({ ...page, served: 3, truncated: true }), { nextSinceId: 300, spent: false }, "a clamped page is not a short one");
  assert.deepEqual(planNewerPage({ ...page, served: 0, newestServedId: null }), { nextSinceId: null, spent: false });
  assert.deepEqual(planNewerPage({ ...page, loaded: HISTORY_MAX - 1 }), { nextSinceId: null, spent: true });
});

const jump = (over = {}, pane = {}) => makePane({
  autoscroll: false, frozenId: 900, rows: [makeRow(500), makeRow(501)],
  seek: { id: 500, loading: false, newerBusy: false, newerNext: 501, newerMiss: 0, newerSpent: false, ...over }, ...pane });

test("a jump pages up past the clear point, and not while its first pages load", () => {
  assert.equal(historyIdTo(jump({}, { clearId: 499 })), 499, "a time was asked for: a clear does not hide it");
  assert.equal(historyIdTo(jump({ loading: true })), null);
});

test("the footer of a jump says which way there is more", () => {
  assert.equal(paneHint(jump({ loading: true })), "loading lines...");
  assert.equal(paneHint(jump({ newerBusy: true })), "loading newer lines...");
  assert.equal(paneHint(jump()), "scroll up or down for more lines");
  assert.equal(paneHint(jump({ newerNext: null })), "scroll up for older lines, latest for newer");
  assert.match(paneHint(jump({ newerNext: null, newerSpent: true })), /^view limit reached \(5000 lines\)/);
  assert.equal(paneHint(jump({ newerMiss: 1000 })), "no match in the next 1000 lines");
});

test("search newer is offered only where a walk down stopped on nothing", () => {
  assert.equal(offersNewer(jump({ newerMiss: 1000 })), true);
  assert.equal(offersNewer(jump()), false, "scrolling asks");
  assert.equal(offersNewer(jump(), false), true, "no scroll event can");
  assert.equal(offersNewer(jump({ newerNext: null }), false), false);
  assert.equal(paneHint(jump(), false), "older and newer lines not loaded");
  assert.equal(paneHint(jump({}, { historyDone: true }), false), "newer lines not loaded");
  assert.equal(offersNewer(jump({ newerMiss: 1000, newerNext: null })), false, "nothing further down");
  assert.equal(offersNewer(jump({ newerMiss: 1000, newerBusy: true })), false);
  assert.equal(offersNewer(makePane({ autoscroll: false })), false, "not in a jump");
});
