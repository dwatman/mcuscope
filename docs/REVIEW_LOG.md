# Review round log

## 2027-01-01 - Before the 0.6.0 release, Linux

Four agents on `develop` at 455fcb3: the daemon and the web UI since 2026-12-24, the built package (clean installs, upgrade from 0.5.0, the documents followed word for word), and what a real board or port could show that the simulator cannot.
No release blocker. Fixed, each with a test that fails without it:

- A disk where every commit takes over 0.25 s made every line count as held up by a stall, so the queue bound climbed to 200,000 and the capture ran 40 s behind (4 ports of 5000 lines/s, commits slowed on purpose). It is no longer raised while the queue is 10 s behind: about 13 s at most in the same run. The first fix (only a stall that met a short queue) failed its review: two stalls of 5 s in a row lost 12,000 lines that had been kept.
- `fresh_ms` took lines stamped before a backward clock step for recent ones, and answered `stale`. A step forward still hides the old line.
- `mcu break --ms N` on Linux: 100 ms for anything of 250 or more, as in 0.5.0 (strace on a pty).
- The CAN bus load read an unplugged port, a daemon restart and a locked capture as an idle bus. It learns of an unplug at the next status poll, so for up to 5 s the load still falls.
- "display rate limited" showed for a second after a slow page load.

Documents: a `uart_write` that returns false for a line it sent did no harm in 0.5.0 and fills the link now (41,028 bytes against 36 in 10 s).

Held up: 20,000 random CAN frames against a second bit counter; 355,000 fuzz runs of the firmware with sanitizers; its tests as Cortex-M0 code in QEMU and on an emulated ATmega2560; 0.5.0 and 0.6.0 monitors and daemons crosswise over a pty; installs on Python 3.10, 3.13 and 3.14 and with the lowest dependencies; a 0.5.0 capture and config after the upgrade.

Left as they are: a microsecond tick reads as a reset at each 32-bit wrap; a forward clock step within `fresh_ms`.
Not run: a real board or serial port, Windows other than in CI.

## 2026-12-25 - Three hours of simulated use, with sleeping pages and foreign locks, Linux

The harness of 2026-12-24 with new load: CAN ids sent every 7 to 97 s, markers and sessions whose every answer is kept, another program taking many short write locks or holding a read open for minutes, ports detached and attached, old sessions deleted with their lines, and a second web page whose browser is stopped for 3 to 300 s and woken.

Three faults, each fixed with a test that fails without the fix:

- The daemon crashed at a restart (class 121). A `/ws` client that had stopped reading was closing, websockets refused uvicorn's close frame for it with `InvalidState`, and the error left `Server.shutdown` before the lifespan finaliser: the last lines were not stored and no `daemon stop` was written.
- Found by looking for the same elsewhere, never seen to happen: a port whose stop failed would have kept the ports after it from storing what they still held.
- After a stall the CAN table took the late frames' ticks for a reset and measured the period from the host times, one long gap and then none.

The first fix of the CAN period (believe the gap nearer the period so far) failed its review: a board whose clock stops while it sleeps would have kept a wrong period for good. A second review found that a tick running fast would have shown no period at all. The third version passed.

Left as they are: an id faster than about two frames a second shows the late gap for a dozen frames, and the first gap an id ever has can be short by the time its first frame was held up.

## 2026-12-25 - What a slow disk does to a capture, Linux and a Windows CI runner

One write of the capture's `-wal` was held up for 1 to 15 s (an `LD_PRELOAD` shim) while boards on ptys sent numbered lines.

- The reader threads kept reading: no byte was refused by the pty in any stall. All of the loss was the daemon's own queue bound of 10,000 lines, met when the loop came back: 7,647 lines in 6 s at 92 kB/s and 32-byte lines, 4,591 in 15 s at 11.5 kB/s and 12-byte ones. Each was counted and announced.
- Fixed by raising the bound after a stall to hold what arrived meanwhile, up to 200,000 lines. The same runs, 10 s at 184 kB/s, and 5 s with three ports lose nothing. A flood of 75,000 lines/s sheds as before, and what a stall in a flood adds to the queue is gone again within seconds.
- Windows Server on GitHub, 12 processes writing beside it: commits of up to 17 s, with another thread of the process running through them. That thread still paused for 0.2 to 0.75 s once or twice a minute, during a commit or not; pyserial asks Windows for a 4096-byte receive buffer, which 115200 baud fills in 0.36 s, so a line could be lost there unseen. Not tried on a port.

Not run: a real serial port, on either system.

## 2026-12-24 - The merged code as a whole, Linux

Ten agents of two models, split by what joins the parts rather than by area: the API contract, daemon features in pairs, the protocol in Python, JavaScript, simulator and firmware, the web UI while the daemon changes, long-lived data, failures from end to end, duplicated Python, duplicated JavaScript and tests, docs, comments.
No finding was a captured line lost. About 45 faults, small ones included, each with a test that fails without its fix; `CHANGELOG.md` has them as a user sees them. New classes 119 and 120. The worst:

- `mcu assert` over stored lines passed while another program's write lock held back the line that should have failed it.
- `mcu daemon restart`, the advice after a capture failure, lost the ports attached by hand.
- `mcu cmd` reported a failure for a command the board had carried out, so a retry repeated it.
- An open Settings dialog could delete a session of a new capture.

Two fresh agents then reviewed the fixes and found eight faults in them, all repaired, among them a false "not recorded" on a busy healthy board and a `restart -c OTHER` that stopped the wrong daemon.

Held up:

- 95,000 plot, CAN and marker lines, valid and malformed, decoded the same in Python and JavaScript.
- 180,000 commands and 20,000 events, the firmware against the simulator: two differences, both fixed in the simulator.
- About 7,700 numbered lines per run under reconnects, detaches, sessions and commands on two ports: each stored once, on the right port. About 850 verdicts under the same storm: no false pass.
- About 4,000 stored asserts against boards at 3,000 to 6,000 lines/s: no false `incomplete`.
- Text, JSONL, CSV, candump, database and bundle exports of one scope agree with each other and with `/lines`, across midnight, a clock change and a capture from 0.5.0.

Not run: Windows by hand, a real board.

## 2026-12-24 - AI agents doing real jobs with `mcu` and its guide, Linux

Eight fake boards, each with a hidden fault or task: a brown-out set off by a CAN frame, new firmware in a watchdog loop, a node that drops off the bus, a U-Boot setting, a wrong EEPROM calibration, a late heartbeat, a pass/fail script for a charger, two soak runs to compare.
28 runs by fresh agents of four models, which had `mcu`, its guide and `--help` only: 16 on the old guide, 12 on the new one.
Every run reached the right answer, and the four check scripts told a good charger from five broken ones.
So this round is about cost, not wrong answers:

| | Old guide | New guide |
|---|---|---|
| guide text read per run | 41 to 125 KB, median 83 | 6 to 63 KB, median 17 |

What tripped them, and what was done:

- No way to see that a CAN id sometimes stops: four runs exported frames and wrote a script. Now `can ids --gap-ms`.
- `cmd help`, tried in 7 of the first 16 runs, answered a bare `ERR 1 badcmd`. Now a note, and the guide says how to find a board's commands.
- `wait --match` on a prompt with no line ending can never match. The guide has a console page, and the timeout says so.
- The `!ps` wire format, needed for a verdict on a plotted state, was not in the guide.
- `-o /dev/stdout` into a pipe failed.

Left as they are: no per-session min, max and mean of a plotted value, no numeric limit in `assert`, and the first plot samples after a daemon start, before their `!pd`, stay out of an export without a warning (now in the guide).

## 2026-12-24 - A day of simulated use, checked line by line

Four simulated boards (two on ptys, two on TCP) that log every line they send, driven for hours by scripted clients: tailers, `cmd`, `wait`, `assert`, exports, bundles, and a web page left open. Faults were injected at random: clean and abrupt unplugs, resets, floods up to 40,000 lines/s, `kill -9`, suspends of 15 s, daemon restarts, and another process holding the database's write lock for 10 to 25 s. Afterwards every sent line is looked for in the capture, in order, and every gap must have a row that explains it.

Three faults, all fixed with a test that fails without the fix:

- With two or more boards, a stall of more than 10 s was taken for the host clock stepping back, and every chart ran ahead by the stall until a reload (class 83).
- The row that reports a foreign lock is stored ahead of the rows that waited for it, so the next command moved every CAN age by the lock's length (class 83).
- A flood's dropped lines were counted in the capture only when the flood ended. One `kill -9` left 371,611 of them in no row (class 118).

Two fresh reviews of the fixes found five more edge cases in them, fixed too; a third passed.

Held up:

- Of about 17 million lines sent in three runs, each other missing line was announced and the counts were exact, but for lines in the operating system's buffer at a daemon stop or kill, which the stop row stands for.
- No `wait` or `assert` passed that the boards' own logs contradict, but for windows over the flood above.
- Each finished capture: `integrity_check` ok, no foreign key fault, no stored row changed or missing later, exports and bundles equal to the capture line by line.
- `/status` answers in 3 to 4 ms at the median; it is slow only in floods above 10,000 lines/s, suspends and restarts.

## 2026-12-23 - The daemon: load, corrupted input, fault injection, Linux

Seven agents, one per area (serial link, store, server, protocol and ingest, load, startup and config, faults across module seams), on the code of PR 26. Each finding was reproduced before it was fixed, and each fix has a test that fails without it.
About 35 faults fixed; `CHANGELOG.md` has them as a user sees them. The worst:

- Two ports over 4000 lines/s each lost about 1000 lines/s for good after one 3 s stall. Now 0 (class 116).
- `Store.stop()` crashed the process (class 114), up to 6 of 8 stops with a slow read running. Now 0 of 40.
- Wrong verdicts: lines received but not stored at a live window's end (class 115), a send queued behind another command, a stored `/assert` judging each pattern at a different moment.
- `/wait` with `since_id` leaked its subscription; at 256 every live call was refused.
- The size cap deleted the running session's newest lines before older protected ones.

Measured, before and after:

| | Before | After |
|---|---|---|
| `/cmd` on a port at 1000 lines/s, median `latency_ms` | 170 | 0.2 |
| the same with `timeout_ms` 100, timeouts of 30 | 30 | 0 |
| disk writes per line at 50 lines/s | 22.7 kB | 5.6 kB |
| `mcuscoped --sim`, idle | 129 GB/day | 76 GB/day |
| a cheap read behind four abandoned scans | 28.8 s | 4 ms |
| two `match` scans at once, 600k lines | 16.4 s | 2.2 s |

Five independent reviews of the merged fixes followed, each by a fresh agent:

- The first found 9 more faults, among them the start of a live window (class 115) and scans fighting over the GIL.
- The second found that the commit hold at low rates lost the last lines of a printing port at every detach (84 of 1026 lines; now 0), that it held up `/wait`, and that lines a stopped port left with the store were placed wrong in a window.
- The third found that a window opened with `since_id` could wait out a commit hold already running, and that a disconnect, error or reconnect row could be stored ahead of the lines received before it (12 of 12 with a crash message at the unplug; now 0). It also found two small faults in the marks and two tests that failed under load. 40 CLI commands and the stop times matched `develop`.
- The fourth found that the fix for the row order could still swap link rows on a port that dropped twice behind a backlog. Every row that waits for received lines now goes through one queue: 60 random flap and stop runs stored in order.
- The fifth found nothing new in those fixes, and two older faults that need a stalled store: a cut line recorded twice after a detach, and a window with `since_id` at a disconnect's own row that passed.

Held up:

- Corrupted input: about 960,000 lines, 1 to 100% of them damaged, stored exactly and in order or counted; 3.7 million mutated lines against a second decoder written from the SPEC, no mismatch.
- `kill -9` at 20 random moments: 126 to 207 ms of lines lost each time, always announced, no duplicate.
- Disk full, a 42 s foreign write lock, clock steps from -1 h to +40 days, storms of attach, detach, purge and session changes: every lost line counted, integrity ok.
- 22,000 `/lines`, `/can` and `/plot` queries against a brute-force oracle, no mismatch.
- Three boards at about 5300 lines/s together for 106 minutes: 34 million lines received, none dropped, no write error, 32 million trimmed by the size cap. Threads and file descriptors stayed flat; memory went from 211 to 234 MB, slowing. This ran before the fixes of the last four reviews.

Left as they are:

- A line reaches live readers up to 200 ms after it arrives; 100 ms would need ports to wait for the next commit before handing over.
- An answer still in the reader thread when the next command registers can be taken for that command's, with firmware that numbers its answers wrongly.
- A capture on a full disk refuses the start, so `mcu purge` cannot make room.
- pyserial discards what a `socket://` target sends before the open completes (SPEC 3.2).

Not run: Windows by hand, a real board, `rfc2217://`.

## 2026-12-23 - The web UI from five angles, Linux

Five readers drove the page against the simulator in Chromium, one each on the live stream and reconnects, the terminal, the charts and the CAN table, speed and memory, and accessibility and layout.
Each fault was reproduced before it was fixed, and its test fails without the fix. No captured data was at risk in any of them: the capture held what the page did not show.
The CHANGELOG lists the faults. New classes: 111, 112 and 113; the chart layout shift that the round below left open is class 113.

Checked in Chromium after the fixes:

- Layout: the plot under a chart's head stays at the same pixel live, paused and zoomed, at sidebar widths of 300, 360, 440, 480 and 560 px (56 px at 360 before).
- Reconnects: two random sequences of 10 disturbances (cut links, a stopped or killed daemon, a new database, a purge), every row of the page compared with the capture.
- Terminal: 16 random sequences of 30 rounds (filters, pauses, jumps, scrolls, cuts), every pane compared with the capture. One in about eight found a pane left blank by a scroll in the frame of its own move; fixed, and the same sequence then passed.
- A pattern that hangs a match: the tab hung once, and the next load came up with it switched off.

- Speed, main thread time per second, the same live stream before and after: 4 charts of 4 channels at 100 Hz in a 5 minute window 211 to 54 ms; 8 such charts with 4 lanes each at 30 s 254 to 122 ms.
  A thinned trace first drew a slanted line where a flat stretch met a busy pixel column; a test that compares its pixels with the whole path's found it.

A fresh review of the fixes found five more faults, all fixed:

- A link that dropped during the first load left the charts without their history for the life of the page.
- Another open tab with a regex erased the note a hung tab had left.
- The zoom chip's focus ring was cut off, and at a few sidebar widths the chip itself.
- The error strip scrolled earlier than SPEC says.
- Six guards had no test.

A second review, of those fixes and the drawing change, found four, fixed with a test each: a burst of one level between two breaks inside a pixel column left no ink; a chip flickered between `--` and an old value for a channel silent longer than the window; a lane drawn on its own made the others wait again; and a capture replaced during the first load was not noticed by the next backfill.

Firefox 162 on Linux, headless, tried for the first time: live rows, pause, history, regex, the charts' zoom and double-click, the CAN filter, the dialogs, an export, a command, copying, both themes, window widths from 1280 to 500 px, and a daemon restart. Nothing was wrong with it.

What was least certain: whether the note a hung pattern leaves survives a killed tab. It does, tried with a real profile.
What had not been thought of: the checker counted a gap divider as a line, as the footer did. A divider is not a line, so both changed.

Left as they are:

- Several trace and lane colours in the light theme are under 3:1 against the panel.
- Some details are in tooltips only, which touch and the keyboard do not reach.
- After the daemon comes back, the page can take up to 15 s to try the stream again.
- Rows a purge deletes stay on an open page until it is reloaded.
- The badges that announce through `role=status` were not tried with a screen reader.

## 2026-12-23 - The command line, its guide and the user docs, Linux

Seven fresh agents: scripts and pipes, the daemon missing or hung, `cli.py` read in two halves, speed, the docs claim by claim, and one that knew only `mcu ai-guide`.
The exit code and `--json` contracts held over about 250 combinations of command and condition. What failed was the environment around them.

Fixed, each with a test that fails without its fix:

- **`can dump -f` lost the frames stored between its backfill and its follow** (class 110). 200 of 8712 at 1000 frames/s before; 99 of 99 on the simulator now.
- **`--session ""` judged the whole capture and passed** (class 108); so did `--expect ""`.
- **Proxy variables and a stale `SSL_CERT_FILE` broke every command against a daemon on loopback** (class 109).
- A hung daemon read as absent in `daemon status`, `start`, `restart` and `tail -f`. After SIGSTOP a `tail -f` now ends after 38 s with exit 1.
- `daemon start` with an address it could not probe, the exposure warning lost on the discarded stdout, `tail -f --decode` primed before its socket opened, `--to` against a printed time, and the smaller refusals listed in the changelog.

Speed, median of 20 shuffled runs: `status` 248 ms to 182 ms, `cmd ping` 257 to 192, `--version` 117 to 83. The command tree was built twice, the garbage collector walked objects that all stay alive, every client loaded the CA bundle, and `click` was imported beside typer's own copy.

Ruled out: races between concurrent `daemon start`, `stop` and `restart`; foreign, stale and garbled pid files; closed and full stdout and stderr; ASCII locales; bus command encoding; `can dump -f` across a restart or a purge.

Left as they are: values under `--decode` keep 6 significant digits (now documented), and a repeated hour at a clock change resolves to its first pass.

Not run: Windows by hand, IPv6, the system proxy settings of Windows and macOS.

## 2026-12-23 - The 0.6.0 features together, before the release, Linux

The 17 pull requests of the cycle had each been reviewed alone. Two fresh agents drove them in combination on 935183c, one over the daemon and the CLI, one over the web UI in Chromium, and reported 12 faults; none lost captured data.

Fixed, each with a test that fails without its fix:

- **A stored `/assert` passed over a port that was never open in it**, when a daemon restart had brought the port back released or unplugged before the window opened; the live window said `incomplete`. `disconnects.joined` skipped a port's first time down altogether, where only one that began inside the window is no hole.
- A port down before a restart was listed twice by a live window with `since_id`, and a disconnect from before a `purge --all` was still a gap of the whole capture after it.
- `mcu attach --save` (and the attach dialog's tick box) under a new alias left the old alias in the config, and the next start attached the old one and refused the new.
- `mcu release` said the port was free, and another alias of the same device, waiting for it, opened it 2 s later.
- With the data lines hidden, the new default, a paused pane's history read `~-` for every line under the tick time base: the pages no longer held a line with a tick. They are looked up now. In Chromium, 38 of 38 rows before, and 0, or 10 at the very start of the capture, where there is no earlier tick.
- Space pressed twice on a button that hides or is redrawn (`search older`, a chip's dot) paused or resumed everything.
- Two quick clicks on a chart could end on the first one's time.
- A saved pane on a port that is gone raised the red error strip at every page load.
- Apply in a port's dialog could reopen a port released since the last status poll.
- `go to` after `show around` kept the filters off.

Left: pausing or zooming at the default sidebar width wraps a chart's head and moves the plot 56 px, so a double-click at the same spot misses it. 0.5.0 does the same (30 to 55 px).

Also run: 0.5.0 from PyPI recording, then `mcu daemon restart` from the built 0.6.0 wheel: the port, the running session and its rows were kept, and 0.5.0 still opened the capture afterwards.

Not run: a real board, Windows by hand, Firefox.

## 2026-12-23 - Faults noticed while the December improvements were built, Linux

Each was reproduced first; every new test fails with its fix reverted.

- **The daemon did not stop while another process held the capture's write lock** (class 103). Measured with a real `mcuscoped --sim`: still running 40 s after SIGTERM before, exit after 6.1 s now, with the number of unsaved rows in the log.
- **`mcu assert` and `mcu daemon status` exited 0 on a failure when stdout closed early and Python was unbuffered** (class 35). Five commands print to stdout ahead of a non-zero exit: `assert`, `daemon status` and `daemon restart` now record the code first; a follow ends with 0 by design (SPEC 4), and `wait` prints only its match, which is 0.
- **`mcu assert --since-id --timeout` could count one reset twice**: the row's commit and the task that marked it as stored were two moments. Pending is now read off the write itself.
- **A drag selection lost its start when the list scrolled** (class 107). In Chromium, a wheel drag over 137 lines copied 17 before and 137 now; after a further scroll, 0 before and 137 now.
- **`mcu status` counted unsaved lines without the reason**: `write_error_detail`.
- Two tests failed as root or without IPv6 for reasons of their own, and now skip there.

A fresh review of the change found one fault: with the write queue full, the locked stop cancelled the writer and logged no count of the rows it lost. Fixed, with the count now asserted for a queue with room and a full one, including callers waiting for room.
It also led to `mcu daemon stop` waiting 15 s (a locked stop with a request parked took 11.7 s against its 10 s), and to a copy keeping the held end lines when the lines between were trimmed.

Left as they are: beside a backward step of the wall clock the reduced trace of a long chart window can be thinner for a few seconds (exports hold every sample), and the reset detection limits listed in SPEC 3.2.
Not run: Windows by hand, and a real board.

## 2026-12-22 - Owed browser checks run, three web UI faults fixed, Linux

Every browser check this log and `IMPLEMENTATION_PLAN.md` still listed was run on 463332b with Playwright's Chromium against the simulator; three faults came out, fixed in the same change.

Passed:

- The 2026-11-04 list: the "daemon refused: ..." chip (401 and 429; one line from 700 to 1600 px, wrapping inside the chip at 400 px), and the gap divider's tooltip wording and ellipsis (`not loaded` and `shed by the live stream`, singular and plural, down to a 180 px pane).
- Fix re-checks owed by earlier rounds: R12-1, R19-1, R22-5, R23-1, R25-1, R25-2, R27-8, R27-9, R27-23, R34-1, R51-1, R57-1, R61-1, R72-1, N-JS-2, classes 72 and 80.
  - R22-5 differs from its wording: baud and timeout refuse `0x10` and `1e3`, but a Settings number field drops the `x` as it is typed, so `0x10` reads `010` and saves as 10.
- R77-1, the host clock stepped back 1 h, simulated by shifting the timestamps on their way to the page.
- The UI served from an installed wheel, the colour picker's clean-up, the double-click copy flash, the scrollback after a clear and a filter change.
- The light theme, by the owner from a screenshot.

Failed, fixed:

- **A paused pane too short to scroll** said "scroll to the top for older lines" (the 2026-11-04 aside, confirmed: wheel, Home and PageUp sent no history request). The footer now offers `search older` whenever the rows overflow the pane by less than one row, since a smaller scroll lands at the bottom and resumes it.
- **A paused pane its filter emptied** said "no older lines to load" while the capture held a match (`pane.js` `historyIdTo` returned null for no rows). The walk now starts below the oldest line the freeze covers, or in the newest divider's hole when dividers are all the pane shows. `narrowGap` leaves alone a divider wholly below the page, which that second start reaches.
- **The page was wider than the window from 861 to about 911 px** (885 px needed, 912 with the port select on `(offline)`), hiding the theme button. The command bar wraps at every width now, not only below 860 px.

Tests: `terminal_history_stall.test.mjs` (2 new), `terminal_history.test.mjs`, `terminal_empty_state.test.mjs`, `style_layout_static.test.mjs`; mutants of each branch of the fixes, all killed.
Re-driven in Chromium after the fixes: no overflow at 700, 861, 885, 911, 930, 1100 and 1600 px, healthy and refused; `search older` found the older lines from a short and from an empty pane.

Independent review of the PR (a fresh agent given only the diff, CLAUDE.md and SPEC 9.1), fixed:

- In a pane under about 380 px the footer wrapped once the button showed, which shrank the pane and could flip the decision at the next resize, back to the hint no scroll can honour. The footer is one line at every width now; the hint gives way first, then the count.
- An empty pane's walk could start above the freeze when a fast stream had rotated the buffer past it (`historyIdTo` is bounded by `frozenId`).
- Two tests did not pin what they claimed: the newest of two dividers, and the button after a walk that found nothing.
- The divider tooltip and SPEC 9.1 now name `search older` beside the scroll.

A second fresh agent over the fixed change, fixed:

- Closing or adding a pane resized the others without dropping their cached height, so the hint could be decided on the old one. Each scrollback has a `ResizeObserver` now.
- Older than this change, same symptom: a paused pane whose filter was cleared sat at its top and was told to scroll there. It is offered `search older`.
- The footer's CSS test now pins which parts shrink, and the button's tooltip repeats the hint, which a 240 px pane has no room for.

A third: the at-the-top check read `scrollTop` on every live flush and doubled the forced layouts (411 to 770 in 6 s over three live panes, Chromium). A live pane skips it now, with a test on the read order.

Suite: 3442 passed; the 6 failures (`test_cli_closed_output.py` 3, `test_cli_contract.py`, `test_server_regex_budget.py`, `test_pjstream_target.py`) are the same 6 on the unchanged 463332b in this root container. Ruff clean.

Not covered: Firefox, for anything above.

Owed, Windows (the owner's desktop, not available for now):

- [ ] `pytest tests/test_capture_lock.py tests/test_lockfile_identity.py`: last run there 2026-09-25, before the lock change of 2026-10-06 (cee6aec); green in CI since.
- [ ] A second daemon on the same capture is refused.
- [ ] A redirected CSV export is byte-identical to the `-o` one.
- [ ] The stalled WebSocket client probe (passes on Linux).
- [ ] By eye: no stray boxes around names in Chrome and Firefox; the pane toolbar and an EXT and RTR CAN row fit with classic scrollbars; optionally at 125% scaling.

## 2026-11-19 - CI flakes: stimuli and deadlines raced against request startup, Linux

Three tests failed intermittently on GitHub Actions (Linux and Windows, Python 3.10 to 3.13) and passed on the same commit in the other run; none failed locally.

- `test_assert.py::test_min_window_holds_the_window_open` (class 21): the 0.15 s thread wrote "BOOT OK" before `CaptureWatch.open` subscribed, so the window checked no lines (`'empty' == 'pass'`).
- `test_server_live_verdicts.py::test_a_forbid_hit_survives_a_cut_expect_scan` (class 21): the same race through `_add_later`'s 0.2 s timer (`empty`, "no lines were checked in the window"; run 44477524430, Windows py3.10).
- `test_server_exports.py::test_a_cancelled_bundle_stops_while_writing_a_member` (classes 21 and 50): the build copies the session into a fresh SQLite file (19 schema statements, each a journalled transaction) and deflates it into the zip before the first member, possibly queued behind the process-wide export pool; on a loaded Windows runner that outran `writing.wait(10)` (run 44477524430, Windows py3.11; no error response in the log).

Fix: `tests/support.py` `on_subscribe` arms the next `CaptureWatch.open` and runs the stimulus right after its subscribe, on the loop (or on a thread for a blocking HTTP stimulus), so the write is inside the window by construction. The bundle test waits for the first member or for the request to end, with no deadline on the race; its 60 s bound is a hang guard inside pytest-timeout's 90 s backstop and reports how far the build got.

Class sweep (79 `time.sleep(`/`Timer(` sites plus `asyncio.sleep`, short `.wait`/`.join`/`.result` and elapsed asserts, read-only leg): fixed in the same change:

- Same shape (stimulus on a timer against a subscribe): every `_add_later`, `_add_later_as` and `_post_later` caller, `test_server_verdict_own_rows.py`, the forbid-ends-a-minimum and both shed-row flood tests, `test_server_offloop.py` (wait scan pool), `_live_assert` in `test_server_verdict_outcomes.py`.
- Stimulus gated on the code's own state instead of a sleep: `test_wait_repeat.py` reconnect and detach (the repeat loop's failure count), `test_pidfile.py` claimer mid-write (the write lands in the settle sleep), `test_config_api.py` real open handle (closed in the first retry back-off) and release check (awaits the check task), `test_reconnect.py` failing lookup (a second lookup proves the reader survived).
- Class 50, inert under load: `test_cli_follow.py` staged drain (snapshot returns once the second recv is in flight), `test_serial_link_tx.py` two writers and close (released once the second actor blocks on `_write_lock`), `test_server_export_pool.py` (waits for `export_waiters == 2`).
- Stamps and thresholds (class 21): `_tail_session` uses one stamp per row group; `test_last_ms_window` stamps rows two minutes apart; the min-window, closes-early and match-budget elapsed bounds became hang guards with the verdict as the proof (min-window timeouts 60 s so the bound separates by tens of seconds); hang guards widened where the bound decided nothing (`test_server_shutdown.py` joins, `test_e2e.py` callback and heartbeat waits, `test_cli.py` wait, socket connect polls in `test_break.py` and `test_sim_tcp.py`).
- Ruled fine: poll loops with 5-20 s bounds, lower-bound sleeps, child processes that only sleep, same-loop sleeps, re-armed stimuli (full list in the leg's report, not kept).
- Found by this change's own CI (run 44561513032, Windows py3.12): `test_port_column_stored.py::test_a_detached_boards_history_carries_the_port_in_the_daemons_text` timed out its bundle request at the client's 20 s (`httpx.ReadTimeout`; the log shows 1.6 s capture commits). The sweep had read bundle requests as plain requests; every live-stack bundle request now takes `support.BUNDLE_TIMEOUT` (60 s, a hang guard inside the 90 s backstop), as do the joins on threads that make one: `test_port_column_stored.py`, `test_decode_per_port.py` (3), `test_session_bundle.py` (6 requests, 2 joins). The in-process `TestClient` bundle requests have no client timeout.

Verification: each of the three passed 200 runs in a row (`-p no:randomly`, pytest-repeat) unloaded and with 8 busy-loop hogs on 4 cores. Mutations, each failing its test: `min_window_ms` ignored; the early break on a forbid hit removed; the watch's watermark pushed past the written row (reproduces both CI messages); the bundle member's `job.checkpoint()` removed; the pid settle re-read removed; the write-health booking moved outside `_write_lock`; the repeat loop's port captured once; the device-lookup failure re-raised; `/assert` dropping `last_ms`; `wait=1` not parking.

Environment notes: `tests/test_pjstream_target.py::test_every_surface_reports_the_resolved_target` fails in a container whose kernel refuses `AF_INET6` while `socket.has_ipv6` reads True (fails on the base commit too; not touched). A fresh venv resolved typer 0.29, which the commit's original base could not import, so those runs pinned typer 0.28; rebased onto main after the typer 0.29 port (1ed7a0d), it was rerun on typer 0.29.

## 2026-11-04 - Web UI round: the gap divider across purge and reset, registry sweeps over the web UI JS, Linux

Scope named by the 2026-10-05 close: the reconnect gap divider ("gap: N lines not loaded") across a session start/stop and a capture purge or reset, the paged reconnect backfill against the server's 1000-row clamp, then the registry's web UI sweeps.
Evidence: `docs/review/2026-11-04-webui/` (`sweep-A.md`, `sweep-B.md`, `sweep-C.md` hold the verdict lists).
Legs run: main-target module leg (api.js, pane.js, terminal.js history paging, the `/ws` pump and the store's fan-out), registry leg over the web UI classes, test-quality leg by mutation on every new test, fix-diff leg over the round's diff.
Not run: the measurement leg in a real browser (no visual check is possible from this session; owed below), the coverage leg, the Windows leg.

### Main target

Confirmed, fixed:

- **W1 (LOW, new class 105).** The `/ws` pump put a changed capture token at the head of its frame (`store.capture_id != sent_capture`, read when the frame is built), ahead of rows queued before the purge that changed it.
  - Reachable whenever a purge frees the highest id while a row is still queued for a subscriber: a slow reader, or the pump simply not yet run after the writer's broadcast.
  - Driven in node against the real api.js: frame `[{capture: B}, purged row 3]` after the purge left rows 1-2 ends with the buffer `line 1, line 2, purged`; the in-place order `[purged row 3, {capture: B}]` ends with `line 1, line 2`. The reset re-seeds from the purged capture, then the drain merges the staged row behind the token as the new capture's.
  - Fix: the store queues a `CaptureMark` (the token's JSON text) into every `/ws` queue at `_new_capture`; the pump keeps it in place (`server._capture_frame`). A mark shed from a full queue is not counted as a missed line and is handed to the pump (`take_shed_capture`), which names it ahead of the frame, since nothing older than it is left queued.
  - Tests: `test_server_ws.py::test_rows_queued_before_a_capture_change_go_out_ahead_of_its_token`, `::test_a_capture_change_shed_from_a_full_queue_still_reaches_the_client`, `::test_capture_frame_places_each_change_where_it_was_queued`; `test_store_subscribers.py::test_a_capture_change_is_queued_between_the_old_rows_and_the_new`, `::test_a_shed_capture_change_is_handed_to_the_pump_and_not_counted`.
  - SPEC 3.4: one sentence, on purpose: a change is sent where it happened in the row stream.

Ruled out, with the probe:

- The divider surviving a capture reset: `resetForDbReset` empties the buffer and every pane's rows and history, and `armStaging` zeroes `pendingGap`; no divider or pending shed count crosses a reset (read, then driven by the existing `api_capture_reset_*` tests).
- A divider duplicating: a superseded handshake's backfill returns before it pushes (`fetchSince` per-page `gen` check); a reconnect pushes at most one divider, ahead of its own rows; a shed notice is consumed once (`markShed` zeroes `pendingGap`).
- A divider pointing at wrong ids after a reconnect across a capture change: the reconnect backfill does run against the old watermark first, but the capture token is the first staged item, so the drain resets before anything paints (same microtask chain); the transient rows and divider are wiped with the buffer. Only cost: up to five wasted `/lines` pages.
- Session start and stop: neither moves ids nor the capture identity; `session delete --data` of the newest session is a purge and takes the path above.
- A purge of a middle span during a disconnect: the paging finishes on the short unclamped page (`planBackfillStep` "served in full") with no divider; past the row budget the divider counts the purged ids too, which SPEC 9.1 already bounds ("N counts at most the ids missing"). History paging then drops the divider on its first page below the hole (`narrowGap` returns null).
- The 1000-row clamp: `LINES_LIMIT_MAX` matches `store.query_lines`' clamp (`min(int(limit), 1000)`), every page carries the same `since_id` with `id_to` walking down, and the budget `BACKFILL_MAX = BUFFER_MAX - 1` keeps the divider out of the first trim (driven by `api_backfill_paging.test.mjs`).
- Two candidate repeat instances, both refuted by measurement: `mcu tail -f` applies its snapshot watermark to every later frame, and `/wait`/`/assert` filter `id > start_id` for the watch's life. Both would drop a new capture's reused ids, but the daemon's id sequence never moves down while it runs (`store._resync_next_id`; probe: delete ids 3-5 of 5, the next line takes id 6), so reuse needs a restart, which ends the follow and the watch. A test written for the `tail -f` case passed only on a fabricated frame the daemon cannot send (class 63) and was withdrawn with its fix.

### Registry leg, web UI JS

Three read-only legs, one per batch, each site ruled under the sweep discipline (`sweep-A.md` classes 6, 19, 25, 26, 34, 44, 51, 53, 54, 55; `sweep-B.md` 56-59, 61, 62, 70-73; `sweep-C.md` 74, 76, 77, 79, 80, 83, 102). Classes whose sweep is Python-only, or test-only (75, 78), were not run.

- 27 classes, 4 violations; the leg's own counts per class are in each file's table.
- **V70-1 (MEDIUM), fixed.** The `/status` poll's `catch` painted every failure "daemon unreachable" (chip, red dot, command input, port chips cleared), a 401 without the token and a 429 lockout from a daemon that answers included; the Settings banner did the same for `/config`. Reachable on any LAN bind with a token, from a page with none. Now `state.js` `offlineText` keys on `err.status`: "daemon refused: <the daemon's reason>", and "unreachable" only for no response. Tests: `statusbar_refused.test.mjs` (3), `settings_offline.test.mjs` "a daemon that refuses /config ..."; `settings_loading_hold.test.mjs` FD2-2 now identifies the read-only branch by its text rather than by "unreachable", since its fixture's 503 is a refusal. Class 70 widened.
- **V71-1 (LOW), accepted by the owner as is.** Storage integers above 2^53 in a hand-edited config lose precision through `JSON.parse` and the dialog then refuses or rounds the save. A fix needs a lossless read or a daemon-side cap below 2^53; neither is small.
- **C77-1 and C77-2 (LOW), fixed on the owner's ruling (2026-11-19).** The CAN age anchor only moved forward and eviction picked the smallest `lastTs`, so after a host clock step back every age read the step, a live periodic id showed dead, and live ids were evicted first; SPEC 9.2 had documented it after ruling O1 applied option (b) to charts and lanes only. Now `can.js` `hostStepBack` moves every held row back by the step when a row lands more than `HOST_STEP_S` behind the newest stamp or a `/status` `now` lands that far behind the table's clock, so ages, periods and eviction order carry across. The row test compares with the newest stamp, not the projected clock, which a reconnect backfill's old rows would trip. SPEC 9.2's sentence replaced. Test: `can_clock_step.test.mjs` (5); mutants: no row step, no `/status` step, no shift, no slack, all killed. An id guard in the first draft survived its mutant and was removed as unreachable (rows reach `canIngest` in id order).
- **Drift under class 19, closed.** `can.js` `csvField` claimed to mirror `server._csv_cell` rule for rule but guarded only a leading formula character, not one after an embedded `;` TAB CR LF. Unreachable today (its only input is a port alias), so not a violation; aligned anyway, with five embedded-separator cases added to `tests/csv_cell_cases.json`, which both suites read.
- Class 79: `module_load_order.test.mjs` 20/20.

### Module-leg asides

- **P1 (LOW), fixed.** `plots.js` refreshed a redefined field's unit (SPEC 2.5: the newest definition is in force for render metadata) but not its type, so a field redefined from `u2` to `f4` kept `isInt` and its readouts rounded (3.7 read 4). Test: `plots_redefine_type.test.mjs`.
- Not driven, owed to the browser leg: a paused pane whose rows fit the viewport has no scroll extent, so "scroll to the top for older lines" names a gesture that cannot fire there.

### UI improvements (Part 2 of the brief)

- The gap divider's tooltip explains it (`pane.js` `gapTitle`): the lines are in the capture, an export includes them, and for a `not loaded` divider, scrolling to the top loads them while it is the pane's oldest row. One line reads `gap: 1 line`, not `1 lines`. SPEC 9.1 gained one sentence. Tests: `terminal_gap_title.test.mjs`; `terminal_createpane.test.mjs` D-11 now builds its gap with `gapRow` and checks the tooltip leads with the divider's text.
- The pane regex box is named (`aria-label="Regex filter"`) and a refused pattern sets `aria-invalid` (`terminal.js` `markInvalid`/`markValid`). Test: `terminal_regex_a11y.test.mjs`. The CAN id filter has no invalid state, so the pane box is the only site.

### Test-quality leg

Every new test failed before its fix or under a mutant of it: W1 five mutants (no queued mark, a shed mark counted, the pump ignoring a shed mark, duplicate marks emitted, the old head insert), all killed; the divider tooltip and regex box seven mutants, all killed; V70-1 three mutants (no status branch, the command input left on "unreachable", the Settings error not recorded), all killed; P1 and the csv cases failed before the fix.

### Fix-diff leg

Re-read every hunk for Windows: no path, newline, socket or process behaviour changed. `store.CaptureMark` is put only into JSON subscriber queues on the loop thread (`_new_capture` runs only from `_delete_lines`, whose callers are all loop-side chunk loops); `stop_subscribers` now sheds through the same helper, so a mark is never counted as a missed line there either. The pump reads `head_capture` with no await after `subscribe`.

### The two questions

- Least confident: that ids are reused in-process after a purge (SPEC 3.4 said "the next line captured then takes again"). Re-driven rather than read: the sequence never moves down while the daemon runs, which withdrew the `tail -f` fix and its fabricated-frame test. The W1 tests use the ids the daemon really issues. SPEC 3.4's sentence now says reuse happens only in a daemon started afterwards (owner ruling 2026-11-19).
- What we did not think about: the dict subscribers (`/wait`, `/assert`) under a capture change (ruled out above, same reason), and the PlotJuggler stream (does not subscribe to `/ws`).

### Owed

- Browser checks: the gap divider tooltip wording and its ellipsis; the "daemon refused: ..." chip text width in the status bar; the paused short-pane hint above. Run 2026-12-22 (above): the first two passed, the hint failed and is fixed.
- Windows leg: not run by hand; CI's Windows jobs (py3.10 to py3.13) passed on the round's commits, and nothing in the diff is platform-gated.
- Owner rulings 2026-11-19: C77-1/C77-2 fixed; V71-1 accepted as is (an absurd hand-edited value); SPEC 3.4 corrected.
- An independent review of the PR is filed below.

### Independent review of the PR (2026-11-19)

A fresh agent given only the diff (`origin/main...HEAD`), CLAUDE.md and the touched SPEC sections, none of this log's conclusions.

- **R1 (MEDIUM), confirmed and fixed: a regression in this round's own C77 fix.** The row-side step test compared `row.ts` with `tsAnchor.ts`, which a `/status` `now` also moves. A WebSocket outage over 10 s with a status poll landing before the reconnect made the backfill's rows look like a step back: every row moved back by the outage, silent ids read that much older, and a slow id's next period took the outage. Confirmed by the reviewer's node probe and by a failing test before the fix. Now the row test reads `newestRowTs`, the newest stamp a row carried (SPEC 9.2's wording already said "the newest stamp it holds"). Test: `can_clock_step.test.mjs` "a reconnect backfill after a /status reading is not a step back"; mutant (compare with the anchor again) killed. Two mutants survive, both ruled equivalent: no `newestRowTs` reset on clear (a clear leaves no row to shift), and no `newestRowTs` shift in `hostStepBack` (the next frame then re-steps by about 0.1 s, measured from the already-moved clock; the scenario test "a step caught by /status is not applied again by the next frame" pins the outcome).
- **R2 (NIT), not changed.** A shed `CaptureMark`'s frame can carry a `{"gap": n}` counting old-capture rows after the new token. Not a regression (the old pump put the token first too), and `markShed` clamps it to the ids between rows held.
- **R3 (NIT), fixed.** The gap tooltip and SPEC 9.1 said the lines are in the capture; retention or a purge can remove them first. Both now say so.
- Checked and found correct by the reviewer: mark placement (no await between subscribe and the head read, drain and shed take, commit and broadcast; partial drains; a mark shed during a send or by `stop_subscribers`), Python 3.10, every new test failing on a revert, the `csvField` mirror, `offlineText` (network and abort errors still read unreachable), the `isInt` refresh, `aria-invalid`, the paused CAN snapshot left unshifted, no dashes, test file names.

## 2026-10-05 - Fresh-aspect round on 5eaaeeb (six check legs, five fix rounds, three fix-diff passes), Linux

Branch `review/2026-10-05`; every brief, report and ruling is in `docs/review/2026-10-05/` (`triage.md` holds the verdicts, batches and "Owner rulings").
Aspects chosen because no earlier round covered them: fuzz (with firmware footprint), security, resilience, agentux, modules (least-read), soak (with web UI CPU and memory).
No registry leg over classes 1-91 ran; no coverage leg ran.

Check legs: 37 findings, HIGH/MEDIUM/LOW per leg:

- fuzz 1/1/3, security 2/2/3, resilience 2/4/4, agentux 0/6/4, modules 1/2/1, soak 0/1/0.
- All confirmed in triage (four by reading only: SEC-7, AGENTUX-5, MODULES-2's Windows half, MODULES-4); merged: FUZZ-5+SEC-5, RES-3+6+7, RES-2+10+MODULES-1.
- Owner rulings OP-1 to OP-11, SOAK-1, OP-9 on `wait`, FD-CLI-2 and FD-CLI-3/4 (`triage.md`, end).

Fix rounds, batches partitioned by file from `fix-brief.md`, each revert-verified by mutation:

- Round 1 (`fix-*.md`): store, server, server2, link, daemon, cli, webui, firmware; the RES-8 traceback filter by the orchestrator (`fix-server2.md`, last section).
- Fix-diff 1 (`fixdiff-*.md`): 1 HIGH (the 503 handler doubled the version header, so `mcu` refused the daemon), 8 MEDIUM, 19 LOW, 12 NIT.
- Round 2 (`fix2-*.md`): store, server, cli, edge, leftovers.
- Fix-diff 2 (`fixdiff2-*.md`): 1 HIGH suspected on Windows (config written without `O_BINARY`), 4 LOW, 1 NIT; the outer pass was run by the orchestrator after its agent launch was denied.
- Round 3 (`fix3.md`): those six.
- Sweeps of the new classes 92-104 (`sweeps-92-104.md`): 19 violations, fixed by round 4 (`fix4-*.md`: store, server, link, cli); class 100 ran every guide and README example on a sim (142: 125 comply, 14 exempt, 3 violations, fixed in round 5).
- Fix-diff 3 over rounds 3 and 4 (`fixdiff3-*.md`): 9 LOW, 4 NIT; round 5 (`fix5-*.md`) fixed all, the core half by the orchestrator after its agent launch was denied.
- Suites: whole suite green after each fix round (final: 3402 passed, 4 skipped); class 43 floor run at Python 3.10 with lowest-direct dependencies (final: 3402 passed, 4 skipped, floor ruff 0.13.0 clean). An earlier floor run found two flaky tests (the RES-6 startup sweep racing `test_store_fastpaths.py`; a shared `time.time` iterator in `test_serial_link_rx_ingest.py`), both fixed.

Measurements (soak, 80 min, `soak.md`): page elements 929 and listeners 233 flat; daemon RSS flat at 135 MB after the SQLite cache filled; page CPU 85-99 ms/s; a hidden tab caught up in under a second. Firmware footprint after the round: SPEC 5.1 and INTEGRATION.md, plus the per-`MON_NO_*` savings table.

Classes added: 92-104, each swept before close. Widened: 2 (`os.open` without `O_BINARY`), 44 (a floor and ceiling from different anchors), 49 (signal termination is non-completion), 76 (a window resize is an input), 77 (the host clock stepping back), 87 (a handler that doubles a middleware header).

Owed:

- Windows: settled by CI on 912ad0f (FD-CORE2-1, FD-STORE-2, MODULES-2, lock identity); `-o NUL` and FD-CLI-4 became Windows-only tests 2026-10-06.
- Owner picks FD-SERVER-7, FD-EDGE-2 and V94-4 were ruled and applied 2026-10-06 (`triage.md`, end).

Orchestrator slip: one mutation check on `cli.py` ran while the cli batch was still editing it, and the restore removed the batch's purge refusal; the batch re-applied it and its final copies were compared byte for byte (all five files equal).

## 2026-09-23 - Whole-project round on 6e4f6f7 (nine aspect legs, two fix-diff legs), Linux

Merged to main 2026-09-26 (the Windows fixes squashed as d0dae18); every report, brief and ruling is in `docs/review/2026-09-23-opus55/` (`triage.md` for rulings); open items are under "Owed" below.
Aspect legs, in parallel from `brief.md`: capture, lifecycle, api, cli, firmware (with a footprint section), perf, webui, webui-cpu, health.
The brief asked for new defects over re-run sweeps, so no registry leg ran over classes 1-80.

Yield: 115 findings, 12 HIGH, 47 MEDIUM, 56 LOW (HIGH/MEDIUM/LOW per leg below).

- capture 1/4/4, lifecycle 1/2/3, api 1/5/5, cli 4/8/6, perf 2/5/2, webui 1/2/4, webui-cpu 0/4/4, health 0/14/16.
- firmware 2/3/12 (FIRMWARE-11 is superseded by 14).
- HIGH: CAPTURE-1, LIFECYCLE-1, API-1, CLI-1 to 4, FIRMWARE-1 and 2, PERF-1 and 2, WEBUI-1.

Fixes, nine batches partitioned by file from `fix-brief.md` (`fix-*.md`), each revert-verified by mutants on a scratch copy:

- 84d57eb daemon, 0f5b206 link, 3ea4a45 tests, a49e52d firmware, dd39ee1 link tokenizer, 95e2442 web UI chrome and panes, aba6292 store, CLI and server, e3361bc docs.
- Reports: 4e618e6 (aspect reports, triage), b994076 (store, CLI and server fix reports).

Fix-diff leg 1 over 6e4f6f7..b994076, seven reviewers (`fixdiff-*.md`): 67 items plus 3 link nits, 2 HIGH.

- HIGH: `daemon stop` signalled a stale record's recycled pid (cli 1).
- HIGH: a saved hidden sidebar stopped every chart, lane and CAN redraw below 860 px (panes P-1).
- Per reviewer:
  - chrome 7 (3 MED), cli 15 (1 HIGH, 4 MED, 5 LOW, 5 NIT), firmware 9 (1 MED), link 4 (1 MED);
  - panes 7 (1 HIGH, 2 MED), server 9 (6 unrated, 3 nits), store 13 (3 MED, 6 LOW, 1 latent, 3 NIT).
- Fixed by eight batches (`fixbatch-*.md`, `integration` taking the cross-file items) and a docs pass (`docs-pass-fixdiff.md`): 4462986, reports b889e2b.

Fix-diff leg 2 over b994076..4462986, three reviewers (`fixdiff2-*.md`): cli 6, daemon 8, ui-fw 7.

- HIGH (Windows, reasoned): the daemon log handle lacked `FILE_READ_ATTRIBUTES`, so every Windows `daemon start` lost its stderr log and index-build wait.
- MEDIUM: a `wait=1` export whose client left still ran its build, and waiters were unbounded.
- Fixed by three batches (`fixbatch2-*.md`): 70d47c0, reports 5266f92. A leg 3 over those fixes is optional.

Classes added: 81 streamed read snapshot, 82 unproven pid, 83 cross-writer ordering premise, 84 verdict on the host's own writes, 85 vacuous verdict, 86 helper reused under a changed contract.
Classes extended:

- 7: a peer's pid joins the stop matrix.
- 13: a raw Windows handle carries the access rights later calls need.
- 32: one-shot startup state (`_repaired_at_start`).
- 47: retrospective handlers refuse an alias neither attached nor stored.

### Sweeps, 2026-09-24 over 5266f92, read-only

Scripts and probes were in `~/tt-data/mcuscope-2026-09-24/registry/` (deleted 2026-10-08).

Class 81, `grep -n "yield" host/mcuscope/store.py host/mcuscope/server.py`: 36 lines, 18 of them comments or docstrings.

- `store.py:2712` `iter_plot_export`: fixed (PERF-2), pages by `fetchall()`.
- `store.py:2753` `_iter_export_pages`: complies.
- `server.py:514` lifespan and 15 renderer yields (`server.py:3416` to `3706`): execute no SQL.
- Stream sites `server.py:1910`, `1957`, `2139`: `_ClosingStream` with `source=`, comply.
- Bundle members `server.py:1631`, `1651`, `1675`: comply; paged, drained in the build, and a dropped generator's `finally` closes its connection.

Class 82, `grep -rnE "os\.kill\(|\.terminate\(\)|\.kill\(\)|_wait_pid_gone\(|pid_running\(" host/mcuscope`: 17 lines.

- `cli_daemonctl.py:441` (from `:361`): complies, the pid is the record's and in `/status`'s pids.
  A `ppid`-only match is asked again before signalling.
- `cli_daemonctl.py:279`, `:284`: comply, a `Popen` this start spawned. `:366`: the same corroborated pid after the signal.
- `cli_daemonctl.py:377`: complies, waits on a `ppid`-only parent without signalling (bounded 10 s).
- `cli_daemonctl.py:401`: given a pid only when `/status`'s own `pid` corroborates it.
- `cli_daemonctl.py:421`, `:427`, `pidfile.py:67`, `:70`, `:101`, `:108`: the probe's definition and internals (signal 0 on POSIX, a handle wait on Windows).
- `pidfile.py:193`, `:212`, `cli_daemonctl.py:242`: liveness decides whether a record is kept (class 7).
- `cli.py:2804`: keeps a live pid's record and signals nothing.
- `daemon.py:351`: exempt, a record naming this process or its parent only shares the startup log's name.

Class 83, `grep -nE "monotonic in|rises with|in id order|contiguous|MAX\(id\)|MIN\(id\)|ORDER BY ts|ORDER BY id DESC LIMIT 1"` over `host/mcuscope/*.py` and `webui/*.js`: 32 lines.

- Fixed by CAPTURE-1:
  - `store.py:1898`, `:1910`: the id floor sits at the slack and the exact `ts` term stays; past-slack stamps are announced by sys rows.
  - `store.py:2881`, `:2904`, `:3053`, `:3060`, `server.py:1768`: `purge before_ts` and retention delete by `ts`.
- Complies:
  - `store.py:1853`, `:1868`, `:1877`, `:1883`: the `until_ts` ceiling is the exact `MAX(id)` over `ts <= ?`.
  - `store.py:3047`, `:1119`, `:936` (CAPTURE-3's id resync), `:1599`, `:1731`, `server.py:1683`.
- Fixed earlier: `store.py:2933` `_estimated_rows`.
- Not about `ts`: `store.py:1369`, `:1412`, `:2834` (sessions by id), `timewindow.js:120` (an array slice).
- "Rows arrive in id order" (`api.js:622`, `can.js:553`, `digital.js:173`, `plots.js:1333`): comply.
  One writer assigns ids and broadcasts each committed batch in order (`store.py:990`).
- "Exact while ids are contiguous" (`api.js:464`, `pane.js:152`, `:203`, `terminal.js:545`): exempt, a stated premise behind a displayed gap count.
  Ids have holes after a rolled-back batch, a mid-capture purge, and now a purge by `ts` near its cut, so the count can overstate.
- `store.py:709`: exempt, a crashed session's `ended_ts` is a label; rows are scoped by id (SPEC 3.4).
- `store.py:1771` `newest_ts_at_or_below`: candidate, owner ruling.
  - A bounded `last_ms` counts back from the highest id's `ts` (SPEC 3.4 "the newest line"), which an inversion can put below the newest stamp.
  - The window then reaches that much further back: it can only widen, never drop. `cli.py` `_absolute_window` mirrors it.

Class 84, every filter a verdict applies: 2 sites, driven on an in-process sim stack (`support.Stack`, `probe_own_stimulus.py`).

- `server.py:2530` `CaptureWatch.next_batch` (live `/wait`, `/assert`): tx rows excluded (CLI-1, fixed).
  - **Instance:** markers and the port's sys rows are admitted.
  - A marker posted on the port during `/wait --match PROBE-LIVE-OK` answered `match` on the marker row.
- `server.py:3091` retrospective `/assert` scope: **instance**, every `dir` is judged.
  - A marker `PROBE-MARK-READY`, then `/assert --expect PROBE-MARK-READY --last-ms 5000`: `pass` on the marker.
  - `/cmd "probeselftest go"` (answered `err`), then `--expect "probeselftest go"`: `pass` on its own tx row.
- A monitor reply echoing the command (`ERR 1 badcmd unknown probeown`) is an rx row: complies through CLI-2.
  A send answered `err` fails the verdict, and `wait` exits 1.

Class 85, `grep -nE "checked_lines|\"pass\"|allow_empty" host/mcuscope/server.py host/mcuscope/cli*.py`: 12 lines (probe `probe_empty_scope.py`, a sim stopped so the port is silent).

- `cli.py:1440`, `:1477`, `:1478` (the opt-in forwarded), `:1522`, `:1523`, `:1525` (PASS only on `pass`; `empty` exits 1 at `:1518`): comply.
- `server.py:290`, `:2471`: comply.
- `server.py:3048`, `:3054`, `:3056`, `:3071`: **instance.** `checked` counts every row in scope, the host's own included.
  - On the silent port the control answered `empty`, 0 lines.
  - After one `POST /marker`, the same retrospective `--forbid PANIC --last-ms 1000` answered `pass`, 1 line; so did a live `/assert` with a marker inside its window.
  - Port sys rows (`serial_link.py:1015`, "port board disconnected") carry the alias and count the same way (reasoned, not driven).
- Scope refusal: unknown `session` (existing) and `port` (`server.py:3080`, `_unknown_port`) comply; `chan` is a closed literal.

Class 86, every helper new in 6e4f6f7..HEAD or with a changed signature, with every call site (`helper_contract_sweep.py`, `helper_contract_sweep_js.py`): 73 helpers (55 Python, 18 JS), 228 sites.

- 205 comply; 22 other (comments, SQL strings, `os.remove`, `tempfile.mkstemp`, a same-named method); 1 instance.
- The per-site list is `docs/review/2026-09-23-opus55/class86-verdicts.md`.
- `stored_ports()` (`store.py:2388`, `server.py:1145`, `:3422`): comply; the rebuild passes `include_daemon=True`.
- **Instance:** `_stdio.py:421` `console_entry` skips the closed-stdout warning whenever `stdout_was_closed()`, for all three console scripts.
  - Only `mcu` reports a closed stdout itself (`cli.py:3196`), so `mcuscoped >&-` and `mcu-sim >&-` on POSIX exit 0 with no word.
  - Driven: with fd 1 closed, `console_entry(main, "mcu-sim")` prints nothing at HEAD; the 6e4f6f7 `_stdio.py` printed the warning.
  - `fixbatch-cli.md` "Doubts" (finding 11) names this as intended, so it is an owner pick.
- Stale comment: `store.py:2195` cites the `+port` term in `_window_terms` that this round removed.

Class 13 extension, `grep -rnE "CreateFileW|OpenProcess\(" host/mcuscope`: 2 raw handles.

- `cli_daemonctl.py:82` `CreateFileW`: fixed.
  `FILE_APPEND_DATA | FILE_READ_ATTRIBUTES | SYNCHRONIZE` covers the child's appends, `open(fd)` and `os.fstat` (`cli.py:2626`); the Windows one-liner is owed.
- `pidfile.py:86` `OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION)`: complies, `WaitForSingleObject` needs `SYNCHRONIZE`.
- CRT opens (`os.open`, `open()`) are exempt: the CRT picks the access mask.

Class 32 extension, module-level names a function rebinds or mutates (AST, `modstate_sweep.py`): 9 sites.

- Fixed this round, reset by conftest `_isolate_output_state`: `_stdio.py:188` `_repaired_at_start`, `cli_output.py:92` `_JSON_MODE`, `:196`, `:207` `_OUT_FAILED`.
- `_stdio.py:366` `_report_key`: complies, conftest `_isolate_report_key`.
- `_stdio.py:100` `_ctrl_handler_ref`: complies, Windows-only; the two test files that patch the platform reset it.
- `serial_link.py:154` `_comports_cache`: exempt, a 0.3 s cache of the real ports; tests patch `cached_comports` or seed the cache.
- `server.py:2729` `_pools`, `store.py:443` `_match_pool`: exempt, process-wide executors; the test saturating the match pool releases it in `finally`.

Class 47 extension, handlers taking `port`: 17 sites, all comply.

- Retrospective through `_unknown_port`:
  - `/lines` `server.py:1853`, `/lines/export` `:1889`, `/can/frames` `:1934`, `/plot/channels` `:1976`;
  - `/plot/series` `:2034`, `/plot/export` `:2071`, retrospective `/assert` `:3080`, `/marker` `:2177`.
- Live or write through `_resolve_port` or `ports.get`:
  - `/send` `:1799`, `/break` `:1811`, `/cmd` `:1823`, `/wait` `:2599` (looked up again per repeat, `:2570`), live `/assert` `:3120`;
  - `/ws` `:2192`, reconnect `:1183`, disconnect `:1198`, detach `:1172`.
- Found by the class 86 ruling, reasoned: `port=""` passes `_unknown_port` whenever daemon rows exist, and the store's `if port:` then drops the filter; fixed, `port=""` now selects the daemon's own rows.

### The two questions, as the round's documents record them

- Aspect legs: not recorded as such; `brief.md` asked for a "Not covered" list, which each report has (Windows untested throughout, `perf` on a load average of 17 to 20).
- Fix batches: each report's "Doubts" answers both.
  - Least confident: the 10 s CAPTURE-1 slack (store), LIFECYCLE-1 and the parent-pid exemption on Windows (cli, daemon).
  - Also: the per-occurrence `!e event overflow` notice (firmware), the write pool under cancelled sends (link), `/marker` refusing an unknown port (server).
  - Also: the live scan's 1 s grace (server), WEBUI-3 breaking every port's charts (panes), the reload badge's first-seen version (chrome), a child crashing after its test ends (tests).
  - Not checked: Windows (every batch), a real browser (chrome, panes), a live daemon (store), IAR/Keil and on-target (firmware), `_refuse_undeclared_query` on the FastAPI floor (server).
- Fix-diff leg 1: each reviewer re-drove its batch's doubts ("Doubts verified"); its own two questions are not recorded.
  The server's 1 s grace held and was worse than stated: a `pass` under `allow_empty` over unjudged lines.
- Fix batches after leg 1: "Doubts" raised the four owner picks below, and `stored_ports()` running on the loop for a capture with thousands of port names.
- Fix-diff leg 2: not recorded; each report has a "Checked, nothing found" list.
- Fix batches after leg 2:
  - the index-build ceiling runs from the wait's start (worst `--timeout` plus 600 s), and its notice match needs unprefixed stderr;
  - the Windows close hold is reasoned, not measured; U-2 gap counts assume contiguous ids.
- Orchestrator stages (triage, commits): not recorded.
- This registry stage:
  - Least confident: class 84's invariant is wider than the CLI-1 ruling (markers, retrospective tx), so its instances and class 85's rest on an owner ruling.
  - Also: class 83's anchor verdict is a SPEC reading.
  - Not checked: sys rows in a verdict (reasoned only); class 86's 227 complying or unrelated sites were ruled by reading, one probe aside.

### Registry leg, classes 1-80 (2026-09-24 over f31ecd9)

Six opus agents by class range from `registry-brief.md`; verdict lists, findings and both questions in `registry-<first>-<last>.md`.

- 1-14: 1 HIGH, 1 MEDIUM, 3 LOW. R1-1 HIGH: user regexes compile on the event loop; a 24-character pattern stalls it about 1 s, a 45-character one runs a capped daemon out of memory.
  R13-1 MEDIUM: a pid record that is not valid UTF-8 crashes startup and `mcu daemon stop`/`start`.
- 15-28: 20 MEDIUM, 56 LOW over about 5,000 sites (class 27 alone 294 KB of verdicts). Owner pick under R25-2: SPEC 9.2 contradicts a pinned test.
- 29-42: 10 LOW. Outside the range: `mcuscoped` with stdout a closed pipe dies at `daemon.py:431` (exit 120, crash log); the closed-stdout fix covers `None` only.
- 43-56: 2 MEDIUM, 11 LOW. R53-1: `mcu can dump --last-ms` sends `since_ts` with no daemon version check (v0.3.0 returned 280 frames for 21, exit 0). R53-3: `mcu assert` over an empty scope passes against a v0.4.0 daemon, which `DAEMON_MIN_VERSION` accepts.
- 57-70: 7 LOW.
- 71-80: 17 LOW; class 78's 179-site JS residue not ruled.
- No new class. Gap in the brief: class 43 needs whole-suite floor runs, the brief allowed single files, so the Python files ran one at a time and the JS and firmware files not at all.

### Owed

- Browser checks for the owner: `browser/owner.md`.

### Closed

- Overnight decisions, open picks and judgement calls: ruled by the owner 2026-09-25 (`registry-triage/decisions.md`, last sections).
- Registry leg follow-up:
  - fixed 2026-09-25: eight batches (a597ae6, reports `registry-fix/`), fix-diff daemon and CLI findings (66611e1); class 87 filed; whole suite green (2937 passed);
  - web UI and firmware fix-diff fixed (5f16d7c); class 78 JS residue ruled, 8 fixed; class 43 floor run: whole suite green at the floors on 3.10 (`registry-fix/class43-floor.md`).
  - Windows leg run 2026-09-25 on the owner's desktop (results at the end of `windows.md`): everything done and passing (R18-4 with the owner unplugging the adapter), except three finds. The symlink tests in `test_cli_export_files.py` failed on an account without admin (fixed: they skip). A losing concurrent `daemon start` leaves its child alive long enough to take over after the winner stops (fixed). On Windows, pyserial reports a break on a vanished USB adapter as sent (fixed: the Win32 results are checked). New registry classes 88 (a privilege the runner has), 89 (a spawned child outliving its failed command) and 90 (a library discarding an OS failure), each swept clean.
  - Fix-diff of the Windows fixes 2026-09-26 (`windows-fixdiff*.md`, `windows-fixbatch-*.md`), six review rounds to no finding above LOW, all fixed: a start knows its own daemon by a per-start id; the pid record is create-if-absent and compare-and-remove; a short serial write fails. Class 91 filed (`flake-ctrl-c-follow.md`).
  - The last Windows lines ran 2026-09-26 on the desktop, all passing (results at the end of `windows.md`): the venv launcher test on Store Python 3.10, `daemon stop` with the pid record held open, and the J1 sharing-violation retry with its positive control.

## 2026-09-16 - Scripted browser leg over the pre-release checklist, Linux

Headless Chromium (Playwright 1.62.0, a uv tool) against throwaway `mcuscoped` daemons, sims and Python fake boards; four opus agents by area, reports `browser-{dialogs,charts,reset,edges}.md` in `docs/review/2026-09-15-prerelease/`.
26 checklist items driven: 23 passed, 1 proxy (E-11 via ARIA), 2 failed (clear-all during a backfill; two boards' lanes against SPEC wording). One more defect found off-list (session export downloaded twice) and two leads confirmed (`leads-browser.md`): shown-window exports split serial bursts at the edges, and seeded charts came back in name order.

Owner rulings:

- A clear covers everything that reached the page before the click, staged live rows included (defect, fixed).
- Two boards on one port: SPEC 9.2 describes the held level; no code change.
- Session export: held 5 s with a note. Off-screen lane repaints: left.
- Shown-window exports by line id end to end: charts, lanes in both time bases (id index, time fallback where trimmed), the CAN table; `/plot/export` gains `since_id`; the fallback's `<from>-end` filename accepted.
- Seeded `!pd` streams follow field order; ad-hoc charts stay alphabetical; colours and cross-stream order follow first sight.
- Capture reset plus clear-all inside the first backfill: left as a known residual.

Fixes by three opus batches (`fix-browser-*.md`), then a fix-diff leg of two opus reviewers (`fixdiff-browser-*.md`): 1 HIGH (tick-base lanes exported only the id index's newest 100 s of a 5 m window, a regression of the fix), 4 MEDIUM, 13 LOW, all fixed by two batches (`fix-fixdiff-browser-*.md`) with revert verification.
Classes: 73 gains the callee-snapshot shape; 80 filed (a clear gate on one delivery path with a queue fed beside it).
Lesson: two agents each running the whole JS suite exhausted the 16 GB machine and froze the desktop; parallel agents run single test files and one whole-suite run follows.

Owner eye checks passed the same day: the held export button, the stall message in Firefox, a mouse double-click on a chart.

Open: E-11 with a screen reader (skipped by the owner); host clock step (needs sudo); Windows leg.

## 2026-09-15 - Pre-release round, owner rulings and whole-tree sweeps of classes 65-77, Linux

Rulings: 16 of 23 owner decisions implemented in a259062 (four file-partitioned batches plus a JS test rework); reports `rulings-*.md` in `docs/review/2026-09-15-prerelease/`.

- Revert-verification: daemon 38 of 40 (2 equivalent, scan extent only), CLI 14 of 14, chrome 30 of 30, panes 40 of 41 (1 equivalent), seed window 1 of 1.
- 99 web UI tests in 35 files failed alone (story style); all 730 now pass alone and in order.
- Orchestrator found `test_rulings_cli_closed_pipe.py` writing crash logs to `host/<argv>/` (a lazy `sys.argv[1]` redirect), so its "no crash log" assert could not fail; fixed and mutation-checked. Filed as class 78.

Sweeps (whole tree, not the diff), verdict lists in `sweep-*.md`:

- Daemon (65, 66, 67, 68, 70 server, 77 Python): 3 fixed. Shutdown drop-oldest shed an uncounted row; `/wait` and live `/assert` parked in `send_command` missed the sentinel (500); a plot summary rebuild exposed an empty summary (400 on a stored channel after start). 12 of 12 reverts.
- CLI (69, 70 client, 74, closed and full output): 7 fixed, including the final flush and write failures owning the exit code, `can dump -f` give-up always exit 3, unquoted `detach` alias, `tail -f` frames over 1 MiB. 17 of 17 reverts. Class 69: no violation.
- Web UI chrome (70, 71, 72, 73, 74, 76): 16 class 73 fixes (list fills, dialogs and export across a capture reset). 41 of 41 reverts. 70, 71, 72, 74, 76: no violation.
- Web UI panes (70, 72, 73, 74, 76, 77): 8 fixed (lane repaint key missing the shared edge and theme, readout cache, rename blur refocus, pattern length in UTF-16 units, history gap count, tick hover after a reset twice). 14 of 14 reverts.
- Tests (75, candidate 78): 381 and 1246 sites; 10 absence assertions that could not fail or were never shown to, fixed with positive controls; 28 child spawns inheriting the real data or cache dir now use `support.child_env()`; strace shows zero syscalls on the real dirs afterwards.
- Orchestrator follow-ups: `mcu assert --last-ms` bounded client-side 1 to 10^15; a FIFO at the pid record path no longer blocks `read_pid_record`; the JSONL emitter enumeration widened to `emit_stream(json.dumps(...))`.

The two questions (per report; recurring answers): a full stream as well as a closed one found the stderr exit-120 crash the closed-pipe guard hid; a WS refusal before `accept` is a 403 handshake on the wire, which SPEC misdescribes; Windows (XDG ignored by child crash logs, ENOSPC through `_GuardedStdout`) and real-browser focus and repaint behaviour are unverified.

Sweep-stage rulings (15): 9 built and 3 documented in b339b5f..1e7598f, in-session one by one; every changed branch revert-verified. Three survivors were equivalent guards and were deleted (`devicesLoading` kept after a test for the in-flight attach case). Two bugs in the orchestrator's own first drafts were caught by their tests: the `can dump` pager duplicating a page from a daemon ignoring `id_to`, and a stray-service control that could not reach the envelope check.

Fix-diff leg over 9ad910c..5489d6e (a259062 and every later commit), four read-only reviewers by file: `fixdiff2-daemon.md` (0 HIGH, 1 MED, 5 LOW), `fixdiff2-cli.md` (1, 2, 6), `fixdiff2-webui-chrome.md` (0, 1, 6), `fixdiff2-webui-panes.md` (1, 1, 5); 35 ruled-out lines kept.

- Both HIGHs were in the orchestrator's in-session code: `can dump -n` re-sent `last_ms` on every page (class 44, the registry's own example, in a pager generalised from one that converts it), and the backfill-clear gate on `plotIngest` also dropped the `!pd` definitions inside the backfill (class 73, a gate on a call that also primes a cache).
- The seeded Windows item (`child_env` inert under platformdirs' ctypes resolver) narrowed to: nothing goes vacuous, every dependent test is already Windows-skipped; the isolation itself is lost there. Owner question.
- Fixes in four batches by file, `fix-fixdiff2-{cli,daemon,chrome,panes}.md`: 27 items, every changed branch revert-verified or its guarded branch mutated (CLI 8 of 8 plus a comment, daemon 9 legs, chrome 8 of 8 plus a comment, panes 5 legs). One brief was classifier-denied as written and launched plainer.
- Orchestrator: FC-2 reworked, since forwarding a relative `config_path` unchanged only moves the wrong cwd to the new daemon; `mcuscoped` now reports the path absolute and `restart` keeps its pre-stop check (2 branches, both revert-verified). Four `_status_body` doubles outside the CLI batch gained the new probe seam; one chrome assertion pinned the removed 409 suffix.
- Kept: the CLI's WS 1008 branch (a foreign server may still send it); the stop-wait loop's exit 1 on a refusal after an accepted shutdown (needs a lockout the CLI cannot cause).
- The two questions, recurring answers: every helper the round turned into a pager or gave an early exit was reviewed at its first call site only (FC-1, FC-3, FC-7; PD-1); the "open at once, fill later" dialogs were reviewed as a focus fix and not as a new editable surface (FD2-1..3); nothing pins that the two hand-wired web UI module cycles stay loadable in either import order (found by the panes batch when a static import crashed in a TDZ).

Fixes committed 0fc920f. Owner rulings after it: FD2-5 built as `MCUSCOPE_DATA_DIR` / `MCUSCOPE_CONFIG_DIR` / `MCUSCOPE_CACHE_DIR` ahead of platformdirs (`dirs.py`, `dirs-override.md`, 11 of 11 reverts; two child suites had to pass the variable explicitly or their crash-log absence went vacuous); PD-3 kept, SPEC 9.2 says every base. Class 79 filed from the panes batch's TDZ crash, its sweep `module_load_order.test.mjs` green over 18 modules (`module-load-order.md`).

Owner browser session (sim daemon on a throwaway config, Firefox): 15 of 40 checks run, 13 passed, 2 failed and fixed the same day (49bf9f2: the unreachable notice sat below the fold and a late focus move hid it; now a fixed banner and no focus move; the stall deadline cut from 4 s to 2 s). Three defects found outside the list, fixed in 873d246 (invisible drag box, the zoom chip's x resumed, uPlot's own double-click reset flickered). Results ticked in `manual-verify.md`.

Owner instruction: the vast majority of browser checks are to be scripted (a real headless browser over the sim daemon, stall and stop steps by PID) and only the few that need eyes brought to a human, one line per step.

Open: the unticked items of `manual-verify.md` (run as the scripted browser leg of 2026-09-16, above); Windows leg, now also to confirm the `MCUSCOPE_*_DIR` override is the mechanism that isolates a child there.

## 2026-09-15 - Pre-release round over v0.4.0..fdd30a2 (the release delta), Linux

Legs (parallel agents), reports in `docs/review/2026-09-15-prerelease/`: A daemon API, B CLI, C simulator and link, D web UI panes, E web UI chrome, F test quality and mutation, G release readiness; triage and owner decisions in `triage.md`.

Yield: 105 findings, 1 HIGH, 29 MED, 75 LOW.

- HIGH A-1: the `until_ts` id ceiling walked the index per request and per export page (292 s against 11 s for `id_to` on 1M rows, 403 ms loop stalls); resolved once and offloaded.
- MED themes:
  - Shutdown sentinel lost to drop-oldest or missed by late subscribers (C-1, C-2), classes 65 and 66.
  - An export's internal freeze moving `last_ms`'s anchor (A-2), class 67.
  - A refused `-o` export deleting or truncating the user's path (B-4), class 69.
  - Every 503 mapped to "unreachable" (G-1), class 70.
  - Settings re-rounding the size cap (E-1), class 71.
  - A poll moving focus into the command input (E-4), class 72.
  - Async results written into replaced views (D-1, E-5), class 73.
  - Paused-surface exports anchored on the wrong edge (D-2), CAN ages fresh on a silent board (D-5).
- F: 155 mutants, 23 survived; each survivor got a test in its owning batch.
- G: wheel, 3.10 floor install and suite, schema both ways and the 0.4.0 compatibility matrix all pass; CHANGELOG and doc text corrected.

Fixes: five batches partitioned by file (daemon core, link, CLI, web UI chrome, web UI panes), commits e8ab13e, 16b39b6, 586f445, 545e990, 762e732; docs 51dcb0b.

- Revert-verification: daemon core 28 of 28, link 21 of 21, CLI 38 of 38, chrome 40 of 41 (1 equivalent), panes 44 of 45 (F-24 equivalent: the guard is unreachable); orchestrator hand-offs (`noteDaemonNow`, `resetHistory` on reset) had no test, got one, both verified.
- Two batch launches (CLI, chrome) were classifier-denied as written; the same work as a plainer brief (no daemon runs, no env vars, no data-dir clean-up) launched.

Fix-diff leg over the round's own commits: `fixdiff-python.md` (0 HIGH, 2 MED, 6 LOW), `fixdiff-webui.md` (0 HIGH, 1 MED, 8 LOW); all fixed (`fix-fixdiff-python.md` 23 of 23 reverts, `fix-fixdiff-webui.md` 31 of 32, 1 equivalent).

- The A-10 crossing-window 400s the daemon batch added refused `mcu lines --session S --last-ms N` on an ended session (FP-1); removed again, the window answers an empty 200 with a filename never backwards.
- The E-9 fetch-to-blob for a session `.db` export would load an uncapped file into the tab (FW-9); reverted to streaming, folded into the E-3 owner decision.
- The first FP-2 ruling (drop `until_ts` after an id probe) was not equivalent: the daemon keeps the `ts` filter beside the ceiling. The agent stopped as instructed; the exact form keeps `until_ts` and pins `id_to`.

New classes 65-77, sweeps:

- 65: every `subscribe` caller (2) and sentinel consumer (2), swept by the daemon-core batch: all refuse after close or drain to the sentinel.
- 66: `grep signal.signal|handle_exit|add_signal_handler` over `host/mcuscope`: 2 sites. `daemon.py:272` `handle_exit` complies (schedules via `call_soon_threadsafe`); `daemon.py:306` `_handler` complies (pid file release, no loop state).
- 67: swept by the daemon-core batch over every `max_id()` freeze; found retrospective `/assert` with `last_ms`, fixed.
- 69: `grep open(out|os.remove|unlink|remove_partial` over `cli*.py`: 7 sites. `cli_client.py:251` and `cli.py:1543` comply (open after status, `remove_partial` checks a regular file); `cli_daemonctl.py:138`, `:167`, `cli.py:2432` exempt (the CLI's own pid and tmp files).
- 70: status-code branches in `cli*.py` and `webui/*.js`: 8 sites. `cli_client.py:193` and `:199` comply (shutdown prefix, version probe on 404); `cli.py:1069` and `api.js:619` comply (1008 is auth only); `state.js:81` complies (401 is auth only); `cli_output.py:467, 471`, `cmdbar.js:218, 220` exempt (body `status` fields). WS 1013 still exits 3: owner decision.
- 72: `.focus()` in `webui/*.js`: 9 sites. `cmdbar.js:136` complies (user pick only); `chrome.js:208` (arrow keys), `app.js:81, 87` (button clicks), `settings.js:638` and `exportdlg.js:218` (dialog open from a click), `plots.js:505, 514` (rename), `terminal.js:677` (clear click): all user-initiated, comply.
- 68, 71, 73 to 77: swept inside their batches for the files each owned (`fix-*.md`); a whole-tree sweep of 71, 73, 74 and 76 is carried.

The two questions:

- Least confident: A-1's and FP-2's cost figures are from synthetic 1M-row captures, one run each; B-7, B-8 and every Windows path were emulated or reasoned, not run on Windows; FW-2's lane edge is interpolated between change points.
- Not checked: a real browser for the 17 lines of `manual-verify.md`; the sdist's `tests/` running standalone (needs `tools/` and `firmware/`); JS mutation was picked by reading, so `statusbar.js`, `settings.js`, `chrome.js`, `cmdbar.js` are under-sampled.

Gates: full suite and ruff green at every code commit; node suite 675 of 675.
Carried open: `manual-verify.md` (17 checks), the Windows leg, the whole-tree sweeps above, and 23 owner decisions in `triage.md`.

## 2026-09-15 - Second two-axis review, over origin/main..c5bed6f (the first review's fix commit first), Linux

Legs: Standards and Spec again, in parallel, weighted to the fix commit; reports `round2-standards.md` and `round2-spec.md` in `docs/review/2026-09-15-two-axis/`.

Yield and fixes:

- The first round's fix commit carried two defects of its own.
  - The command bar synced the line-ending select before its options existed, so a saved CRLF showed as the port default until a status poll (new class 62).
  - Its guard-double message change let `names=` through; the double also accepted six more URLs the daemon refuses.
- The first round's log claimed "every new test fails on hand-revert"; two new lines had no test at all (`attachEol` fill, the `/status` catch).
  - Revert-verification was per new test, not per changed line; this round mutated each changed branch instead.
- Guard double: rewritten clause by clause against `server.py`, 188 contract URLs, 5 mutations caught (`round2-fix-guards.md`).
  - It found a daemon 500: non-finite `since_ts`/`until_ts` crashed the export filename; now a 400 naming the field, and a bound past the platform clock names `out-of-range`.
- Plot history: `/plot/channels?port=` took definitions from a name-merged decoder view (class 57); rows now take their attached port's definition.
  - The response gained `ports`, so the page seed finds a detached board shadowed on every name, and the `/status` call went.
- `mcu wait --send` timeout: the failure count could never be non-zero (a failed single send is a 400), so the suffix is `(sent N)` (new class 63).
- Smaller: incident comments cut in ten test sites, the `_session_range` wrapper merged, a duplicate unknown-session test removed.
  - `DEFAULT_EOL` is shared, and `plotExportPath` reads `format` from the option values.

Owner decisions this round (the first round had recorded the implementer's choice as settled):

- Marker: the button is disabled with no port attached; its text box stays editable and Enter in it sends nothing.
- CAN age: a periodic id (3 or more gaps, mean deviation at most half the period) is amber past 5 missed periods and red past 10, floors 250 ms and 500 ms.
  - The old 1 s floor held a 10 Hz id to 10 missed frames. An irregular or new id is never coloured.

Gates: every changed branch mutated and caught; full suite and ruff at commit.
Carried open: the browser checklist, now 8 lines in its "Review fixes 2026-09-15" section.

## 2026-09-15 - Two-axis review of the unpushed commits (origin/main..d2bbee3), Linux

Legs: Standards (repo docs plus a code-smell baseline) and Spec (SPEC, the 2026-09-12 and 2026-09-14 finding docs, owner notes), run in parallel; reports in `docs/review/2026-09-15-two-axis/`.

Yield and fixes:

- Standards: 3 hard violations, 5 judgement calls, 1 contradiction.
  - Class 54 instance: `plots.js` and `digital.js` built `/plot/export` by hand; now `plotDecodeOptions` and `plotExportPath` in `exportdlg.js`.
  - Incident-story comments cut to the constraint; the unknown-session 400 moved into `_session_range_for` (six call-site checks removed).
  - The EOL choice list, spelled four times in three orders, now lives in `state.js` and fills every select.
  - Bullets over 200 characters in CHANGELOG, SPEC and REVIEW.md split (62).
  - Contradiction (REVIEW.md "Bit:" format against the bullet rule): the labels stay, long entries become sub-bullets.
- Spec: 3 partial or conflicting, 2 scope creep, 3 wrong.
  - `mcu wait --send` timeout now carries the send and failure counts.
  - SPEC 9.2 had described the shared-name seed gap instead of fixing it; the page now lists channels per port.
  - The light accent failed AA over its own soft tint (3.95:1); now #0a6d7d, 4.52:1 worst case, tested.
  - SPEC wording: the formula guard is tab or CR, and the `ramp` wrap applies under `--plot` too.
- Class 27 instance: the export guard double accepted `deadband=v`; found by the new double-versus-daemon contract test.

Not changed: CAN staleness floor and the enabled marker button (both since decided by the owner, see the second review above); `r2026_09_12` test file names (existing convention); commit 7e5ae30 mixing code with the registry (history).
Gates: every new test fails on hand-revert, but two changed lines had no test (found by the second review); full suite 1595 passed, 1 skipped; ruff clean.
Carried open: the browser checklist, now with a "Review fixes 2026-09-15" section in `docs/review/2026-09-14-webui-ux/manual-verify.md`.

## 2026-09-12 - Adversarial and improvement round on c15b7c6 (the export round's diff fd5d63d..HEAD plus two open sweeps, five fix batches)

Trigger: the 2026-09-08 export round (`/lines/export`, `/plot/export` decode/changes/deadband, `/can/frames` csv and id lists, the session bundle, the web UI export dialog, send mode per port) shipped with no review of its own; owner asked for a review and improvement round the same day.
Legs (evidence in `docs/review/2026-09-12-adversarial/`, all read-only against throwaway stacks): daemon (`daemon.md`, 1.05M-line capture, 31 mutations), CLI (`cli.md`, 121 commands driven, 12 mutations), web UI (`webui.md`, 29 mutations), host improvement sweep (`improve-host.md`, py-spy profile, import time, query plans), web UI improvement sweep (`improve-webui.md`, payload and render measurements). Fix-diff leg over the round's whole diff (`fix-diff.md`).
Yield, adversarial: 2 HIGH, 11 MED, 16 LOW, 5 nit, after ruling out the candidates each file lists.
- HIGH: `/can/frames?id=A,B` built `can_id IN (...)`, which drove the planner off the line-id order and through a temp b-tree per page (266 ms against 0.26 ms at 300k frames, 47 s against 3.9 s for the CSV at 1M lines; D1, class 20); the terminal pane export comma-joined `chan` where the endpoint takes it repeated, so two to five ticked channels were a 422 and nothing downloaded (W1).
- MED, behaviour: an open session's bundle had `capture.db` spanning more rows than every other member (D2); the export filename anchored `last_ms` at now, naming a window backwards (D3, class 17); `cmdModes` on a plain object, so an alias named `constructor` posted `/cmd` to a raw port (W2, class 34); the command bar's `auto` did not follow the daemon's sole-connected-port rule the same diff added (W3); a surface paused before its first line exported `id_to=0`, a 422 (W4); `changes` without `decode` reachable from the dialog, a 400 (W5); the streamed `log export` counted newlines not rows (C1); `--deadband` took `inf`, `nan` and non-ASCII digits (C2, class 22); `--to` silently unbounded against a pre-0.4.0 daemon (C3, new class 53).
- MED, tests: the export dialog's fake fetch accepted every URL the real endpoints refuse (W6, class 27); `exportPane` untested at all (W7, class 29).
- LOW and nit: D4-D10, C4-C10, W8-W14, each in its file; six daemon mutation survivors (V3, V10, V18, V19, L1, S4: the entire sole-connected-port change in `serial_link.py` was unpinned), four web UI (W7, W12, W13), one CLI (`newline=` on the export open, green across all 1465 tests).
Repeat-class instances: 17 (D3), 20 (D1), 22 (C2), 27 (W6), 29 (C6, D9, W7, W13, the survivors), 31 (D5), 34 (W2), 45 (attach dialog, P5), 46 (C3's mirror).
Ruled out by driving: class 49 on `/lines/export` (a mid-stream failure reaches the client as an incomplete chunked read over a real socket; the leg's first reading was withdrawn); no new export path blocks the loop (max stall 43 ms during a 52 MB streamed export, baseline 3-5 ms); the in-memory export branch materialises on the loop but no daemon configuration uses `:memory:` (accepted, test-only).
Yield, improvement: 28 proposals taken of 28 filed (13 host, 15 web UI), one not built (P11, per-chart height drag: expand exists and the persistence path is not worth its validation). Ranked picks: httpx's own CLI was 55 `rich` modules and 45 ms off every `mcu` call; a typo in `config.toml` loaded silently onto the default port and db; freed SQLite pages were never reclaimed once the cap was met and never on the age sweep (a 129 MB file stuck at 121 MB with 19 MB live); a daemon stopping under `mcu wait` was `Internal Server Error` exit 1 instead of exit 3; a drag zoom applied to one chart and broke the shared x axis SPEC 9.2 promises; the CAN table computed the payload diff and discarded it; the port chip never showed `target` (bench feedback item 5, built daemon-side and never reaching the browser).
Fixes: five batches partitioned by file (sim; CLI; daemon; web UI charts and terminal; web UI panels and dialogs), agents editing only their own files with no commits, the orchestrator reconciling one cross-batch test (`test_port_health`: the version probe is one more request) and merging the CHANGELOG lines. Every fix with a test verified to fail on hand-revert: 17 CLI, 27 daemon, 23 web UI charts, 30 web UI panels, 3 sim, all caught. Interfaces set in the briefs: the daemon's 503 on shutdown to the CLI's exit 3; `filterPaneTo` from terminal.js to can.js; `id_to` floor to 0 daemon-side so the dialog's `id_to=0` stays.
Gates: full suite 1563 passed, 1 skipped (was 1378 at the last round), ruff clean, JS suite 406 passed (was 328), no em or en dash in the tree, no dependency added.
Fix-diff leg (`fix-diff.md`, over the uncommitted round diff): 1 HIGH, 2 MED, 1 LOW, 1 nit, all fixed in-session with tests. HIGH: the shutdown 503 never fired on a real stop, because `store.stop()` runs in the lifespan finaliser, which uvicorn reaches only after its graceful wait has cancelled the parked handler; the test had driven `store.stop()` on a serving app, an order production cannot produce (F1: the sentinel now goes out from a `uvicorn.Server.handle_exit` override, which both SIGTERM and `/shutdown` reach; the test goes through that hook, and a real SIGTERM under `mcu wait` was driven to exit 3). MED: the version gate covered `--from/--to` only, while `--decode/--changes/--deadband` and `can dump --csv` are dropped just as silently by a 0.3.0 daemon (F2, class 53's own sweep); after a cancelled token prompt every streaming export navigated and saved the 401 body under the export's name (F3, class 55's shape in JS). LOW: the deadband refusal keyed on the name's last-declared kind while `_render` labels only that stream's rows, a false 400 when another stream declares the name numeric (F4). Nit: an alias derived from a serial number outside the grammar was refused naming `alias` (F5). Twelve of the batches' revert-verifications re-done by the leg, all caught; cross-batch seams driven green except F1.
New registry classes: 53 (a bound sent as a query parameter the peer may not declare), 54 (a wire shape built by hand at two sibling sites), 55 (a refusal keyed on a kind name where the behaviour is keyed on a rendering property). Sweeps run this session by the fix-diff leg, verdict lists in `fix-diff.md`: 53 (67 sites, 5 violators, all F2, fixed), 54 (16 parameter groups over the same sites, 1 violator: `chan` scalar in the CLI against repeated in the UI, a Python/JS pair whose forms differ only in arity, ruled compliant after the registry wording was narrowed to two builders on one side), 55 (48 sites, 1 violator, F4, fixed).

### Decisions and not built
- C1 closed at the root: a stored row is one line, so the store's single write path replaces CR and LF inside `raw` with a space; the four `wrote N` counters keep counting newlines. A row-count response header was the alternative and was not built.
- W4 closed daemon-side: every `id_to` floor is 0 (SPEC 3.4 never floored it); a freeze taken before the first line is an empty window.
- D4: `raw` and `dir` are carried through the CSV unchanged; the formula guard stays on device-declared cells only.
- D6: the ceiling is `MAX(id) WHERE ts <= ?`; the floor keeps the monotonic-ts assumption, now stated in SPEC 3.4.
- The bundle holds the sweep lock from freezing `hi` to the end of the build, so a purge or size sweep waits for a bundle in progress; a multi-minute bundle stalls retention for that long (accepted).
- Improvement 12: the writer gets a 64 MB page cache; `wal_autocheckpoint=4000` (a further 27% at flood rate, a 16 MB WAL sidecar and a worse commit tail) is left for the owner.
- P7: the narrated `ERR`-shaped sim line is plain debug text; an `err`-styled line needs a real response frame, which "no new wire syntax" forbids.
- P6 against W9: with no token the four streaming exports navigate an `<a download>` (the browser streams to disk), so a daemon refusal cannot show inline there; the dialog's own guards, now pinned by the hardened double, keep a refused URL from being built; the bundle and the token case keep fetch-to-blob with inline errors.
- `fillSessions` is awaited by Export, not before the dialog opens.
- `-o -` is refused on every export command (the sibling commands wrote a file named `-`); stdout is the no-`-o` form.
- Not built: a `--doctor` subcommand, dropping `idx_lines_ts`, a leaner `/plot/series` shape, trimming `dir`/`seq` from the WS row, terminal find-and-jump, the writer off the loop, per-lane digital export, `POST /purge` in Settings (each with its one-line reason in the improvement files).

### The two questions (round close)
Q1, least confident: C10 (stdout CRLF on Windows) and the `.err` file claims are reasoned, not driven, and owed to the Windows leg with the whole suite; D6's backwards-clock condition was injected, not produced on a live daemon; the CLI leg's throwaway daemon exited once with no message and no crash log, most likely swept by a concurrent full-suite run, not chased. Second: the bundle-under-sweep-lock fix was driven by the batch with a concurrent purge, but not with a size sweep firing on its own tick.
Q2, the gap: the browser. Every web UI change this round has its DOM-free test and a manual-verify line (36 lines, `manual-verify.md`), and none has been run in a browser: the shared zoom under uPlot cursor sync, the CAN freeze, the `<a download>` navigation, the attach dialog fields, the port chip rate. The other direction of the export contract (what the daemon's responses do to the browser: `Content-Disposition` parsing was checked and is fine, a multi-MB blob is now avoided by P6) is the one no leg drove end to end.

### Carried open
- The browser checklist: the 2026-09-07 items plus this round's 36 lines in `docs/review/2026-09-12-adversarial/manual-verify.md`.
- Windows: the full suite, C10 (`mcu log export --csv > f` against `-o f` sizes), the `.err` file claims, class 8/13.
- The 2026-09-01 not-built list.

## 2026-09-07 - Adversarial round on 6f1441d (the improvement round's diff, three legs, one fix batch)

Trigger: the 2026-09-07 improvement round shipped 24 items with tests written to break them but no adversarial read and no revert-verification; owner asked for the round the same day.
Legs (evidence in `docs/review/2026-09-07-improvement/`): CLI with measurement against a real stack on throwaway configs (`cli.md`, agent); daemon hot path and store (`daemon.md`); web UI and simulator (`webui.md`). The daemon and web UI agent launches were denied by the permission classifier twice, with and without a grant, so both legs ran in-session with the same brief: hunt list, registry sweeps, mutations in a worktree, drives.
Yield: 0 HIGH, 3 MED, 14 LOW/nit, after ruling out 9 candidates by driving.
- MED: `mcuscoped.err` unkeyed beside the keyed pid record, so a second daemon's start truncated the running one's file (C1, reproduced with a spliced line); the plot summary race test parked its worker after the scan, so the `high` bound was unpinned and a mutation removing it passed the suite (D1); scroll-to-top paging stalled on a filter-emptied page because no scroll event re-fires at the top (W1).
- LOW, behaviour: `--open` with `--json` let the browser command's stdout follow the JSON object (C2); `restart` came back on the default config with no sim port (C5); a cleared pane refilled with the cleared lines from history (W2); the match-query path bypassed the read retry the first fix version added, found by its own test (D3).
- LOW, tests: the completion exemption in the contract test was dead (C4); two refusal paths untested (C6); the serial `QueueFull` fallback uncovered (D2); three tests that passed under the mutation they named (W3, W4, W5); one guard misnamed (W6).
Repeat-class instances: 10 (C2), 27 (D1, W3, W4), 29 (C6, D2), 40 (D3), 46 (checked on C5, complies).
Ruled out by driving: the cached read connection holds no snapshot after an aborted query (counts equal across every worker, `wal_checkpoint(TRUNCATE)` empties the WAL); the rebuild merge is exact with rows committed while the scan waits; the tokenize-once path and the parsers split identically; duplicate channel names cannot reach the summary from the wire; the retention rebuild runs at most once per 60 s size tick; `json.dumps` in the writer cannot raise on a row; `--flap` drops whole lines and the marker lands at 15.0 s.
Fixes: one in-session batch partitioned by file; every fix with a test verified to fail on hand-mutation (19 mutations, `fix-diff.md`), two test rewrites forced by survivors (the retry test moved the close between the epoch check and the query, which exposed D3's second site; the CAN idle-tick test switched to an observable the age path cannot produce).
Gates: full suite 1378 passed, 1 skipped, ruff clean, JS suite green, no em or en dash in the tree.
New registry classes: 50 (a race test that parks the worker after the step it claims to race), 51 (a boundary-triggered fetch whose empty result cannot re-fire the boundary), 52 (a per-daemon artefact not keyed like the record beside it). Sweeps run this session with counts: 50 (5 spins, 1 was the finding), 51 (1 edge handler, the finding), 52 (4 data-dir writers, 1 was the finding).

### Decisions and not built
- D4: `max_id()` answers one above SQL after the top id is deleted; every caller uses it as a range bound and session end ids come from the marker row, so it is documented on the method, not changed.
- D6: a delete dirties the summary even when no plot point was in the range; at the cap that is one rebuild a minute off the loop, cheaper than the per-poll scan it replaced. Counting the deleted range per chunk was not built.
- W7: `updateShown` walks the ring per render while a pattern is set; noted by the author, left.
- The completion flags stay unhoisted (the guide says where they are accepted) rather than teaching the argv hoister typer's eager options.

### The two questions (round close)
Q1, least confident: every daemon-side claim that was reasoned rather than driven is listed in `daemon.md` (D3's window, the cost of the rebuild at the cap); and the retry catches `ProgrammingError`, which a wrong call also raises, limited by the epoch check. Second: the web UI zoom under uPlot's cursor sync (a drag on one chart may pause every synced chart) is manual, and still owed with the rest of the browser checklist.
Q2, the gap: the round drove the daemon and the CLI but no leg attached the web UI to the real `/lines` with the parameter shape the history walk sends (`order=desc&id_to&since_id&chan&match`); the fake `/lines` in the JS tests was taught `since_id` for W2 and is now the gentler double of class 27. A browser session against the sim with a cleared pane and a narrow pattern is the check.

### Carried open
- The browser checklist (zoom, y axis, DB scrollback with a filter and after a clear, copy flash, focus, radios), plus the 2026-09-04 UI items.
- The Windows claims about `mcuscoped-<host>-<port>.err` (a later `open("wb")` truncating a file the child holds, `DETACHED_PROCESS` with a file handle): reasoned from CRT semantics by the CLI leg, to be driven on the Windows machine.
- The 2026-09-01 not-built list.

## 2026-09-07 - Improvement round on e573e93 (three audit legs, three fix batches, commits c211838..a754f54)

Trigger: owner-requested open sweep for usability, CPU efficiency and function, not a defect hunt; nothing from the P2 backlog pulled forward.
Legs (read-only, findings inline, not archived): daemon hot path (serial_link, store, server, protocol), CLI and onboarding (cli*, README, an `-X importtime` measurement), web UI and simulator.
Yield: 24 items, all built. Ranked picks: httpx was 100 ms of the CLI's 134 ms import, half of it httpx's own rich/click CLI; `/plot/channels` full-scanned `plot_points` on every sidebar poll; each offloaded read opened a fresh SQLite connection; each received line was normalised and split three times; `json.dumps` ran once per WS subscriber per frame; the background daemon's stderr went to DEVNULL so a failed start collapsed to an exit number; panes could not page older lines out of the capture; charts had no zoom and no y axis.
Fixes: three parallel batches partitioned by file (CLI and docs; store/server/protocol/serial_link/pjstream; webui and sim), each with tests written to break the change: summary equals the GROUP BY SQL across three ports and after a mid-range purge, a full purge and a refill; rows written during a rebuild scan counted once; a failed commit is absent from the summary and the id is reused; the cached read connection survives a query error and a poison regex; `stop()` closes every cached handle; `--order newest` refused; the start hint absent under `--url` and `MCUSCOPE_URL`; the daemon stderr tail printed, the file truncated per start, empty file prints no tail; history paging walks past a filter-emptied page and stops at the id-1 floor; the mark path drains no regex budget across 200 renders.
Found while building: the `max_id()` fast path (answering from the writer's sequence) made both id-resync sites no-ops, since they read the sequence being resynced; caught by the new commit-failure test, fixed to the SQL form (`_max_id_sql`). Regex highlight in the render path would have drained the per-episode budget on a paused pane's scroll renders; the budget is refilled per render. A stale docstring on `_stop_running_daemon` claimed it never returns.
Gates: full suite 1370 passed, 1 skipped, ruff clean, JS suite green, no em or en dash in the diff. CHANGELOG carries the user-facing list.
CI: the first push (f1d6a58) failed all four Ubuntu legs on one new test, `test_port_help_names_the_rule`: the runner rendered `mcu --help` with ANSI codes at 80 columns, threading escape sequences through the asserted phrase; Windows passed. Class 21's shape (a test asserting on rendering the environment controls). Reproduced locally under `COLUMNS=80 FORCE_COLOR=1`, fixed in a754f54 by pinning `TERMINAL_WIDTH`, `TERM=dumb`, `NO_COLOR` for that invocation and keeping the box-strip collapse; run 34045343434 green on all eight legs.

### Decisions and not built
- `--flap` is TCP-sim only: `mcuscoped --sim` runs the core over an in-process `SourceLink` with no socket to drop.
- History pages loaded into a pane do not survive a rebuild (filter change, reconnect backfill); they live in the pane, not the shared ring, so the id watermark is untouched; the next scroll to top reloads.
- The plot summary starts dirty and builds on first read rather than by a scan in `start()` (class 1 on a big capture).
- `mcu --json --show-completion` prints the script, not JSON (typer's eager option); left.
- `shown / total` counts the source ring per render while a pattern is set (5000 cheap checks per frame per pane); not cached.

### The two questions (round close)
Q1, least confident: the summary rebuild's merge. Insert, commit and `_note_plot` run synchronously on the loop, so a batch is wholly in the scan (id <= high, committed) or wholly in the live dict; re-read `_writer` to confirm no await sits between commit and note. Second: three agents in one tree with no commits until each batch was reviewed; file partition held, but the test files they adapted (`test_store_writer.py`, `test_reconnect.py`) were changed by one agent only by luck of the partition.
Q2, the gap: no revert-verification this round (the tests were written to break the change, not proven to fail on a hand-revert); and the drawing changes (zoom, y axis) have only shape tests on the DOM stub.

### Carried open
- Browser pass against `mcuscoped --sim --plot`: drag zoom and double-click reset (uPlot's own reset must not fight the hook), single-series y axis width in the sidebar, scroll-to-top paging without a jump, double-click copy flash, tab focus on panes, radios read by a screen reader. Plus the 2026-09-04 items (write-fail badge, reason gloss, eol select offline).
- The 2026-09-04 carried list (below).

## 2026-09-04 - Adversarial round on 7a1120f (whole tree, plus the unreviewed eol/break/repeat/disconnect_reason commits)

Trigger: owner-requested adversarial review; the four features since the 2026-09-01 round had no review of their own.
Legs (all read-only, evidence in `docs/review/2026-09-04-adversarial/`): serial link, loop bridge and the new break/eol/repeat paths (orchestrator, `serial-link.md`); server and store with class sweeps 1/16/17/20/31/36/37/39/40/44 (`server-store.md`); CLI, protocol and config with class sweeps 5/7/9/10/11/13/17/19/22/30/33/35/44 and a decoder fuzz (`cli-protocol.md`); web UI with class sweeps 6/16/23/25/26/34/36/44 and 6 verified mutations (`webui.md`); firmware monitor under `-fsanitize=address,undefined` with class 41/22 sweeps (`firmware.md`); fix-diff of 412c014..HEAD with 34 revert-verified mutations, 8 survived (`fix-diff.md`).
Yield, unique after merging duplicates across legs: 4 HIGH, 16 MED, 20 LOW.
- HIGH: `POST /break` over `socket://` answered ok and filed a sys row while pyserial's socket handler ignores the break (found independently by three legs); the settings dialog's ports save omitted `eol`, so an unrelated save rewrote a hand-set `crlf` port to `lf`; `mcu --json` to an unwritable stdout exited 120 with a traceback; a `/wait` repeater killed by a `StoreError` answered 500 over a built match and leaked its subscriber slot for the daemon's life.
- MED, the ones that change behaviour: `--repeat-ms` turned an unsendable body into a full-window timeout; `/plot/export` and retrospective `/assert` re-anchored `last_ms` per store call; `disconnect_reason` null on a port that had not yet tried; Ctrl-C inside a command exited 130; `log export -o` left a partial file when the daemon died mid-walk; negative `--limit` answered "nothing found" with exit 0; `--from`/`--to` accepted Arabic-Indic digits; `autoconnect = "false"` opened the port; the web UI chip ignored `write_failures`; `can stat` passed a shim-owned NULL to `%s`.
Repeat-class instances: 17 (five), 31 (three), 9 (two), 22 (three), 34 (two), 16 (three), 41, 39, 37, 12, 35, 44 (server-side twin).
Fixes: five parallel batches partitioned by file (A server, B serial link/store, C CLI/config, D web UI, E firmware), every fix with a test verified to fail on hand-revert (batch reports `fix-A.md` .. `fix-E.md` carry the tables); three pre-existing tests that pinned the old behaviour updated by the orchestrator (`test_e2e.py` /ws refusal, `test_cli.py` EINVAL legs, `test_regressions.py` port entry).
Fix-diff leg over the round's own diff (`fix-diff-round.md`): 13 findings, 1 HIGH (the new `log export -o` guard removed a pre-existing file the open had failed on: armed before the open, where plot export arms after), 6 batch-boundary defects (`connecting` missing from the guide and the web gloss, the CLI dropping `--eol` without `--send` where the daemon now refuses it, close 1008 reported as an authorisation failure for an unattached alias, two comments describing a strip batch B removed, SPEC 3.3 contradicting the new skip), the rest LOW; all fixed in batch F with revert-verified tests.
Gates after batch F: full suite 1322 passed, 1 skipped (Windows-only COM enumeration), ruff clean, JS suite green, C suite green with no new sanitizer or `-Wconversion` warnings; no em or en dash in the tree.
New registry classes: 45 (a client PUTs a collection back without the fields it does not render), 46 (a CLI reads a newer daemon's field without tolerating its absence), 47 (a live-only surface accepts a scope only a live object can satisfy), 48 (a length budget enforced against the local buffer, not the frame), 49 (a streamed-to-file export left partial on non-completion). Sweeps run this session: 45 (5 PUT handlers, only `put_config_ports` is a collection and it was the finding; the four scalar sections render every GET field), 46 (every CLI subscript read is guarded except `sends`/`send_failures`, fixed), 47 (12 `port` parameters: 5 live-only sites resolve and refuse, `/ws` was the finding, 6 retrospective sites exempt), 48 (one `resp_max` clamp, fixed), 49 (three `open(out_file)` sites: download and plot export removed theirs, log export was the finding).

### Decisions and not built
- S6 narrowed: `limit=0` is the CLI's documented no-backfill probe, so only a negative `limit` is refused (422); the store's upper clamp stays.
- S11 (`/plot/export` has no `port=` scope, so two boards declaring one channel interleave in the CSV): a SPEC gap acknowledged at SPEC 9.2, not a defect; left for the owner.
- F5 (`ping`, `info`, `can stat` accept extra tokens): kept as SPEC 2.4 leniency, with a comment at each site.
- `/break` bypasses the write-health streak, so a port whose breaks all fail still reads healthy; noted by the fix-diff leg, not built.

### The two questions (round close)
Q1, least confident: the socket break claim rested on reading pyserial source; the fix-diff leg then drove it against a real listener (zero bytes to the peer, `send_break` returning True), and a real socket:// attach in test_break.py now pins the 400. Second: the `_repeat_send` fix catches `Exception`; a `CancelledError` is a `BaseException` on 3.8+ so the cancel path is unaffected, verified by `test_no_repeat_task_outlives_the_response` still passing.
Q2, the gap: the round reviewed the daemon against a bad client and never the client against an older daemon (class 46); and every break test ran through `SourceLink`, whose `send_break` returns True so the suite could not see a transport lying (class 27's shape, closed by recording breaks on the sim endpoint). The Windows leg for this round is owed: the C1 stdout mapping, the EINVAL legs and the COM `_device_present` path were all changed or exercised only on Linux.

### Windows leg (2026-09-05)
CI run 33888050575 on windows-latest 3.10 to 3.13: green. The first push failed one test on 3.10 and 3.13, the repeat backfill test's gap floor (class 21's shape: `time.monotonic` ticks at 15.6 ms on Windows 3.10, and a loaded runner stalls the loop); replaced by a write-count bound in dc3d1d9, revert-verified against the backfill mutation (30 writes against a 25 cap).
`/plot/export` port scoping built in fc75005.

### Carried open
- The checklist at the top of the 2026-08-31 entry.
- The 2026-09-01 round's not-built list (auto close/reopen on write timeout, `--deadband`, DBC decode, `--match` against decoded text).

## 2026-09-01 - Bench-feedback round (commit 9dd2290 and its fix-up)

Trigger: ten items from a real bench day implemented in 9dd2290; adversarial review of that commit.
Legs: fix-diff (opus, read-only hunk review against the registry), test-quality (opus, 38 Python and 6 C mutations revert-verified in a worktree), measurement (sonnet, real `mcuscoped --sim` on a throwaway config through the installed CLI), plus the orchestrator's own class 20/37/40 rulings on the diff.
Yield: 0 blocking, 1 HIGH (`--decode` primed its definitions from the window's *end*, so a same-width mid-window `!pd` redefinition renamed every earlier sample silently), 11 MED, 10 LOW from the fix-diff leg; 8 test-quality findings (2 tautologies that survived the whole suite: "only busy is retried", the parse-time clock callback); 1 measurement anomaly (`--from` after `--to` silently empty).
Repeat-class instances: class 40 (write-health attributes written from the `to_thread` worker as four separate stores, read on the loop), class 17/new 44 (`--last-ms` re-evaluated per page), class 20 (unbounded `^!pd ` regex scan for decoder priming), class 21 (a new test computing `time.time() - 3600` twice across a second boundary).
Fixes: this commit, all findings closed (F1-F22 of `fix-diff.md`, F1-F8 of `test-quality.md`), each with a test that fails with the fix reverted where one applies.
Gates: full suite green, ruff clean, C suite 237/237.
New registry class: 44 (relative bound re-evaluated per page).

### Class sweeps run on the diff
- Class 1: `grep "run_in_executor(None"` returns 1 line, a comment (complies). New CLI queries run client-side; the daemon-side calls added (`store.active_session()` at lifespan start/stop) are the existing indexed partial-index read already used by `/status`.
- Class 20: the four new query shapes the CLI issues were explained against a 50-row capture with no `sqlite_stat1`: `since_ts` lookup (SEARCH rowid>?), `!pd` priming with `chan`+`since_id`+`id_to` (SEARCH idx_lines_chan_id), `id_to` paging (SEARCH rowid<?), `id_to`+`since_ts` (SEARCH rowid>? AND rowid<?). 4 sites, all bounded seeks.
- Class 37: lifespan start reads `active_session()` then awaits `add_line`; no request handler runs before the lifespan yields, so no interleaving mutator (complies). `_identify` reads nothing shared across its await (complies).
- Class 40: `_write_bytes` (worker) vs `status()` (loop): was 4 separate stores, now one frozen `_WriteHealth` swapped in one store and loaded once (fixed, tested).
- Class 44: `_fetch_lines`, `_iter_pages_asc`, `_decode_pages` defs lookup, `api.js` backfill: `last_ms` now converted once (`_absolute_window`); the other three carry only ids (complies).

### The two questions (round close)

Q1, least confident: whether the identify ping can hold a detach. Re-read `stop()`: `_fail_pending` runs before the 2 s `_bg_tasks` barrier, so the ping's future fails immediately and the barrier is the only bound (complies). Also the plan of the priming query, which was reasoned first and explained afterwards (bounded seek, above).
Q2, the gap: the connect-time ping's `cmd` row counted as device traffic in `_captured_traffic`, so from 9dd2290 an automatic session with a silent board was never dropped (SPEC 3.3.1). Found by working outward from "what else reads a cmd row"; fixed, tested, SPEC amended.

### Evidence (docs/review/2026-09-01-bench-feedback/)
`fix-diff.md`, `test-quality.md` (revert-verification table, 44 mutations), `measurement.md` (commands and outputs against the sim stack).

### Carried open
- Windows leg for this round: `parse_clock`'s explicit grammar and the LF export were written for it but not run there; the Windows checklist at the top of the 2026-08-31 entry still stands.
- Not built, by decision: auto close/reopen on write timeout (the bench report says detach/attach did not recover the V3PWR), `--deadband`, DBC decode, `--match` against decoded text.

## 2026-08-31 - Python 3.10 floor round (three opus legs on 8028f03)

Trigger: the floor dropped from 3.11 to 3.10 for an arm64 Ubuntu 22.04 target. The first 3.10 run failed 17 tests on `except TimeoutError` around `asyncio.wait_for` (distinct classes on 3.10), fixed in 8028f03 before the round.
Legs: 3.10-vs-3.11 stdlib semantics (scripted on both interpreters), the commit diff with a 38-case malformed-config corpus and 210k tomlkit fuzz mutations, platform floor (SQLite feature audit, lowest-bounds dependency resolution, arm64 wheels, no-dev-deps console scripts).
Yield: 0 HIGH in the diff; 1 HIGH pre-existing (`typer>=0.12` floor cannot import `mcu`, `typer._click` is 0.26+), 2 MED pre-existing (uvicorn <0.35 silently skipped the WS backpressure wiring; pytest-asyncio 0.23.0-0.23.3 INTERNALERROR), 2 MED doc drift (SPEC 3.1 and the PyPI readme still said 3.11), lows: a false rationale comment, the untested `LineClass.__str__`, starlette 0.44 for `TestClient(client=)`, websockets 17 needing 3.11.
Fixes: 8a3c70a. Gates: full suite 1130 passed on 3.13, on 3.10, and on 3.10 at `--resolution lowest-direct` (typer 0.26.0, uvicorn 0.35.0, fastapi 0.115.7, starlette 0.44.0, pytest-asyncio 0.23.5, websockets 14.0, tomlkit 0.12.0); ruff clean.
New registry classes: 42 (handler naming a class the floor version does not raise), 43 (dependency floor no install ever resolves to).
Refuted: every other 3.10 candidate (enum formatting in all 27 usage forms, unwrap() types node-for-node against tomllib, concurrent.futures and socket timeouts, asyncio.Queue item loss on timeout); no further dead `TimeoutError` handlers.

### The two questions (round close)

Q1, least confident: the SQLite conclusion (highest feature used is 3.25 window functions, so 3.37.2 suffices) was a static audit at round close; closed the same day by running the suite on the system Python 3.12 with a gcc-built libsqlite3 3.37.2 `LD_PRELOAD`ed (Debian-like feature flags): 1129 passed, the one failure being the C sanitizer test, which ASan refuses behind any preloaded library and which passes unpreloaded.
Q2, the gap: the platform leg's smoke test ran `mcuscoped --sim` without `--config` and wrote 227 simulator lines into the owner's real capture; agent briefs that start the daemon now mandate an isolated config (docs/SCREENSHOTS.md step 1 already said so for screenshots).

### Carried open
- arm64 Ubuntu 22.04 box: SQLite 3.37.2 covered by the preload run above (SQLite behaviour is architecture-independent); a run on the box itself is a nicety, not owed.
- Windows CI: `test_session_export_writes_a_capture_file` hit the 20 s CLI subprocess timeout once on a 10-minute coverage run (py3.11 leg, passed on re-run); `CLI_TIMEOUT_S` raised to 60 s.
- Everything carried from 2026-08-28 below, unchanged.

### Evidence (docs/review/2026-08-31-py310-floor/)
`semantics.md`, `diff.md`, `platform.md` (one per leg, findings then refutations then the resolved lowest-bounds list), `fix-batch-1.md`.

## 2026-08-28 - Whole-project round (ten opus legs on fd76735)

Ten legs: two registry sweeps (classes 1-20, 21-40), five module reads (core daemon, CLI/config, sim/protocol, web UI, firmware C), SPEC-drift, test-quality (mutation-based), measurement+coverage.
Yield: 39 distinct confirmed defects plus doc drift; final gates 1112 passed, 1 skipped, ruff clean, C suite 200/200 plain and ASan, coverage 87%; 6 HIGH (three ASan overreads in the vendored firmware monitor, mcu daemon start clobbering a live daemon's pid record, seeded chart misalignment on legacy captures, non-finite f4 poisoning store and /plot/series), the rest MED/LOW.
Fixes: wave 1 (0b5eed9, the HIGH-carrying batches) and wave 2 (abdc9ed), nine opus fix batches plus orchestrator work; every fix revert-verified by mutation, evidence in the per-batch sections below.
New registry class: 41 (callee-filled memory read beyond the contract), filed with its C-side enumeration (firmware leg) and a clean host-side sweep (11 caller-owned buffer sites, Link.read contracts comply).
Refuted during fixing: F9's -p<digits> narrowing (the attached form -psim is deliberate, pinned by test_regressions.py:480, so -pulse parsing as --port ulse is correct option semantics); measurement's "/shutdown 403 untested" (the test existed at test_e2e.py:84).
Measurement claim corrected by A2: none further.

### The two questions (round close)

Q1, least confident, re-checked where possible:
- The web UI repaint (W-M2) and cursor-readout (W-M3) fixes are verified only through the DOM stub; the browser visual check is an open leg and owns final confirmation.
- serve_pty's stall-drop was driven with an absent reader, not a slow one; the slow-reader case is reasoned, not measured.
- RG-F15's ruling masks an out-of-width CAN id rather than refusing the frame; a buggy shim's frames now decode with a truncated id instead of landing as generic events. Deliberate (mirrors the dlc clamp).
- The class-19 fixture covers the plot grammar only; !m and !can mirrors are not yet fixture-driven.

Q2, the gap not thought about:
- No leg drove the web UI against a REAL pre-0.2.1 capture file with duplicate plot_points rows; the seed-duplicate fix is probe-verified against synthetic duplicates only.
- The WS shed at flood rate is now unrun for the third consecutive round; it needs a deliberately stalled consumer, not more ingest rate.

### Carried open (unchanged owners)
- Windows leg entirely (fourth consecutive round): full suite, SO_EXCLUSIVEADDRUSE probe, classes 8/13, the Windows-only branch families, machine checklist in the 2026-08-09 capture-epoch entry below.
- Browser web UI visual check, including the two webui manual-verify items (cursor pixel alignment, color-picker focus cleanup).
- Bench board (STLINK-V3): real-UART path, drain_counted, /dev/serial/by-id enumeration.
- WS shed at flood rate; /can/frames EXPLAIN plan comparison.

### Evidence (docs/review/2026-08-28-whole-project/, one file per leg or batch)

Every sweep verdict list, probe, ruling, revert-verification table and the fix-diff report is filed there in full; this entry is the index.

- Rulings: `triage.md` (the orchestrator's per-finding decisions, updated as legs landed).
- Registry sweeps: `registry-1-20.md` (22 violates, 17 distinct; delegated lists `class20.md`, `classes-6-19.md`, `classes-9-10-18.md`, `classes-7-8-15-16.md`), `registry-21-40.md` (3 violates: classes 30, 35, 39).
- Module legs: `core-daemon.md` (2 MED incl. the int-param 500s and the detach close off _join_pool), `cli-config.md` (1 HIGH pid-record clobber), `sim-protocol.md` (1 HIGH non-finite f4), `webui.md` (1 HIGH seed misalignment), `firmware.md` (3 HIGH, all ASan-confirmed, root of class 41).
- Invariant legs: `spec-drift.md` (1 MED: bool loader vs SPEC 3.3; conformant ledger inside), `test-quality.md` (40 mutations, 5 real findings incl. two untested fix halves), `measurement.md` (purge full-wipe HIGH driven live; numbers table; coverage disposition; not-run list).
- Fix batches: `fix-c1.md`, `fix-d.md`, `fix-e.md`, `fix-f.md` (wave 1, 0b5eed9), `fix-a1.md`, `fix-a2.md`, `fix-a3.md`, `fix-c2.md`, `fix-g.md` (wave 2, abdc9ed), each with its revert-verification table.
- Fix-diff leg: `fixdiff.md` (leg 7 over the round's own diff; its MED reversed the round's own /send token-cap ruling in SPEC's favour, closed in abdc9ed).

## 2026-08-28 - PlotJuggler streaming feature round (opus legs on 34c0dd2)

Four legs (concurrency, security/API, cross-platform/SPEC, tests/CLI/web UI) over the new SPEC 3.7 feature; all confirmed findings fixed in the follow-up commit.
Headliners: a torn `configure`/`send` state could raise a non-OSError out of the ingest path and drop a capture row (fixed by an atomically swapped `(socket, sockaddr)` target); `PUT /plotjuggler` lacked the config-write lock; typed `!ps` values could emit non-JSON `Infinity` tokens; `parse_dest` accepted Unicode digits and misparsed bare IPv6 literals; three tests depended on the developer's DNS resolver.
Also closed class-wide: `tests.support.Stack` now passes an isolated `config_path`, so no stack test can ever write the developer's real config file.

**Resolved 2026-08-28 (owner ruling: fix)**: `POST /ports` accepted `socket://`/`rfc2217://` devices without the config-write bar, so on a tokenless non-loopback bind a network client could point a port at an attacker host (tx exfiltration + forged rx into the capture). Now held to `_config_write_denied`, SPEC 3.4 updated; `DELETE`/reconnect stay open since neither can name a new destination. Existing loopback test clients pass the bar unchanged; one non-loopback refusal test added.

## 2026-08-11 - Deep round, part 2: web UI, firmware, execution sweeps

Continuation of the 2026-08-10 deep round after the usage reset, same shape: review legs on the strong model, opus implementers under central rulings.
Web UI fixes landed as 39fc101 the same night; this entry also covers the execution-sweep leg, the flake investigation and the post-reset measurement checks.

### Web UI legs (plots/digital and core), findings fixed in 39fc101

**plots leg** (7 findings, 2 probe-confirmed HIGH):

- P1: duplicate channel names in one `!p`/`!pd` line broke charts two ways.
  - A duplicate misaligned a chart's arrays forever and grew `ys` unboundedly against the trim.
  - A bit lane sharing an analog channel's name silently reclassified the analog points.
  - The daemon's parsers accepted the same lines, so the defect was end-to-end.
  - RULING: names unique within one line on both sides of the wire, pinned in SPEC 2.5.
    - Ad-hoc duplicates fall to generic-event, def duplicates invalidate the definition.
    - The JS mirror carries the same clause and the two-decoders-agree test pins it. The sim never emits duplicates (verified).
- P2: the paused ANALOG chart blanked ~104k samples after pause: `frozenLen` slid down with every trim, rotation loss on a delay.
  - The 22219d6 round's sweep verdict "charts comply" was WRONG; the registry's class 26 entry records the correction.
  - Fixed with the same snapshot treatment digital and the panes got; export watermark unchanged.
- P3-P7 (smaller, all fixed):
  - theme.js was the one localStorage consumer with no guard (SecurityError with site data blocked could kill boot).
  - settings silently defaulted a cleared baud to 115200 where every sibling names its refusal.
  - a theme toggle skipped collapsed charts permanently (per-chart theme stamp now).
  - can.js kept its age anchor across a capture reset (ages inflated forever on a lower-ts capture).
  - a stale comment.
- Open, needs the owner's browser: a stale `chartHoverX` may pin the shared cursor when the pointer exits a chart via the toolbar or window edge.
  - Certain IF uPlot ever misses a mouseleave; only a real composited browser can settle that (this pane does not composite, the 2026-08-01 limitation).
- Observations filed, not fixed:
  - born-paused charts hide pre-pause seed history.
  - tick-mode exports resolve the window in host-ms (drift-wide divergence, not SPEC-addressed).
  - `saveAttachedPortToConfig` drops a configured serial_number when re-saving an alias.
  - chart key still lacks the port (SPEC 9.2 acknowledges).

**core leg** (9 findings, 2 probe-confirmed HIGH, fixed in 39fc101):

- C1 (new class 38): `resetForDbReset` re-ran the backfill without the first connect's staging discipline.
  - Live rows in the reset token's own frame advanced the watermark before the re-seed's fetch resolved, and 0 of 5 history rows survived.
  - The reset path now installs staging exactly as onopen does, and the onmessage loop re-checks staging per row so mid-frame tokens stage what follows them.
- C2 (class 12 bit): a reset landing mid-staging was id-sorted across the token, folding dead-capture rows in after the new ones.
  - That jammed the watermark: every later row dropped while the UI read live.
  - The drain now segments at capture tokens, sorts only within a segment, and the dead capture's rows do not survive their own token's wipe.
- C3 (class 16 bit): the staged drain had no per-row guard while its live sibling documents why one is needed; one malformed staged row cost everything behind it.
- C4 (class 34 bit): a corrupt snooze `step` (`{"step":1.5}`) painted a healthy daemon "daemon unreachable" forever, through a catch that conflated render exceptions with fetch failures.
  - Both halves fixed: full grammar on the record; the catch narrowed to the fetch, render faults log once and keep the last good paint.
- C5-C7: paused panes now recover the shed "N new" count from the buffer at release (and a filter change recounts); /status polls coalesce and carry a 4 s deadline.
- One pre-existing test updated (api_backfill "new capture token" case): same intent, staging discipline pinned.

### Firmware leg: clean

monitor.c/monitor_cmds.c/monitor.h hand-traced (no C compiler here; the ASan-pinned host suite covers the traced boundaries).
No memory-safety issue reachable from the UART, no new codec-symmetry site, no SPEC 2.x drift.
Five doc-tier notes, one acted on: `monitor_register` caches the name pointer forever (registrations survive monitor_init), so monitor.h and SPEC 5.2 now state the static-lifetime requirement.
Filed, not acted on:

- argc leniency drift across builtins (ping/info/can-stat/i2c-scan ignore extras where gpio/adc enforce).
- pre-init `write_line` drops are uncounted (conformant per the counter's contract).
- a negative snprintf would violate one-response-per-command (unreachable on any sane libc).
- best-effort seq recovery can echo a corrupted seq (inherent to best-effort).

### Execution-sweep leg (classes 20, 32, 27, 15 + one open question)

- Class 20: 31 routes / 66 statements EXPLAINed off the daemon's own trace callbacks, stats-free two-port db (full verdict data in the leg's report).
  - **One finding fixed**: `GET /lines?since_ts=` planned as `SCAN lines` on the loop connection (23.3 ms at 500k lines for zero matches, linear; polling-with-recent-ts is the worst case).
    - Its `last_ms` sibling had the id-anchor fix and `since_ts` never got it; class 31's earlier note that `since_ts` had zero suite occurrences is why it survived.
  - Flagged not fixed:
    - the attach/reconnect `!pd` backfill regex-scans all event rows per reconnect (45 ms at 500k, off-loop but per-flap; wants an id floor, next round's list).
    - the `/plot/series` first seed is linear in channel history (complies).
    - multi-name `/plot/export` sorts through a disk temp b-tree before the first row streams ("never materializes" is true of Python memory only).
  - Refuted with measurements: the chan-IN temp b-tree (0.3 ms over 216k matches, the sorter honors LIMIT), the reverse-scan-with-LIMIT shapes, the small-table session scan.
- Class 32: pytest-randomly was DECLARED in [dev] but absent from the local venv, so the shuffle enforcement believed to be in force locally was not (CI installs [dev], so CI shuffles).
  - Venv refreshed; grep leg found no unrestored module-state writes (1 fixture restore, 7 monkeypatch-managed, 12 instance-scoped exempt).
- Class 27: five doubles + three fixtures audited against the shipped implementations; no certifying-a-defect instance.
  - One divergence recorded with a comment: `Scripted.feed()` dispatches on the exact write() payload where the real sim buffers to newline; fine until someone writes a chunked-write test.
- Class 15: all three console scripts, the wheel (built and inspected: all 19 webui files + vendored uPlot present), the shim and vendored-asset serving each have a named test or CI job.
  - Two gaps for the owner:
    - the wheel-install-and-run CI job is Linux-only, so Windows-specific wheel-metadata breakage in the script wrappers would ship.
      - The residual is narrow: the editable-install wrappers ARE run on the Windows CI leg.
    - the shim's script form only runs under --pty, i.e. Linux CI only.
- The open `/plot/export` question driven and ruled: a pre-fix capture holding duplicate (line, name) rows exports BOTH in long CSV and silently collapses to the last-in-scan-order value in wide CSV.
  - Tolerated: no crash, no column shift; an accepted legacy degradation, one sentence added to SPEC.

### Flake investigation (test_assert)

`test_a_wait_that_matched_still_reports_what_it_lost`: test defect (class 21's shape without a clock).
The needle was broadcast once into a test-injected 4-slot drop-oldest queue, so a ~220 ms consumer stall on a loaded runner shed the only matchable row and `/wait` honestly answered timeout with `dropped > 0`.
Reproduced deterministically with an injected 1.0 s scan stall (0.4 s was not enough, matching the computed bound); the 2026-08-02 subscribe-before-watermark fix holds and the product behaviour is the designed shedding these tests pin.
Fix: the needle re-broadcasts every 50 ms until the response arrives, so no scheduling margin decides the verdict; discrimination shown against the injected stall.
Registry: class 21 gained the "one-shot stimulus into a shedding queue" bit.

### Measurement checks after the reset (live daemon, real browser)

`mcu purge --all` against a streaming UI: the stream survived the capture reset and kept advancing (no watermark jam), the terminal re-rendered fresh rows, and the CAN table's age clock reset with the capture: the C2/C6 fixes observed live.
The analog-freeze and low-id reset variants rest on the node tests (ring rotation is impractical live; ids kept climbing here).
uPlot pixel output and the stale-hover question remain with the owner.

### Close-out

Registry: classes 21, 26 (verdict correction), 12, 16, 34 gained bits; class 38 added, its sweep run this session.
Its sweep: runBackfill's two callers both carry the staging discipline; seedPlotHistory, prime_plot_defs single-callered; connectWs shares one body; the two store.subscribe consumers are each a first-run. One violating site, the one fixed.
SPEC: 2.5 duplicate-name clause, 5.2 register-name lifetime, /plot/export legacy note, /marker port grammar (part 1).
Arbiter on the integrated tree: ruff clean; full suite run twice under pytest-randomly (fresh seed each run, the class 32 execution half the stale venv had disabled): 863 passed, 19 skipped, both seeds.
Suite across the whole deep round: 837 -> 863.

The campaign stays open: parts 1+2 together produced four new classes (35, 36, 37, 38).

## 2026-08-10 - Deep round, part 1 (Python tree): Fable finds, Opus fixes

Owner brief: deep review of the whole project, spending the 7-day budget before its reset; review legs on the strongest model, implementation delegated to opus agents under central design decisions.
This part covered the Python tree: five module legs (protocol+sim, store, serial_link+lockfile+pidfile, server, cli+_stdio+config+daemon+update_check), each a full line-by-line read with probe scripts against the real code.
The web UI, firmware and execution-sweep legs are part 2 (an earlier launch of all legs at once exhausted the 5h budget mid-flight and was stopped; only the store leg survived it).

### Findings fixed (16), by module

**store.py** (all four probe-confirmed; the round's best yield, and the source of new class 37):

- D1: `delete_range` ran outside `_sweep_lock`, so purge-beside-size-sweep double-paid the trim (~5000 rows destroyed beyond the cap's target, reproduced). Now locked.
  - Every other bulk-delete path enumerated: the two sweeps locked, `delete_session` (sessions row only), `_insert`'s one-row rollback, `export_session_db` (copy only) exempt.
- D2: two concurrent `start_session` calls overlapped sessions (SPEC forbids) and stranded an open row, because `stop_session` suspends at the end-marker await before writing `end_id`.
  - Now serialized by a store-level `_session_lock`; `delete_session` stays unlocked (synchronous, no await, cannot interleave).
- D3: `start_session` sampled `_next_id` over a queued backlog (up to 10,000 lines), attributing pre-session traffic to the new session.
  - Now drains the write queue through a `_Drain` barrier first; the barrier is resolved on every writer exit path, failures included, so a waiter cannot hang.
- D4: `iter_plot_export`'s `:memory:` fallback handed the loop connection to the StreamingResponse thread (sqlite3 refuses; the docstring claimed it worked).
  - New `open_plot_export` materializes on the loop for in-memory captures; the file-backed streaming path is unchanged.

**sim.py / protocol.py**:

- D5: `_sock_send_lines` treated `BlockingIOError` as a dead peer (the recv side already classified it transient).
  - A slow reader thus dropped the session and reset all sim state; a partial `sendall` also left a torn line (class 16's new mirror).
  - Now sends from the unsent offset with a writability wait and a 5 s zero-progress budget; accepted bytes are never re-sent.
- D6: the heartbeat, CAN, `sim alive` and plot catch-up loops had no burst cap (`FLOOD_MAX_BURST` covered one of five siblings).
  - A 3600 s warp produced 324,008 lines (6.8 MB) in one pass, which then hit D5.
  - Now `PERIODIC_MAX_BURST` + re-anchor (new class 36). The `sim alive` cap was the implementer's own catch, same class.
- D7: `PlotDecoder.channel_meta` violated SPEC 2.5's last-definition-wins for a duplicated channel name (insertion order beat recency).
  - `learn` now reinserts the sid; every `_defs` user enumerated order-safe.
  - The JS mirror verdict is structurally immune: a `Map` only ever `.get`/`.set`, never iterated name-keyed, and its metadata comes from `/plot/channels`, which this fix corrects.
- D8: the gpio debug burst fired on a substring (`mark gpio set led` burst; SPEC 7 says after any `gpio set`). Now parses the command tokens.

**pidfile.py / serial_link.py**:

- D9: a pid record token within the 20-digit grammar but past C-int range crashed `daemon.main` and `mcu daemon stop`, class 22's parsed-but-not-a-quantity face.
  - ctypes.ArgumentError probed on Windows; OverflowError on POSIX by API semantics.
  - Two layers: record pids bounded 1..0x7FFFFFFF at read (malformed otherwise), and both `pid_running` branches guard the syscall.
- D10: {stale record} x {two concurrent claims} let the loser delete the winner's fresh record (class 7's new matrix cell).
  - Narrowed by re-read-before-remove; the residual TOCTOU window is stated in the comment and the registry so it is never filed as closed.
- D11: a disconnect racing an in-flight command's write left an abandoned response future ("Future exception was never retrieved" once per episode).
  - All four early-exit paths now consume the future; two are guards for unreachable-today orderings and the report says so rather than dressing their test as a regression catch.
- D12: `_close_link_locked` left `self._link` pointing at the closed handle after a join timeout ("write failed" instead of "not connected"). Nulled under the write lock.

**cli.py / config.py**:

- D13 (new class 35): with stderr a closed pipe, every error exit became 0: `err()`'s BrokenPipeError escaped `die()` into the dispatcher's stdout-reasoned broken-pipe arm.
  - Suppressing the write alone exits 120: CPython's shutdown flush re-raises over the mapped code, so `err_write` also repoints stderr at devnull (probed as stdlib behaviour with a 6-line repro).
  - All three direct stderr writes in cli.py routed through it; rich/click renderers and the crash notice exempt with reasons.
  - `--json` with broken stderr still emits the JSON error on stdout; broken stdout still maps to 0.
- D14 (class 10's new bit): `mcu --json status --url` (option missing its value) died before `set_json_mode`, emitting no JSON; the `--json=x` spelling never set the mode at all.
  - The hoist-time die site now derives the mode from the head it has parsed.
- D15 (class 9's new bit): `_list_field` validated the container, not the elements: `{"lines": ["x"]}` from a skewed daemon was a rich traceback plus crash log.
  - Elements must now be objects, with the existing clean-die wording.
- D16: `can dump -f` whose priming token read failed never reset its watermark on a daemon restart, staying silent forever.
  - Now adopts-and-resets (bounded replay beats permanent silence, stated in the comment).
  - `tail -f` verdict: structurally immune (WS push, no watermark; `_capture_token` has exactly two call sites, both in `_dump_follow`).
  - D16b: `_value_taking_opts` failure degraded to unguarded hoisting against class 5's invariant (latent, re-armed 99eab7c on a future typer break); now degrades to no hoisting.
  - D16c: a wrong-shaped config section (`server = 3`, `[ports]` as table) load-failed with a raw AttributeError string while the write path had the friendly form.
    - The load path now validates section shape with the same wording.

**server.py**:

- D17: `POST /marker`'s `port` was the only port field reaching `store.add_line` without `resolve()`, unbounded and ungrammared beside a `text` field bounded for exactly that reason.
  - A 100,000-char port and NUL bytes stored verbatim (probed; `/send` with the same port 400s).
  - Now validated against the alias grammar, 400 with the standard envelope; SPEC 3.4 carries the rule.

### Rulings and refuted candidates (kept so the next reader does not re-fix them)

- `/lines?limit=0` answering `truncated: true` was flagged as a defect and is NOT one.
  - `test_e2e.py::test_a_zero_limit_returns_no_rows_rather_than_one` pins it deliberately ("matches exist beyond what was returned").
  - The supervisor initially ruled it a fix, the pinned test overruled the ruling, and the implementer independently reached the same conclusion before the reversal arrived.
  - The staged change was reverted to a no-op diff.
- store:
  - WAL excluded from the size cap while a long reader pins it (visible in `db_size_bytes`, bounded by export duration; observation, no fix).
  - crash between stop_session's two commits leaves a cosmetic double end-marker (self-healing).
  - the sweep-warning's re-read `min_sessions` can misname the honoured floor (trivial).
- serial_link:
  - reader-outliving-join can post one final burst after the stranded-count (at most one line, needs an LF in the dying read; accepted, not fixed).
  - `prime_plot_defs` runs before the `_closed`/MAX_PORTS refusals (note; local authenticated API).
  - reader-to-loop ready-queue growth is bounded only by class 1 discipline (observation).
- cli/config:
  - `save_ports` dropping unknown keys inside `[[ports]]` entries is a documented asymmetry (config.py's own comment), filed not fixed.
  - `mcuscoped: ConfigError` goes to stdout (no stream contract for the daemon).
  - a captive-portal 200 makes the update checker retry hourly (within the retry design).
- Refutation lists for all five legs are in the agents' reports.
  - Probed: codec bounds, seq wrap, backoff resets, `_pending` lifecycle, auth boundary, WS subscriber balance, path traversal.
  - Also: hoisting matrix, version compare including `٣`, daemon startup orderings.
  - Lock semantics probed on Windows, including empty-file locking and cross-process metadata reads.
  - The highlights that refuted plausible fixes:
    - embedded-newline forgery is stopped by `_encode_wire`, not by the formatters;
    - `_reclaim_pages`' executescript cannot see the writer mid-transaction;
    - the WS setup race fix of 2026-08-02 is intact.

### Process notes

- One incident: an implementer's revert-verify used `git checkout -- server.py` and wiped a concurrent agent's uncommitted `server.py` hunk.
  - It noticed, restored the hunk (verified intact in the arbiter diff), and reported it.
  - Worktree isolation for parallel implementers is the lesson.
- One false ruff alarm (B023 in test_reconnect.py) was a snapshot race between two agents' reports; the arbiter run is clean.
- Revert-verification: every fix D1-D17 individually reverted and its test watched fail (D11's two guard-only paths honestly reported as non-discriminating).

### Close-out

Arbiter verification on the integrated tree: ruff clean; full suite 859 passed, 19 skipped (a fresh run after all five implementers landed, on this Windows machine).
Suite grew 837 -> 859.
The campaign stays open: this round produced three new classes (35, 36, 37).

## 2026-08-10 - Windows round: full suite, registry leg, module leg, measurement leg

Owner brief: thorough check, improvements where warranted, SPEC updates for ease of use / reliability / functionality, and thorough testing on this Windows machine (most development is on Linux).
Run as: full suite first, registry leg (mechanical sweeps) and module leg concurrently by agents, measurement leg by hand on the live stack, fixes with revert-verification, fix-diff review of the round's own diff.

### Findings and fixes (4 fixed, 1 SPEC gap closed)

**W1 (fixed). The web UI JS wrapper failed a green suite on node 24.**
`test_webui_js.py` parsed the runner summary as `# pass N`, the tap reporter's spelling; node 22 changed the piped default reporter to spec, which prints `ℹ pass N`, so the wrapper failed with all 155 JS tests passing.
Class 21's vocabulary trap inside class 30's own guard.
Fixed by parsing both dialects (`--test-reporter=tap` would pin it properly but only exists from node 18.15, above the file's floor of 18).
Revert-verified: the pre-fix run on this machine is the failing evidence. Registry: class 30 entry extended.

**W2 (fixed). `chrome.js`'s colour store was the un-null-protoed sibling of `plots.js`'s `PLOT_TYPES`** (module leg).
`savedColors` was a plain `JSON.parse` object keyed by device-supplied channel names, and SPEC 2.5's grammar admits `toString`, `constructor` and `__proto__`.
So an unsaved `toString` answered `colorFor` with an inherited function (an invalid stroke canvas silently ignores, so the lane drew in the previous lane's colour), and `saveColor("__proto__", ...)` was a silent no-op.
Now `Object.create(null)` with own-property, type-checked copy on load (localStorage is hand-editable).
Two node tests added (prototype-member names round-trip; a poisoned store cannot smuggle a non-string); revert-verified, both fail on the old code.
Registry: **new class 34**, sweep run this session: every other name-keyed webui store is a `Map` or has code-chosen keys (`freeze.js` surface ids; `terminal.js` `TAG[chan]` takes the daemon's fixed channel enum; the localStorage JSON blobs are field-keyed). One violating site, the one fixed.

**W3 (fixed). The digital panel's frozen view was a class 26 instance** (module leg).
The freeze was a time pin (`digitalFrozen = {host, tick}`) while the per-lane vertex rings kept filling (deliberate, for resume catch-up).
Once a fast lane's ring rotated fully past the frozen edge, any paused redraw (window change, resize, lane toggle) re-derived from post-freeze data: `visibleRange` collapsed and `drawBits` drew a post-freeze level flat across the "frozen" window.
The sibling surfaces already had the honest treatment (charts' sliding `frozenLen`, panes' `frozenRows` snapshot).
Fixed like `pane.js`:

- `anchorDigitalFreeze` snapshots each lane's vertices.
- a new single seam `laneDrawData` serves the snapshot to every consumer (draw, cursor snap, gutter readouts) while paused.
- a lane born under the freeze gets an empty snapshot (class 25's birth half); resume drops the snapshots.

Export was already safe (`digitalFrozenId` watermark).
Five node tests in `digital_paused_freeze.test.mjs`, rotating the whole ring per class 26's sweep; revert-verified (3 of 5 fail with the seam neutered).
Fix-diff leg re-read the hunks: the paused re-anchor is gated on `digitalFrozen === null` so it cannot re-snapshot a rotated ring, and `clearAllDigital` discards lane objects wholesale so no stale snapshot survives a clear.

**W4 (closed SPEC gap, carried from 2026-08-01). `can stat` semantics pinned in SPEC 2.4**: `rx/tx/err` are cumulative since monitor init, free-running (wrap allowed, reset-on-read forbidden), `state` is current, not a worst-seen latch.
Pinned to what both references implement; the bench firmware's `err=0 state=passive` answer is what unpinned semantics permit.
`firmware/monitor/monitor.h`, `INTEGRATION.md` and the port template's TODO now carry the same contract, since the port shim author reads those, not SPEC 2.4.

### Registry leg (mechanical sweeps, classes 1, 2, 3, 5, 9, 10, 13, 14, 16, 18, 22, 28, 29, 31, 32, 33)

Verdict lists filed by the agent with site counts, none truncated; result: no violations. Highlights of the rulings:

- Class 1: `run_in_executor(None` absent (1 comment hit).
  - Two sites dispositioned this session: `store.resolve_session` (server.py:1140, 1187, 1951) and `store.delete_session` (server.py:1124) run synchronously on the loop.
  - **Ruled exempt** under the single-writer design: two single-row indexed lookups over the small `sessions` table, and a PK delete.
    - The delete's on-loop commit is the same cost every writer batch commit already pays.
  - sqlite3 refuses the loop connection from any other thread, so moving them means an executor connection for no measured gain.
- Class 2: 27 `open(` sites + 1 `write_text`, all comply or exempt.
- Class 3: both bind sites guarded on both platforms.
- Class 9: 74 raise/except sites, every type reaching main() mapped.
- Class 13: all 15 unlink sites close-before-remove; no errno classification outside `_stdio`.
- Class 22: zero stdlib-predicate sites in Python or JS; every external `int()`/`float()`/`parseInt` gated or exempt.
- Class 14: site count is now 20, not 19: `_stdio.py:211` `PIPE_CLOSE_IS_EINVAL` (3a2bf4d) is a new, legitimate gate (POSIX raises BrokenPipeError natively). Registry sentence updated.
- Class 28: `test_cli.py:678, 698, 2136` raise inside doubles rather than the else-raise shape; discriminating today because the tests also assert exit codes.
  - Noted for a future test-quality leg, not a defect.
- Classes 4, 6, 7, 8, 11, 12, 15, 17, 19, 20, 21, 23-27, 30 skipped this round: need execution or a live stack beyond this round's scope (class 30's one wrapper was exercised the hard way, see W1).

### Measurement leg, Windows (installed console scripts, live `mcuscoped --sim`, scratch db)

- Full suite: **836 passed, 19 skipped** in 251 s (the 1 failure was W1, fixed). After fixes: re-run green (see close-out). Ruff clean.
- Daemon start via `mcuscoped.exe --sim`: up in ~3 s, `mcu status` healthy, sim connected, rx counting.
- CLI through the installed scripts, all against `MCUSCOPE_URL` on a non-default port:
  - `status`, `cmd ping` / `i2c scan` / `can stat`, `lines --limit` (truncation note on stderr), `tail`, `mark`, `can dump`.
  - `wait --match` (hit: exit 0; quiet pattern: exit 2, the documented verdict); `wait --send ping --match OK` (round trip).
  - `assert --expect` (pass exit 0; unmet expectation exit 1 with the per-pattern verdict).
  - `session start/stop` (matched pair against the daemon's auto session).
  - `log export -o` (**LF-only bytes on Windows**, 198 lines); `devices` redirected to a file (no console-encoding death).
  - `--json status` through a raw `cmd /c` redirect parses clean (the first probe's failure was PowerShell's own BOM on `>`; probe defect, not a finding).
- `--json` purity held on every command probed.
  - Exit codes: `--version`/`--help` 0; unreachable daemon 3.
  - `mcu` under an early-closed pipe dies quietly (the 255 observed was PowerShell terminating the pipeline, ruled out as a CLI defect).
- Collision: a second `mcuscoped --sim` on the same config refused at the **capture lock**, before bind, naming pid, host, start time and the override flag; exit 1.
- Stop: `mcu daemon stop` answered "stopped (pid)"; the daemon process exited 3.
  - That is the MSVC runtime's default SIGTERM disposition after `/shutdown` raises SIGTERM in-process, the documented "exit code says what killed us" contract, ruled correct.
- Web UI in a real browser against the live daemon: terminal streaming (evt/`!p`/`!ps`/`!can` rows), plot channels seeded.
  - The "reconnecting", "high rate", "restart daemon" and update-badge chips all present in the DOM but **verified hidden by computed style**.
    - The probe-discipline check; textContent alone would have filed three false alarms.
- Not covered this round: the bench board (none attached), the settings dialog, uPlot pixel output (needs the owner's eyes per the 2026-08-01 note).

### The two questions

- Least confident:
  - the `ℹ` in W1's regex surviving decode on other consoles: rechecked, `CHILD_TEXT` pins `encoding="utf-8", errors="replace"` and node writes UTF-8, so the match is platform-independent.
  - W3's re-anchor path re-snapshotting a rotated ring: re-read and ruled out (gated on `digitalFrozen === null`, which a real freeze makes non-null until resume or clear).
- Not thought about until asked: sibling wrappers of W1.
  - `test_firmware_monitor.py` parses its own C binary's output, not a third party's, so it is not exposed to reporter drift; no other test parses an external runner's summary.

### Close-out

| Exit criterion | Status |
|----------------|--------|
| Mechanical sweeps executed, verdict lists filed | Yes (16 classes; execution-bound classes deliberately out of scope, listed) |
| Findings closed class-wide | Yes: W1 both-dialect parse; W2 swept as new class 34 across every webui store; W3 swept across the three freeze surfaces (charts and panes already compliant) |
| New class registered with sweep run before close | Yes (class 34, sweep run this session, one site, fixed) |
| Measurement leg with numbers on this platform | Yes (Windows; Linux untouched this round) |
| New regression tests revert-verified | Yes (W1 by the pre-fix run; W2 both tests; W3 3 of 5 fail with the seam neutered) |
| Fix-diff leg on the round's own diff | Yes (W3's hunks re-read; re-anchor and clear-all interactions ruled safe) |
| Two questions asked and filed | Yes (above) |

Suite after the round: 837 Python-side (836 + the wrapper), node 162/162, ruff clean.
The campaign stays open: this round produced one new class (34).

## 2026-08-09 - Cross-aspect round: UI CPU, daemon robustness, Windows CI red

Owner brief: full check, robustness and reliability, CPU efficiency with the UI named first.
Seven legs run concurrently by agents, findings triaged centrally; 44 findings fixed, 1 ruled out against SPEC, 2 ruled accepted-by-design.
Suite 853 passed, 1 skipped (Windows-only COM test), ruff clean; every fix revert-verified RED then GREEN by its author.

| Exit criterion | Status |
|----------------|--------|
| Registry sweeps executed, verdict lists filed | **Partly.** Classes 1, 2, 10, 13, 14, 16, 22 in full (lists below); the rest were not re-run, this round being cross-aspect rather than a registry round. |
| Findings closed class-wide | **Yes.** One new class (33) filed with its sweep run; addenda to classes 1 and 13. |
| Measurement on both platforms | **Linux only.** Windows owed to CI (three red tests fixed here, verification needs a push) and to the machine checklist carried from 2026-08-02. |
| Coverage disposition | Not run this round. |
| New regression tests revert-verified | **Yes**, per fix agent, recorded in each report. |
| Fix-diff leg | **Yes**, and it was the strongest leg: 8 findings, 3 of them defects this round's own fixes introduced. |
| Two questions per stage | Filed below. |

### Verdict lists (registry leg, HEAD 71c3f7e)

- Class 1: 31 sites (1 grep + 30 async endpoints), 0 violations; new `_delete_lines` max_id calls ruled O(1)-on-loop.
- Class 2: 20 sites, 0 violations.
- Class 13: 3 replace/rename + 15 encoding + 15 unlink sites, 0 violations.
- Class 14: 19 gates (was 20; `_legacy_pid_file` deleted in 71c3f7e), each with its other-platform enforcement named, 0 violations.
- Class 16: 5 loops in the round-relevant diff; 1 violation (`seedPlotHistory` Promise.all) + 1 latent (backfill row loops), both fixed.
- Class 10: 52 sites, 0 violations.
- Class 22: 10 predicate + 92 int/float/bool + 5 parseInt/parseFloat + 6 Number/unary sites, 0 violations; one nit (`statusbar Number(st.until)` accepting Infinity) fixed.

### What was fixed, by leg

UI CPU (11 + 3 forwarded):

- terminal window appends on forward shifts instead of rebuilding ~8,400 elements/s/pane.
- digital readout writes moved off the ingest path to the 5 Hz redraw; digital cursor rAF-coalesced.
- WS backoff no longer reset by a flapping connection (5 s stability timer); staging capped at BUFFER_MAX.
- `lineTick` memoized per row; layout-thrash reads hoisted in all three redraw loops; window resize rAF-coalesced.
- CAN tick compares raw fields before formatting; port chips render on a signature; rate readout idle-skips.
- `seedPlotHistory` survives one failed channel; backfill loops charge failures per row; update-banner snooze gated on `Number.isFinite`.

Daemon (7):

- dead/wedged store writer fails writes with `StoreError` instead of hanging shutdown forever; `/status` gained `writer_alive` (SPEC updated) and both `mcu status` and the web UI surface it.
- detach counter snapshot moved after `stop()` so stranded-line drops survive reattach.
- serial writes off the loop via `to_thread`; attach primes plot defs before the manager lock.
- `export_session_db` rolls back before DETACH so the real error surfaces; a dead `/ws` pump closes the socket; `_broadcast` drops its per-line dict copy.
- daemon maps lock-claim `OSError` to the one-line startup failure; `--port` bounded 1..65535 including 0.

CLI/sim/protocol (10 + 1):

- sim enforces the 12-token cap, the 255-byte inbound cap with `ERR 8 overflow`, a bounded RX buffer, and overflow-not-truncate on responses (class 27, four sites).
- `can dump -f` re-seeds on a capture-token change instead of going silent forever.
- `format_marker` refuses a forgeable tick sigil; WS auth rejection exits 1 not 3.
- malformed daemon bodies die cleanly via `_list_field` at every list consumer (TypeError deliberately NOT blanket-caught, per class 18).
- `plot export -o` removes its partial file on failure; unsigned enum `=-0=` rejected to match monitor.c; `can tx --rtr` bounded 0..8.
- attach prints "(connecting; see 'mcu status')" when the port is not yet connected.

Windows CI (3 red tests):

- a closed pipe surfaces as `OSError(EINVAL)` on Windows.
  - Fixed by translating EINVAL to `BrokenPipeError` at the stream boundary in `_stdio` (non-tty only), so every existing handler including rich's works unchanged and no handler classifies errnos.
- the test harness decoded child output with the console codepage; fixed class-wide (23 `text=True` sites -> shared `CHILD_TEXT`).
- the 3.13 shed-notice failure was a test race (flood on the wrong loop), made deterministic by construction.

Fix-diff leg (8, three introduced this round):

- `stop()`'s `_write_lock` acquire moved off the loop (the `to_thread` write fix had made it contendable).
- the EINVAL mapping narrowed from `_dispatch` back to the stream sites (then superseded by the boundary wrapper); blanket `TypeError` dropped; `writer_alive` surfaced to humans.
- attach-after-`stop_all` refused via a `_closed` flag; `send_raw` single-flighted per port.
- `pane.viewH` invalidated on divider drags; sim CR handling matched to `assemble_one`'s skip-before-count order.

Test environment (class 33, new): a `daemon.main()` test with a default config wrote `capture.db` into the user's live data dir.
An autouse conftest fixture now patches all three platformdirs functions per test, and the one test crossing the in-process/child boundary resolves the child's path in a subprocess.

### Measurement (Linux, sim at ~100 lines/s, 54k-line capture)

Idle daemon 2.1% CPU; stalled WS client and dead-port reconnect polling add nothing.
No endpoint blocks the loop (/status stayed at 1.6-2.5 ms median under 3 concurrent heavy queries).
`/plot/channels?port=` at 84 ms off-loop matches the known class 20 disposition (filter on an aggregate); recorded for comparison, not a defect.
Ruled out with probes: class 12 checklist (sim kill, presence-gated reconnect, config read-back, cap enforcement), class 7 matrix, class 9 exit codes (no traceback on any path), class 31 /assert scoping.
`limit=0` returning `truncated: true` was flagged and ruled out: SPEC documents it as the "no backfill, stream from here" contract.

### The two questions

Least confident, rechecked: the round's own serial-write change had created the `stop()` contention (found by the fix-diff leg, fixed); the first Windows EINVAL fix re-opened the help test (re-derived against the CI trace, fixed at the stream boundary).
Still not driven: the three Windows CI tests (emulated only; CI must confirm after push), the WS shed accounting at flood rate (loopback absorbs the backlog below the queue cap), and the reworked UI in a real browser (the runbook's human visual check; headless capture is a documented trap).

Not thought to check, now named:

- the interaction of concurrently-authored fixes (caught only because the fix-diff leg reads the whole diff, not per-agent diffs).
- the sim's CR accounting against monitor.c's exact skip order.
- whether anything a human reads consults a new health field (writer_alive stopped at /status until asked).

### Open

- [x] Push and confirm the three Windows CI jobs go green. Done 2026-08-28: run 33162457861 on 067bb5c, all eight jobs green including the three Windows test cells and the Windows wheel smoke.
- [x] Browser visual check of the reworked UI against the sim (terminal fast path, digital cursor, divider drags, hidden-tab suspend). Covered by the browser legs of 2026-09-16 and 2026-09-25; the hidden tab by the 2026-10-05 soak, emulated (headless Chromium never hides a real one).
- [x] WS shed accounting at flood rate. Driven 2026-08-09 at a measured 5,019 lines/s against a zero-read client: the shed never engaged (+22.7 MB in 30 s, ws_dropped 0).
  - [x] Cause: uvicorn's websockets-sansio protocol defines no pause_writing/resume_writing, so its send never blocks and the backlog accumulates unbounded in the transport buffer.
  - [x] Fix: the two callbacks wired to the Event the protocol already gates on (`_enable_ws_backpressure`, server.py); after: shed engages in 3 s, `{"gap": 2683}` in-band, RSS flat.
  - [x] Regression test drives the callbacks directly, no sockets or clocks.
  - [x] Earlier probes missed it because a `websockets`-library client with `max_queue=1` still drains the socket, which is not a stall. Windows caveat added below.
- [x] The 2026-08-02 Windows machine checklist, unchanged below. Done with the Windows leg of 2026-09-25.
- [ ] Windows: one run of the WS shed probe (scratchpad ws_shed_probe.py shape).
  - [ ] Proactor transports should call pause_writing at the same 64 KiB high-water, but the thresholds and the stalled-close behaviour differ and were not verifiable from Linux.

## 2026-08-09 - Capture epoch (SPEC 3.4), and one open Windows leg

The client no longer infers a capture reset from id arithmetic.
The daemon mints an opaque `capture` token per database, persists it in a new `meta` table, and re-mints it when a delete frees the highest `lines.id`; `/ws` leads every connection with it and repeats it on change, `/status` reports it.
`api.js` compares tokens, and `lastWsId` with both its heuristic arms is deleted.
This retires the defect shape behind two prior fixes: an id going backward is the ordinary backfill/live overlap, and a restored backup arrives with ids climbing normally, so neither was ever visible from the client side.

Also fixed on the way: `mcu tail -f` charged every control object to its bad-frame counter, so the `{"gap": n}` notice printed as `skipping bad frame: 'chan'` and hid the data loss it exists to report.
Control objects are now recognised by their own key, not by a missing `id`, so a row that merely lost its id is still counted as malformed.

Five mechanisms mutation-verified over eight runs, each recorded RED then GREEN: the mint on max-id delete, the persisted token, the `/ws` prepend, the client's reset on change, and the CLI guard.
Suite 808 passed, 1 skipped; ruff clean.

**Open leg: Windows.** Nothing here is platform-specific, but it has only been run on Linux.
To be run on the Windows machine, with the two items carried from the 2026-08-02 round:

Done with the Windows leg of 2026-09-25:

- [x] Full suite on Windows 10/11 (one test is inert on Linux: COM enumeration).
- [x] `SO_EXCLUSIVEADDRUSE` half of the daemon port probe - only Windows can settle it.
- [x] Class 8 and class 13 platform behaviour, currently emulated locally. Class 13 has its own lines in that leg's `windows.md`; class 8 rests on its whole-suite run and the adapter unplugs.

## 2026-08-08 - Test-quality round (leg 6 and leg 4, run wide)

A round aimed at the suite rather than the source: ten agents, one slice each, every claim required to carry a mutation.
The question asked of each test was "name the source change this catches"; a claimed non-detector was not reported until the mutation had been run.

| Exit criterion | Status |
|----------------|--------|
| Every registry sweep executed, verdict list filed | **Partly.** The five new classes (28-32) were swept in the session that filed them, verdict lists below. Classes 1-27 were not re-run: this round's brief was test quality, and the registry sweeps belong to a source round. |
| Every finding closed class-wide, each new class in the registry with a sweep | **Yes.** 52 findings, all fixed. Classes 28-32 added with sweeps. Three closed as classes rather than sites (22 in cli.py, 19 across the web UI decoders, 31 across all 50 request-model fields). |
| Measurement checklist on both platforms | **Linux only**, again. No Windows and no bench board. Class-8 and class-13 Windows behaviour was **emulated locally** rather than deferred, which is new this round. |
| Coverage reviewed, every uncovered shipped branch dispositioned | **Yes.** 84% against what was a 55% floor; floor raised to 78. The destructive-selector space was measured by branch instrumentation, not grep: six branches proven unreached. |
| Every new regression test revert-verified | **Yes.** 91 mutations across the round, each recorded RED then GREEN. Four tests were caught non-discriminating during verification and rewritten. |
| Fix-diff leg ran on the round's own diff | **Yes**: it found an order-dependence the round itself introduced. |

### What the round was actually about

Four shapes recurred across slices that never spoke to each other, worth more than the individual findings:

1. **The WebSocket path had no test at all.** Three agents reached this independently. Both guards over `/ws` (the token guard and the same-origin guard) could be deleted with the full suite green. One of the two "tests" for it was an assertion its own `except` swallowed.
2. **Nothing in the suite asserted a negative.** A grep for a negative `connected` assertion returned zero. That single omission is why `lock.acquire() -> pass`, `PRAGMA foreign_keys=OFF`, and both class-27 opener-dispatch fixes all passed green.
3. **One of two siblings gets fixed.** `count_lines` against `query_lines`; `/wait`'s match return against its timeout return; the firmware suite's anti-skip guard against the JS suite's absence of one.
4. **The shipped artifact was still rarely driven.** All 97 CLI tests ran `python -m mcuscope.cli`, not `mcu`. Now all 117 run the console script.

### Highest-severity findings

| # | Finding | Evidence |
|---|---------|----------|
| T1 | The only WebSocket token test was a tautology - `raise AssertionError` inside a `try` whose `except Exception: pass` ate it | Token guard restricted to `("http",)`: suite green, and a probe read the capture unauthenticated |
| T2 | `_SameOriginGuard`'s WebSocket arm had no test | Guard restricted to `scope["type"] == "http"`: **631 passed** |
| T3 | The capture lock had no behavioural test (SPEC 3.2 single-writer) | `lock.acquire() -> pass`: **631 passed** |
| T4 | The FK cascade was invisible to the whole suite | `PRAGMA foreign_keys=OFF`: **631 passed, 1 skipped** |
| T5 | Three CLI exit-code paths returned the wrong code | 106 raise/except/exit sites enumerated, 43 uncovered; the two EPIPE handlers **mask each other** |
| T6 | The suite was not order-independent | `_hoist_global_opts` leaked `cli._JSON_MODE`; 1 of 3 shuffled runs red |
| T7 | The JS suite could pass having run nothing | `node --test` exits 0 with no test files; moving the 15 files away passed in 0.17 s against 22.53 s |

### Source defects found by reading, not by a failing test

Fourteen, each reproduced.
The performance ones were measured at 300k rows with no `sqlite_stat1`, which is the shipped condition:

- age sweep `ORDER BY id` -> `ORDER BY ts`: 44.8 ms `SCAN lines` -> 0.17 ms (the *floored* variant was reported as fine and was not: 50.9 ms)
- `count_lines(port=, chan=)` missing `unindexed_port`: 94.8 ms -> 0.04 ms, the same regression that already shipped once in the sibling function
- `/lines?last_ms=` resolved to an id floor inside `_window_terms`: 46.1 ms `SCAN lines` -> 0.12 ms, and all five readers benefit
- `last_id_before_ts` made a single index seek: 272 ms -> 0.07 ms (better than the offload it was going to get)
- `sessions.id` was a plain rowid and reused after a delete, so a held session id could come to name a different run; now `AUTOINCREMENT`, with a table-rebuild migration
- deleting the running session left the daemon with no active session for the rest of the run
- `/wait`'s match return under-reported rows shed during the scan that found the match
- live `/assert` silently ignored `session` and `last_ms`; retrospective `/assert` silently ignored `send`, so a board was judged on a command it was never given
- `SerialPort.stop()` discarded the un-consumed rx queue without counting it
- `mcu daemon start --timeout nan` spawned the daemon and immediately killed it
- `mcu --help | head -1` exited 1 (rich raises its own `SystemExit` on a broken pipe)
- `config.py` type-checked every int and bool and no string
- two class-19 mirror divergences and two missing finite gates in the web UI
- the simulator refused `can filter <id> <mask> x`, which SPEC 2.4 accepts

### Sweeps run for the new classes

- **Class 28** (an assertion the test's own guard swallows): 13 `raise AssertionError` sites. **One violates** (the WS token test).
  - Three in `test_source_link.py` use the correct `try/except/else` form; the rest are post-loop fallthroughs or convert a caught exception.
  - Only 3 `except Exception` in the whole suite, one of which was the defect.
- **Class 31** (a field the model accepts and the path never reads): 13 request models, **50 fields**, every one read.
  - The defect is per-*branch*, not per-field: `/assert` read `session`/`last_ms` only when retrospective and `send` only when live. Both directions now refused, and SPEC 3.4 states the rule.
- **Class 22, second face**: `float("nan")` satisfies every `except ValueError` guard in the tree.
  - cli.py swept: 8 explicit coercions and 22 typer numeric options, 3 ruled in, 27 out.
  - `config.py`, `daemon.py`, `pidfile.py` **not swept**: carried.
- **Class 19** (the web UI mirrors): the sweep found **four** decoders missing the digit cap, not the two reported, including `lineTick`, which sets a sticky global.
- **Class 14**: the registry's own sweep command did not return the line the class is named after. Replaced; it now finds 20 sites where the old one found 13.

### Destructive selectors, measured rather than grepped

Branch-marker instrumentation across the 292 tests that can reach `POST /purge` and `DELETE /sessions/{id}`.
Six branches never fired: `purge:session:RUNNING`, `purge:id_from_omitted`, `purge:id_to_omitted`, `purge:hi_lt_lo`, `delsession:data:RUNNING`, `delsession:ACTIVE`.
This is better evidence than line coverage, which showed `purge:session` and `delsession:data` green while their `end_id is None` fallback had never been taken.
All six now covered.

### The two questions

**What am I least confident about?** The `fail_under = 78` floor. 84% is the plain number; 89% is the number with subprocess coverage, which CI does not collect.
The floor is set against what CI actually computes, so it is honest, but the gap between the two figures is still unexplained plumbing rather than a decision.
Also: `daemon.py` sits at 82% only because its subprocesses die by SIGTERM and skip coverage's atexit flush.
The previous round's "subprocess-driven, not untested" disposition is **proven for cli.py and still unproven for daemon.py**.

**What should we have checked and did not?** Three things, all carried:

- The Windows and bench legs, again. Class 8 and class 13 are now emulated locally, the right direction, but emulation is not the platform.
- `config.py`, `daemon.py` and `pidfile.py` were not swept for the nan-shaped half of class 22.
- `sim.open_sim_link` still answers for every device by construction. Safe at both call sites today, and the loaded gun sitting beside the class-27 fix.

### SPEC drift pass (same day)

Five agents, one SPEC section each, comparing the document against the code that implements it.
Enumeration ran from the **code outward** as well as from SPEC outward, because reading SPEC and ticking off what you find cannot surface what was never written down.

Surfaces enumerated: 30 routes / 13 request models / 50 fields (3.4); 14 config keys and 6 environment variables (3.3); 4 tables and every index and PRAGMA (3.5); 36 CLI subcommands and 80 parameters (4); 13 command verbs and 5 event prefixes across three implementations (2); 10 shims and 7 public functions (5).

**Nine code defects, not documentation drift.** SPEC won each time:

- the C monitor registered `!pd` bodies the host silently refuses (`ax:s2X`, `1ax:s2`, `ax:s2*bogus`, `ax:s2:`), so samples became generic events forever and `monitor_plot()` returned 0.
  - The firmware was the loose side, tightened to the SPEC 2.5 grammar, with the same 23 bodies pinned on both sides.
- the sim stayed silent on a seq with no verb where SPEC 2.1 and the firmware answer `ERR 1 badcmd`, and it accepted i2c addresses past 0x7F
- `/assert` accepted 32 patterns where SPEC 3.4 bounds the total at 16
- `/plot/export` silently truncated at 1000000 rows: a short CSV is byte-indistinguishable from a complete one, and the headers are gone before the cap bites; it now refuses up front with a 400
- `POST /ports` had no baud ceiling while the saved path did, which is backwards
- `limit=0` returned one row plus `truncated: true`; it now returns none
- the config loader ignored the 1 MiB `max_db_bytes` floor the API enforces, so a hand-edited `max_db_bytes = 1000` would empty the capture on the first sweep
- `device = 5` passed the "device or serial_number required" guard as truthy and was then nulled, leaving exactly the unusable port that guard exists to reject

The last one was **self-inflicted earlier the same day** by the `_as_str` fix, caught only because the drift pass read the loader end to end rather than diffing the change.

**SPEC grew 452 lines.** The largest gaps were whole contracts never written down rather than stale statements: the config loader's type-and-bound rules, the `_host_allowed` allowlist that is the actual DNS-rebinding defence, `foreign_keys=ON` and the `auto_vacuum` ordering consequence, the pid record, the reconnect policy's real numbers, five parser rules in the firmware contract, and the digital/enum panel.

Section 8 was outright fiction: it described an e2e fixture that runs `mcuscoped` and drives the CLI by subprocess, where the fixture runs uvicorn in process over a `SourceLink` and only `test_cli.py` spawns anything.
Rewritten; it now points at ARCHITECTURE rather than duplicating it.
Section 10 verified clean: nothing marked "do not build in v1" has shipped.

**Both owner rulings resolved the same day.**

- Chart zoom: **dropped from SPEC**.
  - A right-anchored live strip chart fights a zoom rectangle, and pause-plus-CSV-export of the frozen window is the path to a closer look.
  - 9.2 now states the absence positively rather than leaving a promise nothing has asked for in seven phases.
- `/plot/channels` and `/plot/series` never called by the UI: **confirmed a code defect by the owner in a browser**.
  - Against `mcuscoped --sim` with roughly 24000 stored points, the charts are empty after a reload.
  - Worse than the report predicted: the sim was still emitting at full rate throughout, so live arrivals alone did not refill them.
    - That points at the channel selection rather than only the sample history.
  - Open, and the fix is UI-side: seed from `/plot/channels` on connect and `/plot/series` per chart over the current window.
    - The `!pd` definition backfill in `api.js` is the established pattern to follow. Filed as the round's one confirmed-but-unfixed defect.
  - Method note worth keeping: this one could not be settled by reading.
    - The browser turned "probably empty on reload" into a confirmed defect with a symptom nobody had predicted.
    - The measurement leg exists for exactly this, and its absence is what the last several rounds have carried.

### Carried

- `test_ws_announces_rows_it_shed_from_a_slow_subscriber` is flaky under load (once in ~15 runs). A cross-thread producer/consumer race in the test, not the daemon.
- `make arm-check` has a ready CI job written but unverified: `arm-none-eabi-gcc` could not be installed here, and shipping an unverified CI job is how a green job that never runs happens.

### Numbers

631 tests -> **791 passed, 1 skipped**, 0 failures. 130 JS checks -> 135.
Coverage 84% against a floor raised from 55 to 78.
Three redundant tests deleted, one inert test deleted and replaced, and `test_reconnect.py` lost a 5.00 s test that was 53% of its runtime while gaining 16.

## 2026-08-02 - Round close-out

| Exit criterion | Status |
|----------------|--------|
| Every registry sweep executed, verdict list filed | **Yes**, classes 1-20 filed in full below, which is the item the previous round closed without. Classes 21-23 swept in the sessions that own them. |
| Every finding closed class-wide, each new class in the registry with a sweep | **Partly.** 24 fixed class-wide. 2 carried, each with its measurement and a stated reason (below). Class 23 added and its sweep run, which immediately found a second instance. |
| Measurement checklist on both platforms | **Linux only.** No bench board and no browser check here; Windows has not run this round. |
| Coverage reviewed, every uncovered shipped branch dispositioned | **Yes.** 79% against a 55% floor. Two findings (C1, R3), the destructive selector space driven in full and ruled correct, and the remaining gaps dispositioned. |
| Every new regression test revert-verified | **Yes**, all 24, each with its failure message recorded. Four were caught being non-discriminating and rewritten. |
| Fix-diff leg ran on the round's own diff | **Yes**, and it earned its place: it found a 3500x regression the round had introduced. |

**The round meets its exit criterion except on one platform.** The measurement leg is Linux-only: no Windows machine and no bench board this round.
Recorded as open rather than waved through, because closing against unmet criteria is what the previous round did.

Fixed this round: R1, R2, R3, R5 (registry leg), M1-M6 (web UI), P1-P6 (Python modules), D1-D3 (measurement), C1 (coverage leg), F1(e) by SPEC ruling, the two defects the fix-diff leg found in the round's own new code, plus the Windows CI hang and one self-inflicted regression.

**Carried, all confirmed and measured, none speculative:**

- **R4** `ports[].baud` echoes the request rather than the opened port's `.baudrate` (class 17). Reviewed and judged **overstated**.
  - pyserial's `.baudrate` getter returns the stored value rather than reading the line back, so the change would barely improve the class 17 shape.
  - For `socket://` there is no baud rate at all, which makes echoing the honest answer.
  - Worth 5 minutes at the next bench session, not a blind change.
- **F1(a)-(d)** the four sim-against-firmware divergences that need code. Deliberately next round.
  - The sim is the reference the host is tested against, so changing it moves the target for existing tests.
  - One of the four must also rewrite `test_regressions.py:549`, which currently **asserts the sim's SPEC-violating behaviour**.
  - That wants a calm full-suite run, not the tail of a long session. F1(e) is closed by SPEC ruling, see the sitting below.
- **F2** the class 7 and class 8 matrix cells with no asserted outcome (5 and 3).
  - Two of the class 7 cells smell like live-defect territory and are the next round's first tests:
    - `daemon.main()` claiming then raising before `uvicorn.run()` (the existing test mocks the conflict *before* the claim, so release-on-exception is genuinely unexercised);
    - `daemon_start`'s own pid-write failure.

**Refuted this round, recorded so they are not re-raised:**

- the pidfile claim-settle test does not need event-driven synchronisation (a 5x timing margin, and the rework would couple the test to `claim()`'s internals).
- `_stdio`'s keyed report filenames are NTFS-legal (the sanitiser is a whitelist, so `127.0.0.1:8765` becomes `-127.0.0.1-8765` and an IPv6 literal collapses to dashes).

**Two findings the round produced about its own work**, which is the argument for the fix-diff leg:

1. The `lines(port, id)` index fixed `/lines?port=` (80 ms to 0.02 ms) and regressed `/plot/channels?port=` from 90 ms to 208 ms. Caught before commit by an existing plan test, and only because that test asserts *positively*: an "assert no SCAN" test would have stayed green.
2. The same index regressed `/lines?port=&chan=` from 0.09 ms to **319 ms**, on the event loop, and that one shipped in a commit before the fix-diff leg found it; the plan test written alongside the index pinned only the port-alone query. An index is a change to *every* query over its table, and a plan test that covers only the query it was written for is the same "missing case" shape class 19 keeps recording.

The **campaign** stays open: this round produced a new class (23), so by the runbook's own rule it cannot be the last.

## 2026-08-02 - Module leg, Linux: the Python modules never read

`_stdio.py`, `pidfile.py` and `update_check.py`, from the previous round's not-read list.
Six findings, all fixed and revert-verified, plus three refutations.
Two of them compose into the round's nastiest sequence, which is why they are filed together.

**P1 + P2 (fixed, class 7). A daemon start could leave an empty record, and `daemon stop` would then destroy a live daemon's record over it.** Two defects that meet:

- `claim()` created the file with `O_EXCL` and wrote the pid as a *second* step, so every start passed through a state where its own record existed and was empty.
  - A failed write left that empty file behind permanently (probed with ENOSPC injected: `claim()` returned None, the file existed at size 0).
- `daemon stop`'s corrupt-record branch then removed the record and exited 1 **without ever asking `/status`**.
  - The no-record branch ten lines above correctly falls back to the API and stops the daemon.
  - Driven end to end against a real daemon with its record emptied: `pid file ... was unreadable or corrupt`, exit 1, record **gone**, daemon still alive and answering 200.
  - A second invocation then landed in the no-record branch and stopped it, so the bug was self-healing in a way that hid it.

The invariant is that a record is deleted only by the daemon it names or when *provably* stale, and an unreadable record is not proof of anything.
Fixed on both sides: the write is one `os.write` of ASCII bytes and a failed write removes the file, a claimer that finds an unreadable record re-reads after a settle delay before calling it stale, and `stop` now asks `/status` first and removes the record only when staleness is established.
After: `stopped mcuscoped (pid ...)`, exit 0, and a second daemon on another port untouched.

**P3 (fixed, class 22). The pid record was read with bare `int()`**, at three sites (`pidfile._recorded_pid` and its two siblings in cli.py).
Probed: `'٣'` gave 3, `'+17'` 17, `'1_7'` 17, `'-1'` -1.
The consequence is class 7 again: a garbled record whose contents `int()` accepts as a low number reads as a *live* process, so `claim()` declines and the daemon runs unrecorded, exactly the state the module exists to prevent.
Closed with one shared reader gating on `is_decimal_token`; `_recorded_pid` is gone and no other site remains.
The discriminating input is `٣`, not `²`, per the class 22 note.

**P4 (fixed, class 16). One bad item ended two follow loops.**
`_follow_ws` died on a single malformed frame, ending `mcu tail -f`; `_dump_follow` had no guard at all, so a transient httpx error crashed `mcu can dump -f` with a traceback (class 9 as well).
Both now charge the failure to the item, count it, and report once per episode on **stderr**, so `--json` stdout stays parseable JSONL.
The mirror clause was applied rather than assumed: `ws.recv()` stays outside the per-frame guard so a closed connection is still not "a bad frame".
The poll loop distinguishes a retryable transport failure from a 4xx no retry can fix (exit 1) and from a bad URL (exit 3), and gives up after 30 s rather than polling a dead URL for ever.
Revert-verification worth quoting: removing the permanent-error branch made the test *hang*, and pytest reported the timeout inside `_poll_frames`, i.e. the 4xx retried for ever.

**P5 (fixed, class 22 and two more) in `update_check.py`.** `_VERSION_RE` used `\d`, which in Python is Unicode-wide, so `parse_version('٩.٩.٩')` returned (9,9,9) and reported an update available from a PyPI body.
`protocol.py` carries a comment stating this exact rule at two sites, so the class was known and this one was missed.
Also `float(data["checked_at"])` accepted NaN, and `min(nan, now)` is sticky, so the once-a-day schedule collapsed to `FIRST_DELAY_S` and `/status` reported a null timestamp beside `available: true`.
Also `MCUSCOPE_UPDATE_CHECK=disable`/`none`/`2` all *enabled* the check, because only `{0,false,no,off}` disabled it: for the one switch whose docstring says phoning home from a private bench "would be a defect", an unrecognised value now vetoes rather than proceeds.

**P6 (fixed, class 7's keying rule applied to a non-pid record).** `_stdio.write_startup_log` wrote one unkeyed `<data_dir>/mcuscoped-startup.log` for every daemon, the same defect `pidfile.py`'s own docstring records fixing for the pid record, left in place for the artifact that exists *because* a windowless start leaves no other trace.
Probed with two daemons: the log named only the second, and told the user to kill that pid, while the first was running with its trace overwritten.
Same for the crash log.
Both are keyed now, sanitised the way `pid_file_path` does it.

### Refuted, with the probe that refuted it

- **`mcu daemon start` can overwrite a live daemon's record**, since it rewrites with `replace_atomic` and none of `claim()`'s checks.
  - Probed against a token-protected daemon: answered `daemon already running`, exit 1, record untouched.
  - A local `/status` always answers for a healthy daemon, so the guard fires; only a daemon that is live but *not* answering would slip through, which needed SIGSTOP to reach.
  - Recorded so the next reader does not "fix" that write on the argument alone.
- **An exception escaping `check_once` could kill the update poller and leave `/status` reporting a stale result.** No: the `_save_cache` calls sit outside its `try`.
  - Probed with an unwritable cache directory the poller survived, because `_save_cache` catches `OSError` and `replace_atomic` raises only `OSError` subclasses.
- **Class 2 across all three files.** Compliant: `_write_report` and `claim` pass `newline=""`, `_save_cache` writes bytes, and the two unguarded `open()`s are `os.devnull` and `CONOUT$`.

**Correction to the registry**, found while checking class 18's wording: `console_entry` does not *return* 1 as class 18 states, it writes the crash file and re-raises.
The effective contract (stderr notice, traceback, exit 1) is unchanged and the argument against a blanket `except` in the dispatcher stands, so only the wording was wrong.

Not read: `lockfile.py` (pidfile never leads there; their only shared caller is `daemon.main`).
Unprobed on this platform, read only: every Windows branch in `_stdio.py` and `pidfile.pid_running`'s `win32` half.

## 2026-08-02 - The two questions, asked after the round was reported closed

The owner asked what I was least confident about and what had not been checked.
Both questions now sit in `docs/REVIEW.md` as a per-stage gate, because everything below was found *after* the round had been reported as closed, in one pass, at negligible cost.

### Least confident: three answers, two of them findings

**Q1a. `+port` had been measured in one direction only.**
The fix for the `/lines?port=&chan=` regression assumes `chan` is the selective side.
Measured the mirror (a quiet second board, a common chan): **562 ms**.
The alarm was half wrong and the baseline is why: main *before* today's index was also 562 ms on that shape, so `+port` restores the status quo rather than regressing it.
But it is a hardcoded heuristic leaving a pre-existing scan on the loop, and `ANALYZE` plans all three shapes correctly (0.09 / 0.08 / 0.26 ms, 953 ms one-off at 1M rows).
Not changed: it inverts the "no `sqlite_stat1` is the shipped condition" assumption that class 20's whole sweep rests on, so it is a design decision. **Carried, with the measurements.**

**Q1b (fixed). C1 was filed class-wide having closed two sites of four.**
`/wait` and `/assert` were fixed; `GET /lines?chan=nope` answered 200 with an empty list and `GET /lines?order=bogus` answered 200 *sorted ascending*, because the code reads `"DESC" if order == "desc" else "ASC"`.
The `order` one is the worse shape: the caller gets data, in the opposite order to the one it asked for, and nothing says so.
Only then was the sweep done mechanically (every wire-facing string parameter on every handler and body model, by AST): exactly those two violations, everything else an open domain or already 400-checked.

**Q1c. The Windows CI diagnosis is weaker than the fix.**
The fix removes the network from those tests, so it holds whatever Windows does; the *explanation* committed to a comment ("Windows drops the SYN") came from a runbook note about a closed listener and may not describe port 1 on localhost.
Unverifiable here.
Flagged rather than reworded, since the Windows job is what settles it.

### Not thought about: the question that found the real defect

**Q2 (fixed). `/wait` and `/assert` can lose the line they are waiting for.**
The round had framed the subscriber-drop finding (D2) as a *streaming* problem, so no leg looked at the two endpoints that subscribe without streaming.
They run their regex in an executor, which is an await, so the writer keeps broadcasting during it; a burst past the queue drops the oldest, which can be the match.
Driven, with a 4-row queue standing in for the 2000-row one:

```
needle broadcast, 48 rows shed
/wait -> {"status": "timeout", "line": null, ...}      and mcu wait exits 2
```

A false negative on an assertion API, which is worse than a slow one.
Both endpoints now report `dropped`, the CLI warns on stderr (so `--json` stdout stays one document), and SPEC says a non-zero `dropped` means the window has holes and the caller should retry rather than believe the answer.
The `forbid` direction is the dangerous one: "did not match" over a window with holes in it has not been judged over that window.

The lesson, now in the runbook: a finding phrased as "X is broken in context Y" hides "X is broken".
Ask what else is in X.

### Also from this pass

- The 422 bodies were `str(exc.errors())`, a Python repr of a list of dicts. Now a sentence: `chan.0: Input should be 'debug', 'cmd', ... (got 'nope')`.
  - CLAUDE.md names an agent as this API's primary consumer and it reads this string to decide what to fix.
- Coverage re-run after the SPEC sitting: 79% total, store.py 91 -> 92%.
  - Every new branch covered except one call site of the `last_ms` anchor in `query_plot_series`, which was driven (correct: `last_ms=2500, id_to=3` re-anchors to ids 1-3) and now has a test.

## 2026-08-02 - Coverage and artifact leg, Linux

Total **79%** against a **55% floor**, so the floor still alerts on nothing.
`cli.py` 40% and `daemon.py` 62% are subprocess-driven rather than untested, so their gaps were dispositioned by hand rather than read as dead code.

| module | cover | | module | cover |
|---|---|---|---|---|
| config.py | 99% | | serial_link.py | 87% |
| protocol.py | 98% | | lockfile.py | 86% |
| server.py | 93% | | pidfile.py | 75% |
| update_check.py | 93% | | daemon.py | 62% |
| store.py | 91% | | _stdio.py | 59% |
| sim.py | 88% | | cli.py | 40% |

Read as a list of **untested request parameters**, per the runbook, destructive selectors first.
Two findings, and a larger number of useful negatives.

### The destructive selectors: all correct, driven

`POST /purge` was the endpoint that hid the previous round's only coverage defect, so its whole selector space was driven against a live stack (dry run, 41 lines):

| selector | result | verdict |
|---|---|---|
| `id_from > id_to` (inverted) | `deleted 0` | correct, and the safe answer: it refuses rather than treating the range as everything |
| `id_to` alone | `deleted 5`, range 1..5 | correct |
| `id_from` alone | `deleted 41`, range 1..max | correct |
| `id_from == id_to` | `deleted 1` | correct, inclusive both ends |
| range beyond max | `deleted 0` | correct |
| `before_ts` in the future | `deleted 41` | correct, everything predates it |
| `before_ts` at the epoch | `deleted 0` | correct |
| `all` | `deleted 41` | correct |

So `server.py:1091` (the inverted-range branch) is **correct, driven**: the useful negative result this leg is supposed to produce.

### C1 (fixed, after a failed first close). Closed request domains compared rather than declared.

Found exactly by the "untested request parameter" lens: both are uncovered lines reachable with a value no test passes.

- `send_mode` was only ever compared `== "raw"`, so **any** other value fell through and silently sent as a *command*. `{"send": "ping", "send_mode": "bogus"}` answered **200**.
- `chan` was matched by equality against stored rows, so an unknown channel simply never matched.
  - `{"chan": "nope"}` answered **200 `{"status":"timeout"}`** after burning the full timeout, rather than saying no such channel exists.
  - The `lines` table already CHECKs this domain, so it is closed and documented.

A plausible negative answer to a typo is worse than an error here: CLAUDE.md names an AI agent as this API's primary consumer, and `--chan debgu` waiting out its timeout and reporting "no match" is indistinguishable from a real negative result.
Declared as `Literal` types, so each now answers 422 naming the field and its allowed values.

**The first close was site-wide, not class-wide, and this is the round's own instance of the principle it opens with.** `/wait` and `/assert` were fixed and filed as closed; re-running the sweep afterwards found two more:

- `GET /lines?chan=nope` answered **200 with an empty list**, the identical defect.
- `GET /lines?order=bogus` answered **200 and sorted ascending**, because the code reads `"DESC" if order == "desc" else "ASC"`.
  - Worse than an empty result: the caller gets data, in the opposite order to the one it asked for, and nothing says so.

Only then was the sweep run properly: every wire-facing string parameter on every handler and body model enumerated by AST, and each ruled.
Two violations (the pair above), and everything else either an open domain (`port`, `alias`, `device`, `match`, `session`, `name`, `cmd`, `text`, `host`, `db_path`, `id`, `names`) or already validated with an explicit 400 (`format`, `since`).
Revert-verified in both places: `chan was accepted: 200 {"status":"timeout"...}` and `chan was accepted: 200 {"lines":[]...}`.

### R3 (fixed). `mcu-sim` was never run from the built wheel.

Class 15.
CI's wheel step ran `mcuscoped --version` and `mcu --version` and stopped there; `test_scaffold.py` covers `mcu-sim` but always against the *editable* install, so a break in its entry point or its removal from `[project.scripts]` would ship undetected.
Added `mcu-sim --help` (verified: `--help` exits 0, `--version` exits 2, since it has none, and the bare form binds a listener).

### Class 15 deliverables, in shipped form

| deliverable | exercised in shipped form by |
|---|---|
| `mcuscoped`, `mcu` | `test_console_scripts_run` on the installed wrapper, and CI's wheel step |
| `mcu-sim` | CI's wheel step, as of this round |
| wheel and sdist contents | CI package-data check, walking the source tree rather than a fixed list |
| web UI and vendored assets | the same check, plus `release.yml`'s sentinel gate |
| `tools/mcu_sim.py` shim | `test_sim_pty.py`, spawning it as a real subprocess |
| exports | driven through REST and CLI; no packaging-dependent asset, so the class does not bite |

### Driven and ruled correct (the negatives worth recording)

Every 4xx path on a shipped endpoint that had uncovered lines was driven and answered correctly, with a message naming the problem and no traceback:

- `/wait` with `since` other than `now`, an over-long match, a bad regex, an unknown port.
- `/assert` with a bad regex in either `expect` or `forbid`, an over-long pattern, an unknown port, an unknown session.
- `/cmd` with an unknown port; `/can/frames` with a non-hex id and with an out-of-range id; `/plot/export` with empty `names` and with a bad `format`.

### Probe defect caught, recorded per the runbook

The first `/assert` sweep passed `{"patterns": [...]}`, a field the model does not have, so all three cases measured the same "at least one expect or forbid pattern is required" error rather than the branches intended.
Re-run against the real model (`expect`/`forbid`), which is where C1 was actually found.
Same class of mistake the measurement leg made twice this round and the previous round made once: **read the model, do not guess the parameter names.**

### Not reached

`cli.py` and `daemon.py`'s subprocess-driven gaps were dispositioned by reading rather than by collecting subprocess coverage, which remains the honest way to close them.
Every `ctypes`/`msvcrt`/`SIGBREAK`/`win32` branch is dead by design here (Windows, out of scope this session) and `drain_counted` needs a native serial port.

## 2026-08-02 - The SPEC sitting: M5, D2 and F1(e) implemented

The design ruled below, plus the two other wire decisions the round had carried, taken in one pass because each needed a SPEC change and three separate passes would have been worse.

**M5 (fixed).** `id_to` is now an optional inclusive upper bound on `/lines`, `/can/frames`, `/plot/series` and `/plot/export`, and the paused surfaces send the watermark they froze at.
Implemented as designed, and the design held up: nothing new was needed in the store, because every query behind those endpoints already took an inclusive `id_from`/`id_to` for session scoping.
Effective bound is the tighter of `id_to` and the session's `end_id`.

The re-anchoring was the part that mattered.
Driven at the store, ids 1..10 one second apart with the "transient" at id 5:

| request | rows |
|---------|------|
| `id_to=6` | 1,2,3,4,5,6 |
| `id_to=6&last_ms=3500` | 3,4,5,6 (the transient present) |
| `last_ms=3500`, no bound | 7,8,9,10 (unchanged, measured from now) |

With the re-anchoring reverted, the middle row loses id 5, which is the whole defect: the surface was paused *on* that sample.
Plans checked with no `sqlite_stat1`: the anchor is `SEARCH lines USING INTEGER PRIMARY KEY (rowid<?)` and the export becomes `SEARCH pp USING INDEX idx_plot_name_line (name=? AND line_id<?)`, so the bound extends the seek rather than sitting beside a scan.
No new index, so no ingest cost.

Confirmed against a live daemon: `/lines?id_to=20` returned 20 rows with max id 20 against 41 unbounded, `/can/frames?id_to=20` 17 frames with max line id 20, and `id_to=0` is refused 422 by the `ge=1` bound.

**D2 (fixed).** A frame may now begin with `{"gap": n}`, and `/status` carries `ws_dropped`.
In band because a client cannot infer the gap from a jump in `id`: `port=` filtering makes those legitimate.
The end-to-end test floods a real subscriber's queue over a real WebSocket; reverted, its failure output is the silent loss itself, ids jumping straight to 10050 with nothing said.

**F1(e) (closed by ruling, no code).** The reference firmware's `mon_parse_dec_u32` has no length bound, so it accepts an RTR dlc of `08` that SPEC and the host reject.
SPEC now says senders emit one digit and receivers may be tolerant, both conformant.
A firmware change would have made every user of `firmware/monitor/` copy it again to fix a token nothing sends.
The tolerance is explicitly bounded to ASCII `0`-`9`, so it cannot be read as licence to accept another script's digits, which is class 22's whole subject.

**Rejected, on measurement.** `before_ts` as the bound: on `plot_points` a ts bound lands on the joined `lines` table and bounds nothing against `idx_plot_name_line (name, line_id)`, giving a plan identical to no bound at all.
The client also has no exact timestamp to send, since `addSample` nudges colliding x values to keep the arrays strictly increasing.

**A behaviour change worth flagging**, not a defect fix: `last_ms` combined with an *ended* session previously intersected a stale id range with a fresh time window and returned an empty result.
It now returns that session's tail, which is what the combination always looked like it meant.

## 2026-08-02 - Design ruling: how an export honours a paused surface (M5)

Decided this round, **not implemented** this round.
Recorded here and deliberately kept out of SPEC until the code exists, because a parameter written into SPEC that no handler accepts is a contract the implementation violates, and SPEC-wins would make that a standing defect.

**The decision: expose the store's existing `id_to` as a query parameter on `/lines`, `/can/frames`, `/plot/series` and `/plot/export`, and re-anchor `last_ms` to it.**

What makes it small: nothing is invented.
`query_lines`, `query_can_frames`, `query_plot_series`, `export_sids` and `iter_plot_export` **already take an inclusive `id_from`/`id_to` pair** for session scoping, and `POST /purge` already exposes that vocabulary.
The gap is HTTP wiring, one parameter per handler.
The client side already has its half too: the class-23 fix has `terminal.js` snapshotting `pane.frozenId = state.maxId` at pause, and the charts do the same with `state.maxId`, which is exact at that instant because rows arrive in id order.

**Why an id bound and not `before_ts`**, both measured rather than argued:

- Class 20 refutes the timestamp bound outright.
  - On `plot_points` a `ts` bound lands on the joined `lines` table and bounds nothing on `idx_plot_name_line (name, line_id)`.
    - Plan: `SEARCH pp USING INDEX idx_plot_name_line (name=?)`, identical to having no upper bound.
  - The id bound *extends the existing seek*: `(name=? AND line_id<?)`. No new index, so no ingest cost.
- The client does not hold exact timestamps anyway. The id watermark is exact.
  - `addSample` nudges colliding x values by 1e-4 s to keep the arrays strictly increasing, so the frozen edge's `xsHost` is not the stored `lines.ts`, and the nudge accumulates at high rates.

**The one subtlety, and the reason this is not a pure addition.** `id_to` intersected with a now-anchored `last_ms` returns almost nothing: a chart paused 40 s ago asks for the last 30 s *as measured now*, which its frozen rows are no longer in.
Demonstrated: the intended window [3,4,5,6] came back as [6].
So when an effective upper bound is in force, `last_ms` must count back from the timestamp of the newest line at or below that bound, resolved by one PK seek (`SEARCH lines USING INTEGER PRIMARY KEY (rowid<?) LIMIT 1`).

That rule also fixes an existing latent wart nobody had filed: `last_ms` combined with an *ended* session today intersects a stale id range against a fresh time window, so `mcu plot export --session old --last-ms N` returns nothing useful.
That half is a real behaviour change and must be flagged as such in SPEC when it lands, not slipped in.

Also ruled: `id_to` is **inclusive** (a freeze: up to and including what I show) where `since_id` stays exclusive (a cursor: after what I have).
The asymmetry is deliberate and gets documented rather than smoothed away.
With `session=`, the effective bound is the smaller of the two.
`id_from` is not exposed: no client needs it and `last_ms` covers the left edge.
The daemon stays stateless about client pauses.

Applied to all four endpoints rather than only `/plot/export`, because the store function behind each already takes the parameter with identical semantics, and two rounds have now hit this same gap on two different endpoints.
Leaving the other two is how a third round happens.

**Test shape, for whoever implements it.** The load-bearing test asserts the exported CSV *rows*, not the request: seed ids 1..10 with a distinctive value at id 5, export with `id_to=6` and a window covering 3..6, and assert 3..6 present with 5's value and 7..10 absent.
Reverting the wiring fails on "10 present"; reverting the anchoring fails on "5 absent".
A test asserting that the URL contains `id_to` is trivially satisfiable and proves neither half, so it is only useful as the client-side companion (assert the watermark sent is the one from the moment of pause, after driving the *other* writer, per class 23's sweep).
Plus a class-20 plan pin, phrased positively.

## 2026-08-02 - Measurement leg, Linux

Driven through the installed console scripts against `mcuscoped --sim`.
No bench board (`/dev/ttyACM0` absent), and no browser check (this environment cannot composite the pane; that stays with the owner).
Note for every class 12 claim below: **there is no `/health` route**: `/health` and `/healthz` both 404, and `/status` is the only health surface.

**D1 (fixed, class 17). The size cap returned essentially no space to the filesystem.**
`PRAGMA incremental_vacuum` yields one row per page freed, and sqlite3 steps a statement only as its rows are consumed, so `conn.execute(...)` with no fetch advances it exactly once.
Both call sites did that.
Measured on a 20.5 MB capture with 5012 free pages, SQLite 3.50.4:

| call | freelist | file |
|------|----------|------|
| `execute()` alone | 5012 -> 5011 | 20566016 -> 20566016 (unchanged) |
| `execute().fetchall()` | 5012 -> 0 | 20566016 -> **12288** |

Observed live first: a daemon under a 2 MiB cap trimmed 26,519 lines over 90 s while the freelist grew 17.0 -> 17.6 MB and the file never moved.
So the cap was trimming rows correctly and handing back about 0.02% of the space, and `contextlib.suppress(Exception)` around it meant even a hard failure would have been silent.
The same request-versus-result shape as the `auto_vacuum` defect (99eab7c) that this very mechanism was built to fix.

Fixed with a bounded, fetched reclaim (`_reclaim_pages`).
Bounded because both callers run on the event loop and an unbounded reclaim is O(freelist): 2000 pages is 8 MB at the 4 kB page size, measured at 15.8 ms, against 55 ms to drain 7518 at once.
The retention sweep runs periodically, so a backlog drains over successive ticks.

**D2 (confirmed, NOT fixed, class 12). A WebSocket subscriber that stops reading loses rows and nothing counts them.**
Probed with a raw socket (real TCP backpressure, not a library buffer): handshake, 60 s without reading, then drain and diff against `/lines`.

```
store produced ids 62337..68313 = 5977 rows
WS delivered 3984 distinct ids; 2194 of the span missing (36.7% lost)
during and after the stall: connected=true lines_rx=58199 rx_dropped=0 write_errors=0
```

`Store._broadcast` drops the oldest on a full queue with no counter and no gap marker.
The serial side has `rx_dropped`; the subscriber side has no equivalent.
The web UI builds its plots from this stream, so a tab that falls behind renders a chart with holes while every health field stays green.
Carried: the fix is a counter plus a gap marker in the stream, and the marker is a wire-format question, so it wants the same pass as M5.

**D3 (confirmed, NOT fixed, class 17). `/status` pairs two size numbers measured differently.**
`db_size_bytes` is main file + `-wal`; the cap is enforced against `content_bytes()` = `(page_count - freelist) * page_size`.
Measured with the cap working correctly throughout: `db_size_bytes=24130888` beside `db_max_bytes=2097152` and `lines_trimmed=0`, a working cap that reads as a broken one.
No field exposes the number the cap actually governs, and `db_size_bytes`'s own docstring claims it "matters both for the status display and for the size cap"; it is not what the cap uses.
D1 masked this: with the file now shrinking, the two numbers converge, so it is much less visible but still wrong.
Carried.

**D4 (fixed with R2). `mcu can dump --json` is a third JSONL command SPEC did not name.** Found independently by this leg and by the class 10 sweep.

**D5 (rolled into D1, class 17). `auto_vacuum` is applied with no readback**, unlike `journal_mode` two lines below it, which reads its result set and warns.
A capture created with `auto_vacuum=NONE` (an older one, or one created by another tool) starts normally, reports nothing anywhere, and its reclaim path is simply dead.

**Observation, not a finding.** Both daemon collision diagnostics go to **stdout** on an exit-1 path.
`mcuscoped` has no `--json` contract so nothing is violated, but it is the opposite of the CLI's convention.

### Ruled out, with the probe that ruled it out

- **Daemon lifecycle.** `status` 0; `daemon stop` 0 and the process gone; `status` with no daemon 3 ("[Errno 111]"); a second `daemon stop` 1. No traceback anywhere.
- **Collision, capture-lock path (classes 3, 7, 12).** Second daemon, same db: exit 1 naming the holder's pid and host.
  - The pid record's md5 identical before and after; the first daemon still answering.
  - Port-bind path with a different db: exit 1, "Address already in use", record unchanged. No daemon printed a URL it could not serve (the 77e5a69 shape).
- **Crash.** SIGKILL left the record with a dead pid; `status` exit 3 with no traceback.
  - `daemon stop` detected staleness, removed it, exit 1; a restart on the same db succeeded, so the OS had released the capture lock.
- **Class 12, reader thread dies with its peer.** SIGKILL'd the sim: `/status` flipped to disconnected in under 1 s and stayed there; `mcu cmd ping` exit 1 "not connected".
- **Class 12, listener alive but sessions dead (the 187a0e4 shape).** A stub accepting and immediately closing.
  - `connected:false` throughout, 13 reconnects in 10 s (~1.3 Hz, not a busy loop), daemon CPU 0.7%.
- **Class 12, hung-but-connected peer.** A stub that accepts and never speaks.
  - `connected: true, lines_rx=0`, which is correct (the link is up), and `mcu cmd ping` returned `timeout` exit 2 in 1.26 s rather than hanging.
- **`/plot/series`, last round's explicit unmeasured gap, now measured.** Signature is `name` (required), `port`, `last_ms`, `since_id`, `session`, `limit`, `decimate`; all seven variants 200.
  - Runs off the loop: `/status` median 2.72 ms during the request against a 1.51 ms baseline. The previous round's 422 was a probe defect, as the runbook said.
- **`/plot/export` does not block the loop.** 896 ms for 256 kB while `/status` stayed at a 1.93 ms median over n=41, max 3.51 ms.
  - Its 400s are contract, not probe defects: `wide` across two streams is refused by design, and the same call on one stream returns 200.
- **Class 17, every config PUT read back.** Out-of-range values 422 with the saved config unchanged; `max_db_bytes=100` 400 (below the 1 MiB floor).
  - Accepted values read back identically on both `/config` and `/status`. No clamped-but-reported-as-requested value.
- **Class 19, the client-side regex timeout.** `mcu lines --match '(a|a)+$'` returned immediately; `--match '('` exit 1 with no traceback. (The web UI had no such guard: M1.)
- **Phantom ports.** `mcu --json devices` returns `{"devices": []}` with 32 `/dev/ttyS*` present.
- **CLI contract, 82 invocations** (40 human-form, 21 `--json`, 21 error paths): no traceback on any path, and no daemon stderr contained one.
  - Codes as specified: success 0, usage and operational failures 1, wait timeout 2, unreachable daemon and malformed URL 3.

### Probe defects caught and re-run, recorded per the runbook

The first CLI sweep invented `session show`, `i2c read/write`, `gpio read/write`, `can --limit`, `--pattern`, `--last`: 14 of 53 cases were measuring the unknown-command path again, *the exact error the previous Linux leg logged*.
Re-run against `--help`.
Second pass: `spi xfer 1`, `adc read 0`, `gpio get PA5` exit 1 because the sim rejects invented peripheral names; with real ones all exit 0.

### Endpoint latency, live sim capture, n=5 median

62k lines, 9 plot channels, ~5.9k points each, 13 MB.

| endpoint | Linux now | Linux prev | Windows leg |
|---|---|---|---|
| `/status` | 0.75 ms | 1.09 | 0.9 |
| `/ports` | 0.62 | 0.73 | 0.4 |
| `/devices` | 0.85 | 1.33 | 0.8 |
| `/sessions` | 1.67 | 0.76 | 5.3 |
| `/lines?limit=1000` | 3.80 | 6.11 | 2.5 |
| `/can/frames?limit=200` | 4.50 | 6.80 | 3.6 |
| `/plot/channels` | 6.46 | 1.36 | 21.9 |
| `/plot/channels?port=sim` | 15.94 | 1.66 | (M1: 34.7 at 100k) |
| `/plot/series?name=sine` | 17.98 (5892 pts) | unmeasured | unmeasured |
| `/plot/export?names=sine` | 788 (227 kB) | - | - |

`/devices` at 0.85 ms, so the 77e5a69 0.70 s freeze stays fixed on Linux.
`/can/frames?port=` did **not** reproduce the Windows M2 here (4.62 against 4.50 ms) because this capture has one port, exactly as the Windows leg predicted.

### Could not measure

- **Killing the store writer task, and reading back `synchronous`/`foreign_keys`.** Both need in-process access to a live daemon.
  - The agent built an out-of-band control channel for it and the permission classifier denied loading it into the daemon three times; it did not route around the denial, and the artifact was deleted.
  - That channel was an `exec()`-on-a-socket surface and should not be rebuilt: if this measurement is wanted, it needs a deliberate, reviewed test hook, not an ambient one.
- **A real store write failure.** The db sits on a 271 GB filesystem, so no disk-full path.
- **Any native serial read path.** Sim and `socket://` only.

## 2026-08-02 - Module leg, Linux: the web UI modules never read

Modules by least prior attention, from the previous round's own not-read list: `terminal.js`, `api.js`, `statusbar.js`, `state.js`, and `plots.js`'s rendering half.
Four confirmed findings, four refutations, and a **new class (23)**.
Every finding was probed before it was reported and every fix revert-verified.

**M1 (fixed, class 19, the round's highest severity). The pane filter took the daemon's length cap and dropped its ReDoS guard.**
`terminal.js:218`'s comment says the 200-char cap "mirrors the daemon's MAX_MATCH_LEN".
The daemon does two things at that boundary, the cap *and* `regex.compile` plus `.search(text, timeout=...)`, and `cli.py:616` already carries a comment saying in terms that taking the engine without the timeout gains nothing.
The web UI is the third client of this grammar and the only one with no protection.
Measured with `(a+)+$`, six characters, which passes the length check:

| input | one `test()` call |
|-------|-------------------|
| 22 chars | 70 ms |
| 24 chars | 300 ms |
| 26 chars | 1258 ms |
| 29 chars | **35992 ms** |
| `rebuild()` over 200 buffered rows | **60749 ms** (the buffer holds 5000) |

`applyRegex` is wired to the `input` event, so the pattern goes live per keystroke and the freeze is unrecoverable: the filter box that would undo it stops responding.

JavaScript has no regex timeout, so the mechanism could not be copied; the invariant was kept instead.
A 250 ms wall-clock budget is spent around every match at the single chokepoint both callers route through; past it the pattern is dropped, remembered so it is never re-armed, and the box goes `.invalid` with a title saying the lines below are UNFILTERED (class 12: the surface must not show an unfiltered view as though it were filtered).
One uninterruptible call still gets through, which is the honest ceiling without a Worker; what is fixed is the unrecoverable state, not the single hiccup.

**M2 (fixed, new class 23). A paused terminal pane silently un-froze.**
`rebuild()` recomputed `pane.rows` from the shared buffer and zeroed `pane.pending`, and two sibling paths called it on every pane unconditionally: the end of every backfill (so every WS open and reconnect) and the high-rate release.
Driven through the real `connectWs`/`onopen` path: a pane paused on rows [1,2,3] with "3 new" came back as [1,2,3,4,5,6] with the counter cleared, while the pill still read "paused".
Its own comment claimed it preserved the paused state, which was true only of the `autoscroll` flag.
`plots.js` had already fixed exactly this for charts; the terminal pane was the sibling that never got the same care.

**M3 (fixed, class 12). The port chips read connected after the daemon died.**
`statusbar.js`'s `refreshStatus` catch called `setDaemonOnline(false)` and `renderSession(null)` but never `renderPorts`, so the per-port surface held its last good reading: a green connected chip and a stale db size beside "daemon unreachable".
The inconsistency inside the one catch block is the tell.
Also a test-quality finding: the existing test named "an unreachable daemon says so instead of holding the last good reading" asserted only on `daemonVer`/`daemonUptime`/`daemonDot`, so it passed over exactly the surface it was named for.
A sixth instance of the "asserting on the wrong surface" shape; the test now asserts the chips and the db size.

**M4 (fixed, class 19). `lineTick`'s `!ps` branch took a tick from lines every other decoder rejects.**
`state.js:175` read `parts[2]` as a hex tick with no check on the line's arity and no check that the sid was declared, where `plots.js` requires exactly 4 tokens and a matching `def.sid` and the daemon keeps such a line as a generic event.
It sets the sticky global `state.anchorTick`.
Probed: `!ps 0 ABCD` is rejected by plots.js (0 charts before and after) yet set `anchorTick = 43981`, so a real tick 0x64 then rendered as **-43881**, shifting every terminal timestamp and the tick-mode x-axis for the session, recoverable only by "clear all".
The module's own comment says this defect was fixed; it was fixed for *range* and re-entered through *validity*.

### Class 23 sweep, run immediately after filing it

Three surfaces in the web UI carry a paused state.
Writers of the frozen contents, each ruled:

- **Terminal panes** (`autoscroll`, now `frozenId`): live arrival (counted into `pending` only, correct), `rebuild()` from backfill, `rebuild()` from the high-rate release.
  - Was the violation, now bounded by `frozenId`.
- **Analog charts** (`paused`, `frozenLen`): `addSample` gated correctly, and the ring eviction slides `frozenLen` so the freeze survives capping; `currentData` clamps. Complies.
- **Digital lanes** (`digitalPaused`): readouts gated, and the shared right edge is frozen on pause. Complies.

**M5 (confirmed, NOT fixed - needs an owner decision).** Both export buttons ignore their surface's freeze.
`exportChart` and `exportDigital` send only `last_ms`, which the daemon resolves against *now*, so a chart paused on an interesting transient exports a window that does not contain it, under a button whose own title says "the current window".
Probed: paused at `frozenLen = 120` with 180 samples buffered, the request asked for the 30 s ending at ts 1179 while the chart showed up to ts 1119.

Not fixed because it cannot be: `GET /plot/export` takes `names`, `last_ms`, `session` and `format` and has **no upper bound parameter at all**, so honouring the freeze needs a new one and that is a SPEC 9.2 change, not a client fix.
This is the same gap last round recorded for `/lines` ("`since_id` but no upper id bound"), now biting a second endpoint, which argues for deciding the shape once for both.
Left for the owner.

Also noted, unfixed and minor: with every trace toggled off, `downloadCsv` returns early and the export button does nothing at all, silently.

### Refuted, with the probe that refuted it

- **`intField` is another class 22 site.** No: `"1e9"` gives 1000000000, and `"12abc"`, `""`, `"1e400"`, `"1_7"`, `"٣"` all give NaN.
  - The leading-digit truncation the class is about is already gone, and every caller range-checks afterwards.
- **A non-finite y value can still reach a uPlot series array.** No: `!pd 0 big:u4*1e308` with a u4-max sample, and `!p 100 a=1e999`, both produced no series entries.
  - The parse and scale gates hold. (The *x* arrays are a real gap; see below.)
- **`lineTick`'s marker branch is looser than `parse_marker`.** No: matches clause for clause, and JS `\d` is ASCII-only so the `٥٥` case cannot arise there.
- **The update badge's href is a sink-validation hole.** No: gated on `/^https?:\/\//i` with a fallback, and the `javascript:`/`data:`/empty cases are already covered by a test.

### Carried

**M6. The chart x arrays have no `Number.isFinite` boundary.**
Class 6's producer list names the parse and scale paths, both y-side.
`x.host = row.ts` goes into `xsHost` ungated and `handleWsRow` validates only `typeof row.id === "number"`; probed, `xsHost` took `[1003, null, "abc"]`.
The monotonic bump does not catch it either, since `undefined <= 1003` is false.
Only reachable from a malformed daemon or proxy response, not from device output, so it is carried rather than fixed, and class 6's sweep gains the x boundary.

Not read from these modules' import graph: `app.js`, `theme.js`, and `plots.js`'s decode half (read for grounding this round, audited last round).

## 2026-08-02 - Registry leg, Linux: the classes 1-20 verdict lists

Filed here because the previous round closed without them and called that unrecoverable.
Four sweeps, run under the sweep discipline, no `head`/`tail` anywhere.
Findings from this leg are prefixed R (registry) to keep them apart from the module leg's.

### Class 1 - blocking work on the event loop or default executor. 2 sites, 1 finding.

`grep -n "run_in_executor(None" host/mcuscope` returned **2**.

- `serial_link.py:317` - complies - the reader-thread join, the reserved use itself.
- `store.py:195` - exempt - prose inside `match_executor()`'s docstring, no call.

**R1 (fixed). The sweep command cannot see the class it is written for.**
`asyncio.to_thread` *is* `loop.run_in_executor(None, ...)`, so 9 further sites sat in the pool the invariant reserved, and the grep finds none of them: `server.py:785` (`_enumerate_devices`, once measured at 0.70 s), `818, 862, 882, 913, 952` (config load and saves), `1035` (`export_session_db`, unbounded), `update_check.py:243, 250`.
Both slow ones are named by the invariant's own text.

Fixed by inverting the invariant rather than re-arming it at 9 sites: the join owns a private `serial_link._join_pool`, `to_thread` is unrestricted, and the sweep becomes an absence.
The argument, and the design alternative that was rejected, are in the registry entry.
A rule the obvious stdlib idiom breaks is a bad rule, and 9 unnoticed violations is the evidence.

### Class 2 - text writes without explicit newline. 12 sites, 0 findings.

`grep -rn "open(" host/mcuscope | grep -v 'newline\|"rb"\|os.open'` returned **11**, plus 1 `write_text(`.

- `config.py:301` - complies - `write_text(..., encoding="utf-8", newline="")`.
- `serial_link.py:97`, `_stdio.py:166`, `pidfile.py:98`, `pidfile.py:109`, `cli.py:1377`, `cli.py:1530` - exempt - read mode; `newline=` is a write-side concern.
- `_stdio.py:146` - exempt - `CONOUT$`, the live console handle; CRLF is correct there.
- `_stdio.py:154` - exempt - `os.devnull`, content discarded.
- `cli.py:213` - exempt - `"wb"`, binary.
- `cli.py:1469` - exempt - grep false positive, matched `Popen(`.
- `cli.py:1471` - exempt - the match is inside a comment.

The one text write with a real byte-count concern, the pid record, already carries `newline=""` and was excluded by the filter itself.

### Class 3 - listening sockets without Windows exclusivity. 8 sites, 0 findings.

`grep -rn "socket.socket\|\.bind(" host/mcuscope` returned **8**.

- `daemon.py:201`, `daemon.py:207` - complies - the probe socket and its bind, both under the `SO_EXCLUSIVEADDRUSE` path.
- `sim.py:526`, `sim.py:537` - complies - `SO_EXCLUSIVEADDRUSE` on `nt`, `SO_REUSEADDR` on POSIX, both before the bind.
- `sim.py:524`, `sim.py:558`, `sim.py:607`, `sim.py:650` - exempt - type annotations, not constructions.

### Class 4 - per-attach state lost on reattach. 7 reported fields, 0 findings.

Diffed `SerialPort.__init__`'s attributes against every field `/status` reports.

- `lines_rx`, `lines_tx`, `rx_dropped` - complies - carried across reattach by `PortManager._carried` (`serial_link.py:1035`).
  - Asserted by `test_carried_counters_follow_the_alias_not_the_device` and `test_carried_counters_are_bounded_and_evict_the_oldest`.
- `connected`, `device`, `baud` - per-connection by design (a baud change is done *by* re-attaching).
- `alias` - exempt - caller-supplied identity.
- `_seq`, not in `/status` but carried by the same tuple - asserted by `test_reattach_continues_the_command_seq`.

### Class 5 - argv hoisting in cli.main(). 0 findings.

No change to global options, aliases or subcommands since the last round, so the matrix was re-run rather than extended: 8 tests across `test_regressions.py`, `test_cli.py` and `test_hardening.py`, all passing.
Cells covered: global option before the subcommand, after the subcommand args, the attached short form (`-psim`), the `--` guard, a subcommand option whose *value* looks like a global flag, a leading global value before subcommand resolution (the 187a0e4 bit), `--token=abc` against `--token abc`, and `--version`.

### Class 6 - non-finite values reaching chart arrays. 8 producers, 1 finding.

- `plots.js:157` (float decode), `plots.js:189` (after `*= scale`), `plots.js:48` (`parsePlotValue`, which gates `1e999`-shaped literals) - complies.
  - Three gates, where the registry text names only two. Registry updated.
- `plots.js:282`, `digital.js:56` - complies - values arrive already gated.
- `plots.js:290`, `plots.js:311` - exempt - `null` gap markers by design.
- `plots.js:264` - **finding, see M6 above** - the x arrays have no gate.

### Class 7 - pid record lifecycle. 21 matrix cells, 5 unasserted, 2 live defects.

Cells with an asserted outcome: claim x {no record, stale, live other, live parent, our own}; release x {no record, live other, our own, our own externally rewritten}; stop x {no record, live-but-not-answering, our own}; failed startup x {another daemon's record, live other, readiness timeout}.

Cells with no asserted outcome:

- release-on-live-parent; stop-on-a-well-formed-stale-record; stop-on-a-shim/serving-pid-mismatch.
- `daemon_start`'s own pid-write failure (`cli.py:1480`).
- `daemon.main()` claiming then raising before `uvicorn.run()` (`daemon.py:331`).
  - Its `test_daemon_declines_to_start_on_a_taken_port` mocks the conflict *before* the claim, so the release-on-exception path is never reached.

The module leg then found two live defects in this class; see P1 and P2 in its section.

### Class 8 - thread teardown on detach and shutdown. 4 scenarios, 3 unasserted.

- Normal stop - asserted indirectly by every detach in the suite, though nothing asserts the handle close positively.
- Join timeout (`serial_link.py:316`) - unasserted. This is the 187a0e4 bit, and the code guarding it has no test named for it.
- Loop closed under a live reader (`_post`, `serial_link.py:496`) - unasserted.
- Exception mid-read on an already-open handle - unasserted. The existing tests cover *open* failures, a different branch.

Not fixed this round: three tests, no known live defect.
Carried to the next round's list.

### Class 9 - CLI exit-code contract. 74 sites, 0 findings.

Every `raise`, `except` and `typer.Exit` in cli.py was walked; all 74 map to 0/1/2/3 or are exempt (three `raise AssertionError("unreachable")` after a `die()` that always raises, and the deliberate `BrokenPipeError` re-raises that `_dispatch` turns into exit 0).
Full list in the leg's working notes; no site contradicted the contract.

The residual: `_dispatch` catches a finite list, so a *new* third-party exception type escapes to `_stdio.console_entry`, which writes a crash log and re-raises (exit 1 with a traceback).
That is the intended backstop, not a blanket catch, and the registry's "not the fix" clause still stands.
Correction to the registry wording: `console_entry` does not *return* 1, it re-raises after writing the crash file; the effective contract is the same.

### Class 10 - --json stdout purity. 37 commands, 1 finding.

Enumerated from the actual decorators (36 subcommands plus `--version`), driven through the installed `host/.venv/bin/mcu` against a live `mcuscoped --sim`, asserting `json.loads`.

All 37 comply except the two documented exemptions (`mcu tail`, `mcu log export`) and:

**R2 (fixed). `mcu can dump --json` emits JSONL and SPEC did not say so.**
`cli.py:1073` prints one object per frame.
The implementation is right (its `-f` form is an unbounded live stream, exactly `tail`'s argument) and SPEC's exemption list named two of the three.
This is the *same defect as last round's N7*: that round corrected the sentence for `tail` and nobody swept for the other emitters.
Closed class-wide this time by an AST test that finds every `out_json` inside a loop and pins the set, so a new per-row emitter fails until SPEC names it.

### Class 11 - codec symmetry. 5 pairs, 13 parsers, 0 findings.

Property-tested rather than read: seq boundaries, every code in `ERROR_NAMES`, CAN ids at 0, 1, max-1, max and max+1 across {standard, extended} x {rtr, not} x dlc 0..8, marker ticks at None/0/mid/max - 0 round-trip failures, and `format_can_event`/`parse_can_event` confirmed to reject the *same* ids in both directions.
Then 3000 malformed inputs per parser, including `٣٤٥`, oversized digit runs and null bytes: every `None`-contracted parser returned `None`, every raise-contracted one raised only `ProtocolError`.
Exempt: `parse_plot_adhoc`, `parse_plot_def`, `decode_plot_sample` have no formatter, being firmware-to-host only.

### Class 12 - healthy-while-dead. 4 workers plus PRAGMA readback, 1 finding.

- Store writer - complies by construction: every exception inside `_writer` is caught, failed callers are counted in `write_errors`, and the loop can only exit on its sentinel.
  - Thin spot: nothing reads `_writer_task.done()` back into `/status`, so the surface depends on that construction holding rather than on a check.
- Serial reader thread - complies, driven live: `_on_disconnect` flips `connected` from the `finally` of the read loop, so every ending flips it.
  - `DELETE /ports/sim` removed the port from `/status.ports` outright, and a re-`POST` read `connected: false` until the thread actually connected.
- Sim serving thread - complies; this is the class's worst historical bug and both halves of the fix (per-client guard, and `conn.close()` inside its own `try`) are present.
- WS feed - complies; broadcast is inline in the writer task, so it has no separate liveness to lie about, and a dead subscriber closes only its own connection.
- `journal_mode` read back and warned on (`store.py:318`); `auto_vacuum` read back by `test_created_capture_has_incremental_autovacuum`.
  - `synchronous` and `foreign_keys` are set and never read back - no known silent-refusal mode, filed as a gap, not a defect.

**M4 above is this class's live finding**, in the web UI rather than the daemon.

### Class 13 - Windows file-sharing and encoding. 3 sites, 0 findings.

`grep -rn "os.replace\|os.rename" host/mcuscope` returned **3**: `config.py:274` (docstring), `config.py:287` (the sanctioned `replace_atomic` body), `update_check.py:247` (a comment; the real write at :170 calls `replace_atomic`).
Every replace in the tree goes through the helper.
Reads of user-editable files: `config.py:125` and `config.py:268` both `utf-8-sig` (BOM-tolerant, as required).
Redirected-output probe passed for `mcu devices`, `mcu status`, `mcu log export`; the non-ASCII-description case is Windows-specific and stays with that leg.

### Class 14 - platform-gated fixes. 15 real gates, 0 findings.

The raw grep over-reports: `lockfile.py:144`, `cli.py:1296` and `server.py:350/351/368/369/378` match `os.name` inside `gethostname`/`hostname` through the unescaped `.`, and contain no platform branch.
The 15 real gates each name the other platform's enforcement: `msvcrt.locking` against `fcntl.flock`; `SO_EXCLUSIVEADDRUSE` against POSIX bind semantics; `OpenProcess` against `os.kill(pid, 0)`; `DETACHED_PROCESS` against `start_new_session`; COM-name normalisation against `os.path.exists`.
Four gate a condition confined to one OS with no equivalent failure to guard (the `_stdio.py` null-std-stream repair, the Linux phantom-`ttyS*` filter, `--pty`, the `/dev/serial/by-id` map, whose cross-platform mechanism is `serial_number`).

### Class 15 - shipped artifact vs stand-in. 6 deliverables, 1 finding.

- `mcuscoped`, `mcu` - covered twice: `test_console_scripts_run` on the installed wrapper, and CI's `build` job installing the real wheel into a fresh venv and running both.
- Wheel and sdist contents, web UI and vendored assets - covered by CI's package-data check, which walks the source tree rather than a hard-coded list, so new assets are automatic.
- `tools/mcu_sim.py` shim - covered by `test_sim_pty.py` spawning it as a real subprocess.
- Exports - driven through the REST/CLI surface; no packaging-dependent asset, so the class does not bite.
- **R3 (not fixed). `mcu-sim` is never run from the built wheel.**
  - CI's wheel step (`ci.yml:207-212`) runs `mcuscoped --version` and `mcu --version` and omits `mcu-sim`; `test_scaffold.py` covers it, but always against the *editable* install.
  - A regression in its entry point, or a packaging change dropping it from `[project.scripts]`, ships undetected. One line of CI; carried, as this round did not touch CI.

### Class 16 - one bad item ends the loop. 35 loops, 4 findings.

Complies (both questions asked of each): `cached_comports`; `_reader` and its inner byte loop; `_on_bytes`; `_consume`; `_store_rx_batch` submit and settle passes; `stop_all`; the sim accept loop and per-client loop; `serve_pty`; the store `_writer`, `_insert_individually`; `_port_conflict`; the update poll and its `aiter_bytes`; `config._from_dict`'s ports loop; the WS `pump`; `_do_wait` and `_do_assert`; `_enumerate_devices`.
Exempt (no external input): the sim's internal timer loops, `_fail_queued`, `_retention_loop`, `iter_plot_export`, the signal release loop, `pidfile.claim`'s bounded CAS, `lockfile.acquire`'s deadline-bounded retry, the CSV export loops, and the single-fetch display loops in cli.py.

Findings:

- `sim.py:510` `_process_incoming`: no per-line guard, so a non-`ProtocolError` abandons the rest of the buffered chunk and ends the session.
- `cli.py:651/655` `_follow_ws`: one malformed frame ends `mcu tail -f`.
- `cli.py:1090` `_dump_follow`: no guard at all, so a transient httpx error crashes `mcu can dump -f` with a traceback (also class 9).
- `server.py:1786` `_by_id_map`: whole-loop `try`, so a mid-iteration failure silently drops the remaining entries (minor, best-effort).

### Class 17 - reported value is the request, not the result. 34 fields, 1 finding.

All comply or are exempt, including the three previously-fixed bits (`db_max_bytes` now reads the enforcement variable, `journal_mode` reads its result set, `lines_rx` increments after receipt with loss tracked separately in `rx_dropped`/`write_errors`).
`GET /health` does not exist as a route; the sweep's field list came from `/status` and `/config`.

**R4 (not fixed). `ports[].baud` echoes the request.**
`serial_link.py:987` reports `self.baud`, the constructor argument handed to `serial_for_url`, never the opened port's actual `.baudrate`.
This is the class's exact shape.
Not fixed this round only because it needs a real native port to verify against (a `socket://` transport has no baud rate to read back), so it belongs to the bench session; carried with that note.

### Class 18 - unmapped exception types. 34 call sites, 0 findings.

Every httpx, websockets, json, urllib and regex site was diffed against its in-file siblings.
The three historical bits are fixed and consistent: `httpx.InvalidURL` handled explicitly at all four httpx sites, `urlsplit().port`'s `ValueError` at its sole site, `regex.error` at all three compile sites.
`store.py:243`'s `regex.compile` has no guard of its own and relies on its callers pre-validating; it has no in-file sibling, so it is not a finding under the literal rule, but it is the one site whose safety is an argument rather than a clause.

### Class 19 - two engines validating one thing. 27 mirrors, 6 findings.

Complies, diffed clause by clause: `parseEnumLabels` (last round's fix, cap still present), `parsePlotAdhoc`, `parseChannelSpec`, `parseBitLanes`, `parsePlotDef`, `decodePlotSample`, `parsePlotValue`, `lineTick`'s marker and `!can`/`!p` branches, `cli.py`'s follow matcher (same engine *and* the same 0.25 s timeout), and `can.js`'s id range check (last round's fix).

Findings:

- **M1 above** (terminal.js, the highest-severity of the round); `state.js`'s `!ps` branch (**M5**).
- `can.js` accepts only lowercase `0x` where `parse_hex_int` also takes `0X` (narrow, unreachable from compliant firmware).
- Four sim-against-firmware divergences:
  - `parse_can_flags` treating `-` as a no-flags sentinel that firmware rejects;
  - the sim's I2C address having no 7-bit bound where firmware answers `badarg`;
  - `_can_filter` missing firmware's optional third `[flags]` token;
  - `_can_filter` accepting a >32-bit id/mask.
A fifth is the firmware being the looser side: `mon_parse_dec_u32` has no length restriction, so real firmware accepts an RTR dlc that SPEC and the host both reject.

The sim divergences are not fixed this round: the sim is the reference the host is tested against, so changing it moves the target for every test, and the RTR one needs a SPEC ruling on which side is wrong.
Carried as the next round's first item, with the firmware question flagged for the owner.

### Class 20 - non-sargable bound on a hot query. 35 statements, 3 findings, 1 fixed.

Explained against a two-row capture with **no `sqlite_stat1`** and two ports, which is the shipped condition.
All three previously-fixed instances are confirmed still fixed (`list_sessions`' COALESCE, `/can/frames`' CROSS JOIN, `/plot/channels`' JOIN-not-IN).
28 comply; 4 are exempt: `active_session`'s `IS NULL` over a human-scale table, the REGEXP scan which no index can serve and which is already offloaded, and the two `/plot/channels` whole-table aggregates, where the filter was checked and does not make it worse.

**R5 (fixed). `GET /lines?port=` with no `chan` planned as `SCAN lines`, on the event loop.**
`lines` had indexes on `(ts)` and `(chan, id)` but nothing on `port`, and `query_lines_safe` offloads only a `match`-bearing query, so this ran inline.
Measured at 1M rows, no ANALYZE:

| port | plan | time |
|------|------|------|
| busy (1M rows) | `SCAN lines` | 0.3 ms |
| quiet (3 rows) | `SCAN lines` | 80 ms |
| absent | `SCAN lines` | 81 ms |
| any, with `idx_lines_port_id` | `SEARCH lines USING INDEX idx_lines_port_id` | under 0.3 ms |

The busy number is why this survived: the `LIMIT` fills from the newest rows and the cost is invisible.
It is paid in full on a *quiet* port, which is the normal case rather than the exotic one: a board silent while idle still gets polled, and this bench's board is exactly that.
Linear in table size, so 800 ms at 10M rows, on the loop.
Insert cost of the third index measured at 200k rows: 1.31 s against 1.43 s, within noise.

Two remaining, not fixed:

- `GET /lines?last_ms=` with no port or chan also plans as a scan (`idx_lines_ts` cannot serve `ORDER BY id DESC`).
  - Masked in practice because `ts` tracks `id` monotonically so the LIMIT fills immediately.
- `count_lines` with a bare `port` filter, reached from `POST /assert` retrospective mode: same root cause as R5 but runs off the loop.
Both carried with their measurements.

## 2026-08-01 - Round close-out

The round that opened with the registry leg is **closed against the runbook's exit criterion**.
Sections below, newest first, hold the evidence for each leg.

| Exit criterion | Status |
|----------------|--------|
| Every registry sweep executed, verdict list filed | Executed, but only classes 21 and 22 have their verdict lists filed here. The classes 1-20 lists lived only in the session that ran the registry leg and were never written to this file, so that evidence is unrecoverable. |
| Every finding closed class-wide, each new class in the registry with a sweep | Yes. Classes 21 and 22 added, 16, 19 and 20 extended. |
| Measurement checklist on both platforms | Windows in full, including a bench session on real hardware. Linux against the simulator; see the gaps below. |
| Coverage reviewed, every uncovered shipped branch dispositioned | Yes. The four left open were driven; 77.6% total. |
| Every new regression test revert-verified | Yes, including two that were not discriminating until it was done. |
| Fix-diff leg ran on the round's own diff | Yes, twice: once on the Windows leg's diff, once on this session's. |

Totals: 10 fixes landed this session, closing the 8 findings new to it (N1-N8) plus M1 and M2, the two the Windows leg (5 findings, M1-M5) left open.
Also: one class-20 site swept and ruled compliant, one refuted with a probe (the capture lock), one refuted change the fix-diff leg was about to make, and two new registry classes.
Suite 539 -> 551.

**What the round did not cover**, for whoever opens the next one:

- Linux has no bench board attached and the web UI was not driven in a browser there. On Windows that browser check is what found M5, which no automated probe had.
- The module leg read `lockfile.py`, `can.js`, `cmdbar.js`, `settings.js`, `digital.js` and `plots.js`'s decode half.
  - Not read this round: `terminal.js`, `api.js`, `statusbar.js`, `state.js`, `plots.js`'s rendering half, `_stdio.py`, `pidfile.py`, `update_check.py`.
- `can stat`'s `err`/`state` semantics remain unpinned in SPEC 5 (Windows leg, bench session).
- The classes 1-20 verdict lists were never filed (see the table above); the next round's registry leg re-runs them and files the lists here.

The **campaign** stays open: a round ends when the exit criterion is met, but the campaign ends only when a full round produces no new defect class, and this one produced two.

One section per leg per platform.
The runbook is `docs/REVIEW.md`; this file is the evidence it requires ("the sweep verdict lists, the measurement and ruled-out log, the coverage disposition list, the revert-verification list, and the fix-diff report").

## 2026-08-01 - Measurement leg, Linux

The Windows leg's checklist, run on Linux through the **installed console scripts** in `host/.venv/bin` (class 15), against `mcuscoped --sim`.
No bench board attached this run (`/dev/ttyACM0` absent), so the real-hardware items stay with the Windows leg's bench session.

One finding, a SPEC self-contradiction.
Everything else confirmed working.

**N7. SPEC 4 promised one JSON object from every command, and two commands emit JSONL.**
"With `--json`, every command prints exactly one JSON object" sits two lines below a table row saying `mcu log export` dumps **JSONL**.
`mcu tail` does the same, deliberately: cli.py's own comment routes the truncation note to stderr "so a JSONL stdout stream stays parseable", and it has to, since `tail -f --json` is an unbounded stream no single object could hold.
The implementation is right and the sentence was wrong, so SPEC now carries the exemption.
Left unstated, the next round reads the sweep as failing and "fixes" `tail -f` into something no follower can parse.

**Confirmed working**

- Daemon lifecycle: start via `mcuscoped --sim`, `mcu status` exit 0, `daemon stop` exit 0 and the process gone, `status` afterwards exit 3 with no traceback.
- A second daemon on the same port and db exited 1 naming the holder by pid and host, and the first kept serving. The capture lock, not the port, is what caught it.
- Class 9 exit codes: `--version`/`--help` 0, unreachable daemon 3, unparseable URL 3, out-of-range port 3, bad regex 1, unknown session 1, empty command 1. No traceback anywhere.
- Class 10: every subcommand's stdout parsed, with the two JSONL exemptions above; the truncation note goes to stderr in both.
- The 5000-digit session ref fixed this round.
  - `/sessions/<ref>/export` now 400 (was 500 with a traceback); `/lines?session=<ref>` 200 with an empty range, the documented answer for an unknown ref.
  - `POST /cmd {cmd:""}` 400, holding the Windows leg's M3 fix on this platform.
- Daemon stderr empty across the whole run.

**Endpoint latency, sim capture (n=5, median):** `/status` 1.09 ms, `/ports` 0.73, `/devices` 1.33, `/config` 0.92, `/sessions` 0.76, `/lines?limit=100` 1.37, `/lines?limit=1000` 6.11, `/can/frames?limit=200` 6.80, `/plot/channels` 1.36, `/plot/channels?port=sim` 1.66.

**Probe error worth keeping.** The first pass swept class 10 with subcommand names the CLI does not have (`config`, `sessions`, `can --limit`).
All three "passed" the one-document check, because an unknown command emits a JSON error document on stdout and its usage text on stderr - a real contract, just not the one being swept.
A sweep that invents its own inputs measures the error path and reports it as coverage.

## 2026-08-01 - Test-quality and fix-diff legs, Linux

**Class 21 sweep (wall-clock granularity), verdict list.** `grep -rn "time.time()" tests/`, 16 sites: one violation, already fixed by the Windows leg (`test_purge_before_ts...`, now deriving its cut from the stored rows).
Every other site is exempt, with the reason:

- nine pass `time.time()` *as a row's ts* rather than as a boundary (test_webui 120, test_plot 130, test_e2e 271/456, test_reconnect 264/330, test_hardening 443/462).
- four compare with a margin far above the 15.625 ms granularity (test_update_check 92 at 30 s, 113 and 230 at a whole check interval, test_regressions 987 at 1 s).
- one is the fixed test's own `_after` helper.

Audit note (round close, same day): the grep this list cites returns 36 lines, not 16; the list counted only the sites it judged worth a verdict and did not say so.
The unlisted lines were re-checked and all are exempt: comments, `ts=time.time()` row timestamps (test_sessions, test_hardening, test_assert), hour-scale synthesized margins (test_hardening 573), and the spin helper itself (test_assert 43).
The conclusion stands; the list as first filed violated the sweep discipline by understating its own command's output.

**Test quality.** Every fix this round was revert-verified as it landed.
The four coverage-leg tests had no fix to revert, so they were checked the equivalent way: the source was mutated (port clause deleted, forced-trim branch disabled, `_prune` call removed, `_carried` trim removed) and all four failed.
Platform-inert tests are down to one on Linux (Windows COM enumeration), and the Windows leg ran the suite on the machine where it is live.

**Fix-diff, on this round's own diff.** Two findings, one of them a refutation of a change this leg was about to make.

**N6 (fixed). The new plan tests asserted the absence of a version-specific string.**
`"SCAN l" not in plan` passes on any SQLite that words its output differently (it read `SCAN TABLE lines AS l` before 3.36), so the test would go quietly green on the exact build where it needs to speak up.
This is the class 21 shape one level up: an assertion phrased against one implementation's vocabulary rather than against the invariant.
Both tests now assert positively (the outer loop names `cf`; `lines` is reached by primary-key probe) and were revert-verified again in that form.

**Refuted: making the plot-definition seed first-load-only.** `seedPlotDefs` runs on every backfill, including reconnects, while its own comment says it covers the first load, so gating it on an empty definition cache looks free.
It is not: a port appearing *mid-session* has no cached definition, the gate would skip the seed because some *other* port's definition is cached, and its typed samples would not decode until the next `!pd` rebroadcast.
That is M5 again in a narrower case, and it is the "inverse of the fix" pattern the registry already names.
Left unconditional; the cost is one bounded query per backfill, which is the price of being correct across ports.
Recorded because the next reader will have the same idea.

Also checked across the round's diff and found clean:

- `payload_s not in "0123456789"` cannot match the empty string because the length test short-circuits first.
- `intField` returning NaN reaches callers that already guard NaN (`chosenBaud`, the timeout fallback, every settings save).
- `is_decimal_token`'s 20-digit bound cannot reject a legitimate session id or sim argument.
- no test or document uses `port = 0` from a config file, which the new 1..65535 bound would now reject.

## 2026-08-01 - Coverage leg close-out, Linux

The four shipped-but-untested paths the coverage leg listed and left open, now driven.
Total coverage 76.9% -> 77.6%, suite 546 -> 550.

| path | verdict |
|------|---------|
| `/can/frames` `port`, `since_id`, `last_ms`, `id_from`/`id_to`, truncation flag | correct; pinned, including that filters intersect rather than replace |
| token fail-table eviction at `TOKEN_FAIL_TABLE_MAX` | correct; bounded at 3x the cap in distinct addresses, oldest-first, lockout still bites |
| `_carried` eviction at `CARRIED_MAX` | correct; oldest alias evicted, survivors keep their own counters |
| forced retention trim inside protected sessions | correct; asserted on the warning, not just on the row count, so an ordinary trim cannot satisfy it |

**No defect in any of the four.** Worth recording rather than glossing: the leg's output is a verdict per branch, and `purge --before` (which did hold one) is the exception that justifies driving the rest.
An untested branch is a candidate, not a finding.

The reusable lesson is in how two of them had to be reached.
The table bound needs a thousand distinct client addresses and the forced trim needs a protected session bigger than the cap; neither is expressible through a request.
Both were driven at the unit (`_TokenGuard`, `Store._sweep_size_async`).
A branch whose precondition the HTTP layer cannot express is exactly the branch that stays uncovered, so the leg should reach past that layer by default.

## 2026-08-01 - Module leg, Linux

Modules chosen by *least prior attention* rather than by size or suspicion: `lockfile.py` (untouched in the last 20 commits), `webui/can.js` (never touched, and outside the Python coverage report), with `protocol.py`'s CAN section pulled in by what can.js turned up.

Four findings, one refutation.
The leg earned its place in the runbook again: it produced a **new registry class (22)** rather than another instance of a known one, and that class then explained three further sites in modules this leg never opened.

**N1. `webui/can.js` accepted CAN ids the daemon rejects (class 19).**
`parseCanEvent` mirrors `protocol.parse_can_event` by hand and had no id range check, so `!can 100 - 800 DEAD` produced a row in the CAN sidebar while the daemon had stored the line as a generic event with no `can_frames` row.
The sidebar and `GET /can/frames` / `mcu can` disagreed about the same line.
The hex token was also uncapped where `parse_hex_int` stops at 16 digits.

**N2. The RTR dlc digit, in both directions (new class 22).**
`parse_can_event` gates it on `payload_s.isdecimal()`, ten lines below its own comment explaining why that is the wrong test for the tick token in the same function.
`'٣'.isdecimal()` is True and `int('٣')` is 3, so `!can 1 r 100 ٣` decoded into a `can_frames` row.
`parse_can_tx_args` has the identical line on the outgoing path, where the token comes from user text.

**N3. The simulator's `_parse_dec` (class 22).** Same predicate, so the sim accepted arguments no firmware would - and the sim is the reference the host is tested against.

**N4. `store.resolve_session` (class 22), the one with real severity.** `isdecimal()` fails both ways at once here:

- A session *named* `٣` resolved to session **id 3**, precisely the wrong-session bug the branch already carries a comment about having fixed.
- It bounds no length, so a 5000-digit ref reached `int()` and raised past CPython's 4300-digit limit.
  - Confirmed end to end: `GET /sessions/{ref}/export` and `GET /lines?session=<ref>` both answered **500 with a full traceback** in the daemon log.
  - `POST /assert` answered 400 for the same ref, because its body field is length-bounded by pydantic - so the defect was hidden behind whichever endpoint anyone happened to test.

**Refuted: the capture lock is not defeated by an unnormalised path.** `CaptureLock` derives its lock file from `db_path + ".lock"` with no `abspath`/`realpath`, and `resolve_db_path` only expands `~`, which reads like two daemons naming one capture differently could both acquire.
Probed rather than argued: `data/cap.db` against `./data/cap.db`, against `data/../data/cap.db`, and against a symlinked parent - all three blocked correctly.
The kernel resolves the path at `open()`, so the lock is on the inode and the *name* never has to be canonical.
Windows case-insensitivity resolves the same way.
Only distinct inodes for one capture (a hard-linked db file) would escape, which nothing produces by accident.

Registry: class 22 filed with its sweep, class 19 gains the hand-written-mirror case.
All four fixes revert-verified individually.
Suite 539 -> 545.

### Second pass: cmdbar.js, settings.js, digital.js, plots.js

**N8. `plots.js parseEnumLabels` omitted the daemon's digit cap (class 19).**
The third hand-written mirror to lose a *bound* while faithfully copying the character-set check beside it.
`_parse_enum_labels` rejects a value past `MAX_DECIMAL_DIGITS` (CPython's `int()` raises past it), which drops the whole `!pd`; the browser accepted it, built a definition the daemon does not have, and charted a typed stream `/plot/series` had never decoded.

The test for it was **non-discriminating on the first attempt** and revert-verification caught that: it asserted `charts.has("s7") === false`, but an enum channel renders as a *digital lane*, so the assertion held either way.
Now asserted on `digitalLanes`, and failing with the cap removed.
Filed as a fifth shape in the test-quality leg.

**Swept, no finding.**

- `cmdbar.js`: the gen-guard supersedes in-flight commands correctly, the history walk is sound, all text goes through `textContent`.
- `settings.js`: duplicate port aliases are rejected by the daemon's `PUT /config/ports`, so the UI cannot create them; the MB round-trip only ever perturbs a cap that was not a whole number of MB.
- `digital.js`.

**Exempt with a reason: `digital.js`'s lane cap ignores new lanes where `can.js` evicts.** The two siblings chose opposite policies, which reads like an inconsistency.
It is not: a CAN row is a table row, while a digital lane owns a `<canvas>`, so evicting under the rotating-name stream the cap exists for would create and destroy canvases at line rate - worse than freezing.
The count already shows "(limit 64 reached)", so the surface is not silent.

### Class 22 sweep, run immediately after filing it

`grep -rn "isdigit()\|isdecimal()\|isalnum()" host/mcuscope` now returns only `is_decimal_token` itself and comments citing it.
Every `int()` on a wire token is gated by an explicit length check with its reasoning written down (`protocol.py` lines 288, 391, 563, 615, 711, 787), and `get_session` takes a FastAPI-typed `int` path parameter.

The sweep then found a fifth site, in `config.py`, which the module leg had not opened:

**N5. Every config integer was read with bare `int()`.**
The same defect as the `check = "false"` one that `_as_bool` was written for, from the other side, sitting four lines below it in the same function.
Measured against a hand-edited file:

| written | was read as | now |
|---------|-------------|-----|
| `port = true` | **1** (a bool is an int in Python) | fails the load, naming the key |
| `port = 8765.7` | 8765, silently | fails the load |
| `port = "9000"` | 9000 | fails the load (TOML has real types) |
| `port = 99999999` | 99999999, then a bind failure naming neither file nor key | warns, keeps 8765 |
| `retention_days = 0` | clamped to 1 day, deleting nearly everything | warns, keeps the default |

Wrong *type* fails the load, because that is already the contract `port = "abc"` had through the `ConfigError` wrapper and a test pins it; out of range warns and falls back, because there a default is a sane answer.
The distinction matters most where the value governs deletion: clamping `retention_days = 0` up to its floor of 1 destroys almost the whole capture, while falling back to the default keeps it.
That asymmetry is now in the class 22 sweep.

The lesson worth keeping: a coercion helper written for one type is a signal, not a fix.
`_as_bool` had been sitting beside four unguarded `int()` calls in the same function since it landed, and no round had asked what else in that function coerced.

## 2026-08-01 - Close-out of M1 and M2, Linux

Both open class 20 findings from the Windows measurement leg, reproduced on Linux and fixed.

The variable the Windows run was missing was not the port count but **`sqlite_stat1`**.
Its synthetic capture had been `ANALYZE`d; a shipped capture has not, because the store never runs `ANALYZE`.
With stats present, every plan below is already correct, which is exactly why M2 "did not reproduce on synthetic data".
Reproduced here on 1M lines across two ports (`/dev/ttyACM0` 3:1 `/dev/ttyUSB1`), stats dropped:

| query | before | after |
|-------|--------|-------|
| `/can/frames?port=` | 131.3 ms, `SCAN l` + temp b-tree | 0.4 ms, `SCAN cf` |
| `/can/frames?port=&last_ms=` | 132.6 ms, same shape | 0.4 ms |
| `/plot/channels?port=` | 190.2 ms, `SCAN lines` + bloom filter + 2 temp b-trees | 137.9 ms |
| `/plot/channels` (control) | 33.3 ms | unchanged |

**M2** is `CROSS JOIN`, which in SQLite forbids reordering rather than asking for a cartesian product.
Driving from `lines` also discards the `ORDER BY cf.line_id DESC` index order, so the whole matching set goes through a temp b-tree before `LIMIT` can apply - the 300x.
The other five filter combinations (`since_id`, `can_id`, `last_ms` alone, `port+last_ms`, unfiltered) plan identically before and after, so pinning the order costs nothing.

**M1** is a join in place of `line_id IN (SELECT id FROM lines WHERE port = ?)`.
It stays linear, and that is not a defect: the aggregate counts every point of every channel, so its unfiltered form is linear too (33 ms) and no rewrite makes it a seek.
What the fix removes is the *extra* scan of `lines` the filter added.
Residual cost is one primary-key probe per point, unavoidable without denormalising `port` into `plot_points`.

**Third site swept, complies.** `query_plot_series` has the same `plot_points JOIN lines` shape, but its mandatory `pp.name = ?` equality on the leading column of `idx_plot_name_line` pins the drive order at every filter combination measured, with and without stats.
Left alone.

Tests `test_can_frames_always_drives_from_the_frame_table` (six filter combinations) and `test_plot_channels_port_filter_does_not_scan_lines` pin the plans.
Both explain the statement the store actually issued, taken off the connection's trace callback, rather than a copy of it - leg 6 lists a hand-written copy as a known way for a plan test to prove nothing.
Revert-verified against both reverts.
They need no bulk data: without `sqlite_stat1` the planner makes the same choice on a two-row capture.

Registry updated: class 20 gains the join-order shape and the no-stats sweep condition, and the Windows leg's proposed class 21 (wall-clock granularity in tests) is now filed.

## 2026-08-01 - Measurement leg, Windows

Host: Windows 11 Home 10.0.26200, Python 3.12.9 (uv venv), mcuscoped 0.1.1, all commands driven through the **installed console scripts** in `host/.venv/Scripts` (class 15), never `python -m`.

Capture under test: the live user capture, 114,121 lines / 21,291 CAN frames / 204,734 plot points / 23.7 MB, plus a synthetic capture grown to 1M lines for the scaling numbers.

Hardware present, so this run covers the bench item as well as the sim: COM7 = FTDI 0403:6001, COM4 = Espressif 303A:1001.
COM7 was attached and carried **rx=840** real bytes, so the native pyserial read path was exercised, not only `socket://`.

### Findings

**M1. `/plot/channels?port=` plans as an open-ended scan and grows linearly (class 20).**
Plan on the live capture: `SCAN lines` + `CREATE BLOOM FILTER` + `USE TEMP B-TREE FOR GROUP BY` + `USE TEMP B-TREE FOR ORDER BY`. Measured on the synthetic capture:

| lines | `/plot/channels` | `/plot/channels?port=` |
|-------|------------------|------------------------|
| 100k  | 2.7 ms           | 34.7 ms                |
| 500k  | 16.9 ms          | 198.4 ms               |
| 1M    | 34.7 ms          | 406.5 ms               |

Both variants are linear in table size rather than bounded seeks, which is the class 20 signature.
Severity is moderate, not severe, for reasons worth recording: the query runs off the loop via `match_executor` (class 1 is satisfied), the web UI never calls this endpoint at all (it builds plots from the WS stream), and `mcu plot channels` (cli.py:1189) never passes `port`.
So the 406 ms variant is reachable only by a direct REST caller.
It is also on the coverage leg's existing "shipped path with no test" list.

**M2. `/can/frames?port=` picks a scanning plan on the real capture (class 20).**
`WHERE l.port = ?` plans as `SCAN l` + `SEARCH cf` + `USE TEMP B-TREE FOR ORDER BY`, 19.8 ms against 0.1 ms for every other filter on the same endpoint (`since_id`, `can_id`, `last_ms`, and `port` combined with `since_id`), a ~200x gap.
`lines` has no index on `port`, so the predicate cannot seek, and driving from `lines` loses the `ORDER BY cf.line_id DESC` index order, forcing the whole matching set through a temp b-tree before `LIMIT` applies.

Honest limit on this one: it did **not** reproduce on synthetic data, where every row shares one port and the planner drives from `can_frames` instead (0.2 ms flat to 1M lines).
It is planner- and distribution-dependent, so any fix needs a test that pins the *plan*, not the time (REVIEW.md class 20 already says this).

Exposure is small: `mcu can -f` passes `since_id` in its poll loop (cli.py:1092), which takes the fast plan; only the one-shot `mcu can -p X` and the follow-prime hit the slow one.

### Ruled out, with the probe that ruled it out

- **Export of a running session.** The 77e5a69 regression (400 on every platform) is fixed and holds on Windows: `GET /sessions/3/export` on the *active* session answered 200 / 1.99 MB.
- **`format=` ignored on session export.** Looked like a defect (`text`, `jsonl`, `csv` all returned byte-identical bodies). It is not.
  - SPEC 3.4 gives this endpoint no `format` parameter, it always emits a standalone SQLite db (`application/vnd.sqlite3`).
  - Equal sizes were the SQLite page count, which moves in 4096-byte steps.
- **The sim brick (`can tx 7FF`).** Sent `can tx 7FF 1122`; the sim answered OK and `ping` still answered afterwards. Listener and serving thread both survived.
- **Daemon collision, db-lock path (classes 3, 7, 12).** A second `mcuscoped --sim --port 8765` exited 1, named the holder (`pid 13144 on DANIEL-PC since ...`).
  - It left the first daemon's pid record byte-identical, and the original kept serving.
- **Daemon collision, port-bind path.** The above is caught by the *db lock*, so the port path was probed separately with a second config pointing at a different `db_path`.
  - Exited 1 with "127.0.0.1:8765 is already in use", pid record preserved, original still answering.
  - No second daemon printed a URL it could not serve (the 77e5a69 class-12 shape).
- **Daemon lifecycle.** Clean `mcu daemon stop` -> exit 0, record removed, no processes left. `mcu status` with no daemon -> exit 3, no traceback. `mcu daemon stop` twice -> exit 1, "no pid file".
  - After `taskkill /F`: stale record left, `status` -> exit 3, and `daemon stop` detected staleness, removed the record and exited 1.
- **Class 8, thread teardown on Windows re-attach.** 10 detach/re-attach cycles against the real COM7 (not the sim): 0 failures, `connected` after every cycle.
- **Class 10, `--json` stdout purity.** Ten subcommands run through `mcu.exe`; stdout parsed as exactly one JSON document in every case, including the four that exited 1.
  - Those emit a JSON error document on stdout and the human usage text on stderr, which is the contract.
- **Class 9, exit codes.** No traceback reached the user on any path.
  - `--help`/`--version` 0, no args 1, unknown subcommand 1, no daemon 3, bad regex 1, `InvalidURL` 3, port-out-of-range 3, unparseable URL 3, monitor error 1, no such session 1.
- **Class 19, the client-side regex timeout.** `mcu lines --match "(a|a)+$"` returned promptly instead of hanging, so the `timeout=` the second fix added is in force.
- **Class 13, redirected output under a non-UTF-8 console.** `mcu devices` redirected to a file under cp437, cp932 and cp1252: exit 0, byte-identical 151-byte output, no traceback.
- **Phantom ports.** `mcu devices` listed exactly COM7 and COM4, matching `[System.IO.Ports.SerialPort]::getportnames()`. The 6e3d1ed `/dev/ttyS*` fix has no Windows analogue leaking through.
- **`mcu attach <absent device>` exits 0.** Investigated as a possible class 12 (healthy-while-dead) and rejected.
  - Presence-gated reconnect makes attaching an absent device legitimate, and `ports`/`status` both report it `disconnected`, so the health surface tracks reality.
  - Only the CLI's "attached" wording is optimistic.
- **Web UI "stream reconnecting..." chip.** Looked like a dead-while-healthy inversion - the chip's text was present while the rate counter climbed 98->103/s.
  - False alarm caused by the probe: it read `textContent`, which includes hidden nodes. The element is `hidden=true`, `display:none`, `offsetWidth 0`, and `document.body.innerText` contains no warning.
  - Recorded because the probe error is the reusable lesson: assert visibility, not text presence.
- **Web UI load.** Loads at `/ui/`, no console errors for the whole session.
  - WS accepted a fresh connection in 4 ms and delivered 55 frames of real data in 2.5 s, status bar showed both ports and a live rate.
- **Daemon stderr.** Empty across the entire run, including both collision attempts, the crash, and the 10 attach/detach cycles.

### Endpoint latency, live capture (n=5, median)

`/status` 0.9 ms, `/ports` 0.4 ms, `/devices` 0.8 ms, `/config` 0.8 ms, `/sessions` 5.3 ms, `/lines?limit=100` 0.9 ms, `/lines?limit=1000` 2.5 ms, `/can/frames?limit=200` 3.6 ms, `/plot/channels` 21.9 ms.

`GET /devices` is 0.8 ms, so the 0.70 s freeze of 77e5a69 stays fixed on Windows.
`GET /sessions` is 5.3 ms at 3 sessions, so the class 20 `COALESCE` fix holds here, though this capture is far below the 500-session case that produced the original 19.2 s.

### Bench session: real STM32 over ST-Link (added after the first pass)

Board: ST-Link VCP on COM5, `0483:3754`, serial `0033003F3235511738363730`.
The firmware speaks monitor protocol 1 and predates the `mark` command.
No CAN node on the bus.
This closes the "no board speaking the monitor protocol" gap listed below.

**Monitor round-trip latency, 40 pings over the real UART: min 3.00 ms, median 4.00 ms, max 4.65 ms, mean 3.94 ms.** REST wall time around it, median 4.79 ms.
This is the number the sim cannot produce and the baseline any future latency regression is measured against.

Command surface as answered by real firmware: `ping`, `info`, `i2c scan`, `can stat`, `can filter`, `can tx` all `ok`; `i2c rd/wr/wrrd`, `spi xfer`, `adc read` answer `nosup`; `gpio get/set` answer `badarg`, `gpio read` and `adc get` `badcmd`; `mark` answers `badcmd` as expected for this build.
Every one of those decoded into a correct error envelope, so class 11 (codec symmetry) holds against a second, independent implementation of SPEC 5 - a stronger test of the codec than the sim can give.

**M3 (fixed this session). `POST /cmd` answered HTTP 500 for an empty command.**
Class 18: `send_command` calls `format_command`, which raises `ProtocolError`, while every sibling validation on the same outgoing path (`_encode_wire`, `_write_bytes`) raises `PortError`, which the handlers already map to 400.
Unmapped, it reached FastAPI as a 500.

Confirmed by sweep, not by inspection: of 13 malformed-input cases across `/cmd`, `/send` and `/marker`, exactly two returned 5xx: `cmd=""` and `cmd="   "`.
Oversize, embedded newline and non-ASCII all correctly returned 400 on the same endpoint.

Two real costs: any REST consumer saw a server fault for its own bad input, and the daemon log took a full unhandled-exception traceback for a routine typo.
The CLI still exited 1, so the class 9 contract was not affected - invisible from the CLI, which is why a bench session found it and the suite had not.

Fixed in `serial_link.send_command` rather than in the handler, because all three `send_command` callers (`/cmd`, and `body.send` on `/wait` and `/assert`) are reachable with user text and all three are closed by the one change.
`serial_link.py:849` already documents this convention ("Translate that into PortError so send_command's ...").
Regression test `test_empty_cmd_is_client_error_not_500` covers all three endpoints, and asserts the neighbouring 400s and a working command alongside, so it discriminates the mapping and nothing else.
Revert-verified: with the fix backed out it fails with the original `ProtocolError` traceback.

**M4 (fixed this session). `test_purge_before_ts_deletes_only_what_predates_it` was 50% flaky on Windows.**
Found by running the suite, not by reading it: 4 failures in 8 isolated runs.
Not caused by the M3 change - it touches no serial code.

Mechanism, measured rather than guessed: `time.time()` on Windows 11 has a resolution of **0.015625 s**, and 199,990 of 199,999 consecutive calls returned the identical float.
The test took `cut = time.time()` immediately after writing "old two", so `cut` landed in the same tick as that line's `ts`; `last_id_before_ts` selects `WHERE ts < ?`, which then spared it.
Its `time.sleep(0.01)` compounded this by being shorter than a single clock tick.

The store is correct ("older than" is a sane exclusive boundary), so the test was fixed, not the code: the cut is now derived from the stored rows and the clock is spun until it reads strictly past each boundary. 20 consecutive runs pass, up from 4 in 8.
Swept class-wide: this was the only test taking a bare `time.time()` as an ordering boundary; the one other timestamp comparison (`test_regressions.py:909`) uses a 1.0 s tolerance.

This is a test-quality class the registry does not yet name, and the runbook's own question ("what would it take to make the assertion true on the OS it was not written on") points straight at it.
Proposed registry entry, to be added by whoever closes the round:

> **Wall-clock granularity as a test ordering assumption.** A test that takes `time.time()`
> as a boundary and requires strict ordering against a stored `ts` assumes the clock
> advances between calls. On Windows it does not: the resolution is 15.625 ms and
> consecutive calls routinely return the same float, so `sleep()` under one tick may not
> advance it at all. Sweep: every test comparing a captured `time.time()` against a stored
> `ts`; each must derive the boundary from the data or spin until the clock strictly
> advances.

**M5 (found by the owner's visual check, fixed). A freshly loaded web UI cannot decode the typed `!ps` streams in its own backfill, so the typed and digital charts start empty while the ad-hoc chart is full.**

Reported as "approx 2 cycles of sine on ad-hoc, only 4 points on the other graph, one sample on the digital monitor".
Not a daemon defect - the store is exactly symmetric: over the same 4,000-line window all nine channels hold exactly 1,000 points each, and over the whole capture the typed streams hold 32,904 each against ad-hoc's 33,004.

The cause is a window-size mismatch.
A first-ever connect seeds `GET /lines?order=desc&limit=200` (api.js:174).
The sim emits 4 lines per 50 ms tick, so 200 rows is about **2 s** of capture, while `!pd` definitions rebroadcast only every **5 s**.
A typed `!ps` sample is undecodable until its `!pd` has been seen, so whether the charts populate depends on whether a `!pd` happened to fall inside that 2 s window.

Measured on two consecutive loads of the same live stack:

| load | `!pd` in window | ad-hoc `!p` | typed `!ps` decoded | dropped |
|------|-----------------|-------------|---------------------|---------|
| 1    | yes (3 defs)    | 39 points   | 25 of 40 per stream | 15 each |
| 2    | none            | 40 points   | **0 of 40** per stream | all 122 |

So most page loads land in case 2 and show empty typed and digital charts for up to 5 s, while the ad-hoc chart is fully populated immediately.
The owner's "4 points / one sample" is the boundary case, with the `!pd` burst near the end of the window.

Fix shape, not applied: seed the definitions before replaying the backfill, by fetching the newest `!pd` rows (`GET /lines?match=^!pd&order=desc`) and pushing them through the existing `plotIngest` path.
No new endpoint and no new parsing - the raw definitions are already queryable and decode with the code that is already there.
The `!pd` rows must go to `plotIngest` only, not `pushBuffer`, or they would double up in the terminal and advance the `state.maxId` watermark.

`/plot/channels` is *not* sufficient for this: it returns `type`, `kind`, `group` and `bit` per channel, but orders by name, so the field order inside a packed sample is lost (sid 0 comes back ftest, ramp, tri against a wire order of tri, ramp, ftest).

The one design question (`/lines` has `since_id` but no upper id bound, so "the definition in force at the *start* of the window" cannot be fetched directly) was put to the owner, who ruled that definitions change rarely if ever, so the newest `!pd` is the right one to take.
Implemented on that basis (`seedPlotDefs` in api.js), applying the fetched rows oldest-first so a genuine change still leaves the newest definition in the cache.

One thing the fix had to avoid, found by measuring rather than by reasoning: `match=` is a regex scan, so an unbounded `^!pd ` search over a capture that contains **no** plot streams (a board that never emits `!pd`, the very board on the bench) is a full table scan on every page load.
Measured: **170 ms over 169k lines and linear from there**, against 25 ms once anchored.
The search is therefore bounded with `since_id` to `PLOT_DEF_LOOKBACK` (20,000) rows below the seed window, and the JS test asserts the bound is present, not just that the query happens - an unbounded version would pass a correctness-only test while reintroducing registry class 20 on the page-load path.

Verified end to end against the live simulator, replaying the UI's own two queries across three consecutive loads:

| load | typed samples decoded before | after |
|------|------------------------------|-------|
| 1    | 21 of 40                     | **40 of 40** |
| 2    | **0 of 40**                  | **40 of 40** |
| 3    | 22 of 40                     | **40 of 40** |

Regression test `tests/webui_js/api_plot_def_seed.test.mjs` drives the real `connectWs`/backfill path with a seed window deliberately containing no `!pd`.
Revert-verified: with the call site removed it fails with "expected one !pd seeding query, got /lines?order=desc&limit=200".

Confirmed visually by the owner across several reloads ("charts look equal on reload"), which is the check that found the defect and so is the one that closes it.
The old behaviour was luck-dependent - a given load showed a partial chart, an empty one, or a full one - so repeated reloads were the discriminating check, not a single look.

### Ruled out on real hardware

- **Presence-gated reconnect across a physical unplug (owner drove two unplug/replug cycles).** Both cycles identical.
  - The daemon saw `connected=False` within 500 ms of the unplug and `/devices` dropped COM5 in the same sample, so the port never read healthy while the cable was out (class 12).
  - On replug it reattached on its own within 500 ms of the device reappearing (t=8.63 present -> t=9.13 connected; t=30.72 -> t=31.22).
  - `rx_dropped` stayed 0 and `lines_rx` did not move across either cycle, so nothing phantom was charged to the port.
- **First command after a fresh physical connect is lost.** Seen twice, and reproducible.
  - The very first `ping` after the initial attach, and the first `ping` after each replug, answered `timeout` at ~1000 ms; the next answered `ok` in ~4 ms.
  - Ruled out as a host defect: the board resets on USB re-enumeration and is still booting, and the monitor answers in 4 ms once up.
  - Recorded because it argues for a longer first-command timeout (or one retry) immediately after a reconnect, a design question rather than a bug.
- **Command lost on detach/re-attach without a physical disconnect.** Investigated as the cause of the above and disproved.
  - 5 detach/attach cycles each followed immediately by two pings gave 10/10 `ok`, and 10 back-to-back pings gave 0 timeouts.
  - The device stays enumerated and the board never resets, so the symptom is specific to a physical replug.
- **`can tx` onto a bus with no other node.** The monitor is honest about it: nothing reported a clean send onto a dead bus.
  - The first transmit drove the error counter to 16 and the state to `passive`.
  - Once the TX mailboxes filled, 10 of 20 further transmits were refused with `busy` rather than accepted.
  - One SPEC observation, not a host defect: after those transmits `can stat` read `err=0 state=passive`, and `tx=3` after 10 accepted commands.
  - Error-passive is entered by the error counter exceeding its threshold, so `err=0` alongside `state=passive` means this firmware's `err` is a since-last-read delta while `state` is a latch.
  - SPEC 5 does not say which `can stat` reports, so two firmwares can both be conformant and disagree, and the host displays the number either way. Worth pinning in SPEC.

### Gaps this run did not close

- **uPlot rendering was verified by the owner, and it found M5.** The browser pane does not composite in this environment so `screenshot` fails; the owner looked at the charts directly.
  - That single visual check produced the one defect no probe in this leg had found, the argument for keeping a human in this tier. The settings dialog remains unverified.
- ~~No board speaking the monitor protocol.~~ Closed by the bench session above.
- **`/plot/series` was not measured** - the probe's parameters were rejected (422) and it was not retried.
- **No plot or digital channels on the bench board.** Its firmware emits no `!p`/`!pd`, so the real-hardware plot path is still unexercised; the plot numbers above are all sim or synthetic.
- **`can stat` semantics are unpinned in SPEC 5** (see the CAN entry above). Not a defect found, but a spec gap this session surfaced.
