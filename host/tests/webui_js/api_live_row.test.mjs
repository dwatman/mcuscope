// api.js: what each live row costs a filtered pane, and the rx readout that counts them.

import test from "node:test";
import assert from "node:assert/strict";
import { installDom, webuiUrl, tick, makePane, makeRow } from "./dom_stub.mjs";

const env = installDom();
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({ lines: [] }) });

const { state, buffer } = await import(webuiUrl("state.js"));
const { panes, applyRegex, REGEX_BUDGET_MS } = await import(webuiUrl("terminal.js"));
// api.js registers one interval at module scope, the rate window (see api_high_rate_shed).
const before = env.intervals.length;
const { reconnectStream } = await import(webuiUrl("api.js"));
const rateTick = env.intervals.slice(before)[0].fn;

// A clock the test moves, over an empty page with one live pane.
async function stream(t) {
  const clock = { now: 1e6 };
  t.mock.method(performance, "now", () => clock.now);
  buffer.length = 0;
  state.maxId = 0;
  const pane = makePane({ autoscroll: true });
  panes.length = 0;
  panes.push(pane);
  reconnectStream();
  const sock = env.sockets.at(-1);
  sock.onopen();
  for (let i = 0; i < 12; i++) await tick();
  return { clock, pane, feed: (rows) => sock.onmessage({ data: JSON.stringify(rows) }) };
}

test("each live row has the whole matching budget, so an ordinary pattern is never dropped", async (t) => {
  const { clock, pane, feed } = await stream(t);
  applyRegex(pane, "line");
  // A machine so loaded that one match takes 40% of the budget.
  const match = pane.regex.test.bind(pane.regex);
  pane.regex.test = (text) => { clock.now += REGEX_BUDGET_MS * 0.4; return match(text); };
  feed([1, 2, 3, 4, 5].map((id) => makeRow(id)));
  assert.equal(pane.regexDropped, false, "five cheap matches added up to a drop");
  assert.ok(pane.regex, "the pane must still filter");
  assert.deepEqual(pane.queue.map((r) => r.id), [1, 2, 3, 4, 5]);
});

test("the rx readout follows the rate, and empties when the stream goes quiet", async (t) => {
  const { clock, feed } = await stream(t);
  const readout = () => env.byId("lineRate").textContent;
  rateTick();   // opens a window
  let id = 1;
  for (const n of [100, 50]) {
    feed(Array.from({ length: n }, () => makeRow(id++)));
    clock.now += 1000;
    rateTick();
    assert.equal(readout(), `rx ${n}/s`);
  }
  clock.now += 1000;
  rateTick();
  assert.equal(readout(), "");
});
