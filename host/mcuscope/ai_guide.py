"""The text of `mcu ai-guide`: a start page and one page per topic.

Whoever reads it is an AI agent whose tool output is cut somewhere around 30 KB, so each page
stays under PAGE_MAX and says which other page has the rest. `mcu ai-guide all` prints them
all. SPEC section 6 describes it, and test_cli_contract.py holds it to the command tree.
"""

from __future__ import annotations

PAGE_MAX = 9000      # characters; test_ai_guide.py

START = """\
mcu: hardware debug bridge CLI. The mcuscoped daemon owns the serial link to a board and
logs every line to SQLite; `mcu` asks it over 127.0.0.1. Nothing is lost between commands:
look back in the capture instead of trying to catch a line live.

START
  mcu status                      exit 3: no daemon, run `mcu daemon start`
  mcu ports                       which boards are attached, and are they connected
  mcu session list                named runs already in the capture; the daemon's own
                                  "auto-..." session covers what no run was named for
  mcu lines --no-data             the newest 100 lines without plot and CAN data
  mcu plot channels               what the hidden lines carry: one row per plotted value
  mcu can ids                     and one row per CAN id
  mcu cmd ping                    answers "monitor 1 NAME" when the firmware has the monitor;
                                  a timeout there means a plain console: read `console`

TOPICS: `mcu ai-guide TOPIC` prints one (several names work too). Read the one for your job.
  flash     did new firmware boot, and does it stay up
  crash     a board that restarts or hangs now and then: what comes before it
  console   a shell, a bootloader or any firmware without the monitor: send, prompts, break
  cmd       send monitor commands and wait for the effect; I2C, SPI, GPIO, ADC, CAN transmit
  read      lines, tail, log export: windows, filters, paging, decoded plot samples
  can       CAN frames: ids, periods, the longest gap, CSV and candump files
  plot      plotted values: export as numbers, the !p/!pd/!ps wire format, PlotJuggler
  assert    a pass/fail verdict on an exit code, and check scripts for CI
  session   name a run, compare two runs, archive one, delete capture
  health    what status and ports say, attach and release, a port that will not connect
  daemon    start, stop, config, remote use, the REST API for timing-critical work
  all       every page (about 50 KB; many tools cut that off)

RULES THAT SAVE A WRONG ANSWER
  - Exit codes: 0 success / match, 1 error (bus ERR, bad usage, a FAILED verdict, a daemon
    that stopped answering), 2 a timeout the board or the wait reported, 3 daemon
    unreachable. A pipe hides them: `mcu ... | head` exits with head's code.
  - Several boards attached: every write needs `-p ALIAS`; reads without -p span all of them.
  - `lines` stops at the newest 100 rows (with --since-id N at the oldest 100 after N): "results
    truncated" on stderr means you have not seen the whole window. Raise --limit, or use
    `mcu log export` (every row).
  - Patterns read the line as it came over the wire, never what --decode prints: a plotted
    state is a hex number there, so --forbid "state=FAULT" can never match (see `assert`).
  - `wait` sees only lines that arrive after it starts. For something that may have happened
    already give it --since-id N, with N from `mcu mark "text"` ("marker N") made before.
  - `wait` and `assert` judge only what the board sent, not your own command's row.
  - A prompt with no line ending ("=> ", "login: ") is not a line yet: no read shows it and no
    pattern matches it. `mcu ports` does ("N bytes received with no line ending: ...").
  - A line of the plot and CAN data (!ps, !p, !pd, !can) is on --chan event with the rest of
    the events; --no-data is what leaves them out.
  - `resets=` in status counts only boards that send ticks (!p, !ps, !can, !m @tick). For the
    others look for the boot banner.
  - Use --json for an answer you branch on (status, ports, cmd, wait, assert); read log lines
    as text, which is a third of the size.

OPTIONS OF EVERY COMMAND (any position; before `--`)
  --json            one JSON object per command; tail, log export and can dump print JSONL
                    (one object per row, -f or not), a fatal error as the last line
  -p, --port ALIAS  choose a port. An unknown or empty one is refused (exit 1)
  --url URL, --token TOKEN    another daemon (see `daemon`)
  --version         client version and interpreter (honours --json)
  A --json error is {"error", "kind", "exit_code"}; "kind" says what to do next:
    ambiguous_port (add -p), no_such_port (see mcu ports), port_disconnected (wait for
    the reconnect), no_such_session (see mcu session list), bad_regex (fix --match or the
    pattern), usage (fix the command line; also an interrupt, "interrupted" or
    "aborted"), unreachable (exit 3: start the daemon),
    daemon_error (the daemon failed or refused; read "error"), also for a port that is busy
    or failed a write: the command line is right
  Every command has --help with all its options.
"""

FLASH = """\
FLASH: did the new firmware boot, and stay up?
  The patterns ("app: ready", PANIC) and the alias board are examples: use your firmware's
  own. With several boards attached add -p ALIAS.

  If the flasher uses this same UART, flash between these two; what the board prints
  meanwhile is not captured, so it needs one more reset afterwards:
       mcu release board
       mcu reconnect board
  Mark just before what boots the new firmware: that extra reset, or else the flash itself.
       mcu mark "flashing"
  prints "marker N". Reset or flash (check the flasher's own exit code), then:
       mcu wait --since-id N --match "app: ready" --timeout 10000 --json
  Exit 0: it booted, however fast; note the "id" in "line" as L. Best match a text only the
  new build prints, such as its version: the old firmware's lines after N count too.
  Exit 2: the line was not seen; go to the last command. (A board whose own USB is the
  serial port drops it at reset, so its first lines can be lost: try `mcu cmd ping`, and
  add --expect-reset to an assert from N.)
  After exit 0 watch for 5 s more:
       mcu assert --since-id N --forbid "PANIC|HardFault" --timeout 5000
       mcu assert --since-id L --forbid "app: ready" --allow-empty
       mcu cmd ping
  All exit 0: no fault since N, no second boot since L, and the board still answers. Without
  the monitor firmware ping times out (exit 2) on a healthy board too: check instead that
  new lines still arrive. On any failure read what the board said:
       mcu lines --since-id N --no-data --limit 500

A WATCHDOG LOOP PASSES A QUICK CHECK
  Firmware that stops feeding its watchdog can print "ready", answer ping and restart 15 s
  later, again and again. Watch longer than the slowest watchdog (raise --timeout), then
  count the boots:
       mcu lines --since-id N --match "boot|rst=|ready"
  The banner's reset cause tells them apart (names vary): power on, pin or software reset is
  you; IWDG, WWDG, watchdog or BOR (brown-out) is not.

IT WAS FLASHED BEFORE YOU CAME
  The capture ran all the while, so the boots are in it. Search it (no mark needed):
       mcu lines --match "boot|rst=|ready" --limit 500
  and use the id of the new version's first line as N above ("id" in --json).
"""

CRASH = """\
CRASH: it restarts, faults or hangs now and then. What comes before it?
  The patterns, names (state, vbus) and times here are examples: use your firmware's own.
  With several boards attached add -p ALIAS.

  If it has already happened while the daemon ran, it is in the capture: leave --session out
  below. Otherwise name a run and let it crash a few times:
       mcu session start soak
       mcu session stop soak
  Every reset or fault (">") with the 10 lines on both sides:
       mcu lines --session soak --match "target reset|PANIC|HardFault" -C 10 --no-data
  "target reset" is the daemon's own row, written when the board's tick goes back; firmware
  that sends no ticks (!p, !ps, !can, !m @tick) gets none, so add its boot banner to the
  pattern. The banner often names the reset cause (rst=BOR: the supply sagged; IWDG: the
  watchdog).
  --no-data hides the CAN frames, and one of them may be the trigger. Look for an id whose n=
  is close to the number of crashes, then see when it came:
       mcu can ids --session soak
       mcu can dump --session soak --id 301
  What the plotted values did just before one of them, with its time in --from and --to
  (today's; for another day 2026-09-01T14:02:10):
       mcu lines --session soak --from 14:02:10 --to 14:02:20 --no-data --names state --names vbus --changes --deadband vbus=1 --limit 5000
  Name few channels: every number named without a --deadband prints at nearly every sample.

  One crash shows a candidate, not a cause: look for what precedes every reset and is absent
  elsewhere. Check the opposite too: when did the suspect happen without a crash?

PROVE A FIX
  Soak again; all three must hold:
       mcu assert --session soak --forbid "PANIC|HardFault"
       mcu assert --session soak --chan sys --forbid "target reset" --allow-empty
       mcu cmd ping
  The first fails a fault, a board that said nothing, or one whose port disconnected (its own
  USB does at every reset). The second passes any board that sends no ticks: forbid its boot
  banner in the first instead. Neither sees a board that hung after its last line; ping does.
"""  # noqa: E501

CONSOLE = """\
CONSOLE: a Linux shell, a bootloader, or any firmware without the monitor
  Use `mcu send`, never `mcu cmd`: cmd puts ">SEQ " in front of the text, which a shell takes
  as input. Attach such a port with --no-identify, or the ping sent on connect is typed too.

  mcu send "boot 0"               write one raw line, no seq, no response wait; --json
                                  "line_id" is the stored tx row: pass it as --since-id to
                                  read the answer
  --eol none|lf|crlf              line ending for this send (also on cmd, wait and assert);
                                  the port's own setting applies when omitted. `--eol none`
                                  appends nothing: mcu send --eol none $'\\x03'  is Ctrl-C (bash);
                                  PowerShell: mcu send --eol none ([char]3)

WHAT DOES THE PROMPT SAY?
  A prompt has no line ending, so it is not in the capture yet: `lines` does not show it and
  `wait` cannot match it. This does ("N bytes received with no line ending: login:"):
       mcu ports
  The next thing you send ends that line, so the prompt comes out in front of your echoed
  text ("=> printenv").

SEND A LINE AND READ ITS OUTPUT, without guessing a delay
  Wait for a line of the answer:
       mcu wait --raw --send "printenv bootdelay" --match "^bootdelay=" --timeout 3000
  For a shell command whose last line you don't know, add one you do. expr prints a number
  that is not in the echoed command, so only the end of the output matches:
       mcu mark "ls"
       mcu wait --raw --send "ls /etc; expr 6000 + 1" --match "^6001" --timeout 10000
       mcu lines --since-id N --limit 500
  with N from the mark. After a timeout read those lines too: a command that is not there
  answers with an error your pattern did not expect. A password goes to the capture as you send it.

STOP A BOOTLOADER'S COUNTDOWN
  The countdown and the prompt are lines without an ending, so a wait for "Hit any key" comes
  too late. Send empty lines all through the reset instead; each one ends the prompt before
  it, which makes "=> " a line that can match:
       mcu wait --send "" --repeat-ms 50 --match "=>" --timeout 30000
  Reset or power the board while that runs: start it in the background first, or reboot from
  the shell with `mcu send reboot` and run it at once (empty lines do a shell no harm). The
  empty line must keep its line ending: with --eol none the prompt never becomes a line and
  the wait times out though the countdown was stopped. The capture has one row for all the
  repeats, not one each. Writes to a port that is not
  connected are counted, not fatal. --repeat-ms resends until the match (implies --raw).
  Exit 0: you are at the prompt. A new setting is proved by a fresh boot, not by the save.

BREAK AND SYSRQ (a real serial port only: a socket:// port cannot send a break)
  mcu break --ms 250              serial break (line held low), 1..2000 ms
  mcu sysrq b                     break, then one ASCII character with no terminator: Linux
                                  magic SysRq (b reboot, t tasks, w blocked tasks). Needs
                                  the target's kernel sysrq enabled and its console on
                                  this UART; one character only
  To a port with the monitor, follow either, or `--eol none`, with `mcu send ""` (a bare line
  end), or the next `cmd` starts with that byte and times out.

  The monitor ignores a `send` line: use `cmd` there. mark and send take a text starting with
  '-' as it is (mcu mark "-pwm duty 50"), except one that reads as a global option (--json,
  --version, --help, -pNAME); there, and elsewhere, put `--` before an argument that starts
  with '-'.
"""

CMD = """\
CMD: send monitor commands and wait for the effect
  mcu cmd "i2c rd 48 2"           send a monitor command, print its data ("ok" when it has
                                  none); ERR -> stderr, exit 1; no response -> exit 2
                                  ("timeout: no response to ... within N ms", then what the
                                  port did: sent nothing (power, wiring), sent bytes with no
                                  line ending (baud rate, or a prompt), or sent lines but has
                                  not answered as a monitor since the daemon started (none in
                                  the firmware: see `console`; or it hangs). --json: rx_lines,
                                  rx_bytes, ever_answered; "line_id" is the reply's row, the
                                  command's own is a few rows earlier on --chan cmd)
  mcu cmd ... --timeout 500 --retry-ms 500   --timeout: response wait in ms; --retry-ms
                                  keeps retrying `ERR 6 busy` for that long

WHICH COMMANDS DOES THE BOARD HAVE?
  The standard monitor cannot list them: `cmd help` is ERR 1 badcmd. The monitor's own are
       ping   info   can tx|filter|stat   i2c scan|wr|rd|wrrd   spi xfer   gpio set|get
       adc read
  and a board may lack any bus (ERR 7 nosup, or ERR 1 badcmd from another implementation).
  info gives up= in ms, can= the number of CAN buses, then the firmware's own tokens. A
  project adds its own ("charge start", "reboot"): look for monitor_register in its source. A
  known name with bad arguments answers ERR 2 badarg, sometimes with the usage, which tells
  it from an unknown one. Try that only with a name that is harmless to run.

SEND, THEN WAIT FOR THE EFFECT
  mcu wait --send "can tx 300 AABB" --match "301 AABB"   send then wait for the reply
                                  (an ERR or unanswered send: "send_failed", exit 1)
  mcu wait --send "reboot" --match "app: ready" --timeout 10000    until the board is back
                                  (both are examples: match a line your board prints)
  mcu wait --match "^!can" --timeout 2000        block until a line matches; exit 2 on
                                  timeout (the message names the pattern, how long it
                                  waited, after --send how many sends went out, and a
                                  watched port that is not connected);
                                  exit 3 if the daemon stops during the wait; a daemon at
                                  its subscriber cap ("too many subscribers") is exit 1:
                                  it is running, so retry rather than restart it. A daemon
                                  that accepts the wait but never answers is exit 1, not 2
  mcu wait --since-id N --match "boot ok" --timeout 10000   look through the lines stored
                                  after line N first, then wait: `mcu mark "flashing"`
                                  before a flash or reset prints N (--json "line_id").
                                  Refused with --send, and when N is above the newest line.
                                  "trimmed": true (a stderr warning): the lines after N
                                  are gone, so a timeout proves nothing
  mcu wait --send "start" --match "state=RUN" --fresh-ms 2000   not a line that was there anyway:
                                  if one matched in the 2 s before, the status is "stale",
                                  exit 1. Use it when the board repeats the line; N must
                                  be longer than its period. Also on assert, per --expect
  --raw                           with wait/assert --send: write the line verbatim instead
                                  of as a monitor command (no seq, no response matching);
                                  refused without --send, as --eol is
  - A wait timeout (exit 2) whose "dropped" is non-zero (stderr warns "lines were shed, lost
    or not stored in time") may have missed its match: retry rather than trust the timeout.
  - A --send the monitor refuses (ERR) or never answers ends `wait` at once: status
    "send_failed", exit 1, cmd_result says which (ERR on stderr). On `assert` it is a
    FAILED verdict, and its --forbid lines print "not judged": nothing was.
  - A port that drops before the answer, as at a reboot, is cmd_result "disconnected": the
    command went out. `wait` ends with "send_failed"; `assert` goes on and judges the window.
  - --chan cmd, marker or sys makes wait and assert look at those rows instead.
  - While another program holds a write lock on the capture, sends are refused ("nothing was
    sent", exit 1), and so are `mark` and `session`: retry when it is released.
    "not_recorded" in an answer (a stderr warning) is the opposite: the board got the line,
    only its row is missing. Do not send it again.

BUSES (each wraps `cmd`)
  mcu i2c scan                    7-bit addresses in hex, as in all of these
  mcu i2c rd 48 2 --reg 00        write the register number, then read 2 bytes (wrrd), at
                                  most 64 a call; the bytes come as one hex string
  mcu i2c wr 50 04 0000           plain bytes: the first is the register or EEPROM address,
                                  here 04, then the data. An EEPROM wraps at its page end and
                                  answers nack for a few ms while it writes: read it back
  mcu spi xfer imu 00FF / mcu gpio set led 1 / mcu gpio get led / mcu adc read vbat
                                  imu, led and vbat are the firmware's own names
  mcu can tx 1A3 DEADBEEF [--ext] [--bus 2] [--retry-ms 500]
  mcu can tx 1A3 --rtr 4          a remote frame asking for 4 bytes; takes no DATA
  mcu can stat / mcu can filter all           both take --bus N
  DATA is hex, together or spaced (AABB or AA BB), two digits a byte: `1 2` is refused.
  Numbers are ASCII decimal: other scripts' digits, `_` and `+` are refused (exit 1).
  `cmd` and `--send` take the monitor's own grammar, not this sugar: a CAN frame is
  `can tx ID DATA [x][r]` (x = extended id, r = RTR), on bus 2 `can2 tx ...`. `--ext` is
  sugar only: `mcu can tx C0103 B400 --ext` sends `can tx C0103 B400 x`.

THE USUAL LOOP
  1. mcu ports --json                         (which boards, and are they connected?)
  2. mcu -p board cmd "..." --json            (act; check "status": ok|err|timeout)
  3. mcu -p board wait --send "..." --match "..." --json   (send-and-wait for the effect;
                                              "status": match|timeout|send_failed)
  4. mcu -p board lines --last-ms N --no-data (inspect what happened, as text)
  5. mcu -p board assert --last-ms N --expect ... --forbid ...   (pass/fail on an exit code)
"""

READ = """\
READ: query the capture (lines, tail, log export)
A NOISY BOARD: read it without the plot and CAN lines
       mcu lines --no-data
  is the newest 100 of the other lines (--limit N for more). What the hidden ones carry, one
  row per plot value and per CAN id:
       mcu plot channels
       mcu can ids
  The text plus the values that matter, printed only when they change:
       mcu lines --last-ms 60000 --limit 5000 --no-data --names state --names vbus --changes --deadband vbus=1
  Here the plot and CAN lines count towards --limit: "results truncated" on stderr means the
  60 s were not all read, so raise it. (state and vbus are examples: use the board's names.)

THE THREE COMMANDS
  mcu lines --last-ms 5000 --chan event --match "1A3"    query the capture (the workhorse)
  mcu tail -f --chan debug        follow live output; exit 3 if the daemon stops under it,
                                  exit 1 at the subscriber cap ("too many subscribers")
  mcu log export --session run-3 --no-data -o run.txt    every row, to a file or stdout
  mcu -p board mark "starting test"   drop an annotation into the log (without -p it is
                                  the daemon's own row, which wait/assert -p skip)

WHICH ROWS
  Windows: --last-ms N (0 to 10^15, back from the daemon's clock, or with an ended
    --session back from its newest line), --session NAME, and wall-clock bounds
    --from HH:MM[:SS[.mmm]] --to HH:MM[:SS[.mmm]]   today, local time; give the date for
    another day (2026-09-01T19:53:35); --from after --to is refused. Bounds intersect.
  Filters: --chan debug|event|cmd|resp|sys|marker (repeat it for several; debug is the
    firmware's text, event all lines with '!', plot and CAN data included), --match REGEX
    ((?i) in front ignores case; it matches the raw line, never the --decode text), --no-data
    (leaves out the plot and CAN data lines !p, !pd, !ps and !can; with --names a sample
    carrying a named field stays)
  Size: `lines` gives the newest --limit/-n (default 100; --limit 0 returns no rows, only
    `truncated`), counting raw rows before --changes and --names filter; `log export` gives
    EVERY row (--limit N = the newest N, 0 = all). tail takes -n; -n 0 -f follows with no
    backfill. A stderr note says when more rows exist (from tail only with --json).
  Polling: mcu lines --since-id N --limit 500   the next 500 rows ABOVE id N, the oldest
    first; when the note (or --json "truncated") says more exist, call again with the newest
    id returned
  Context: mcu lines --match "PANIC" -C 5   each match with 5 lines before and after it
    (-C/--context, at most 100): ">" starts a match, "--" parts groups. --chan, --no-data
    and the window choose those lines too, and --limit counts matches. --json rows carry
    "match" and "group". To page on with --since-id, continue from the --limit-th match
    (oldest first), not from the newest row, which is context. Refused without --match, and
    with --changes or --names
  Order: text is oldest first; `lines --json` is newest first (--order asc|desc overrides
    either); the JSONL of tail, log export and can dump is oldest first. Order is by id, as
    stored; two rows a few ms apart can have times the other way round
  Ports: rows carry [port] whenever more than one board is attached or has stored rows (not
    those of can dump); the
    daemon's own rows show [-], and -p X returns those too (markers made without -p, session
    boundaries, notices). A detached board's history stays readable with -p.
  mcu log export --csv -o run.csv   the window as CSV (time,id,ts,port,dir,chan,seq,raw);
    --csv refuses --json, --limit and --decode. -o FILE writes the file and prints a count.
    A text export over more than one day puts the date before each line's time.

DECODED PLOT SAMPLES (the readable timeline of a run)
  --decode        render !ps/!p samples as named fields from the firmware's !pd definition:
                  "s0 state=CHARGING vbat=25.54V io=robot|relay|bat" (enum labels, bit-lane
                  names, units resolved; the !pd rows themselves are hidden)
  --changes       print a stream's sample only when a rendered field changed (implies --decode)
  --names a,b     render only these fields (implies --decode); a lane name selects its
                  whole group, so --changes then prints for the other lanes too; a name no
                  sample in the window carries is warned about on stderr
  --deadband vbus=1,imot=2   with --changes: a numeric move of V or less, counted from the
                  last value printed, is no change; a name that banded no rendered number
                  is warned about on stderr. Give every analog name one: any other
                  prints at nearly every sample. Values show 6 significant digits, and --changes compares them as shown;
                  `mcu plot export` has them in full
  mcu lines --from 19:53:35 --to 19:54:00 --decode --names state,vbat
  mcu tail -f --no-data --names state --changes          live; without --no-data every CAN
                                  frame prints too
  Every --json row carries the decoded text in "decoded" (and in "raw") when decoding.

  - An option taking one value is refused when given twice (exit 1). Repeatable: --chan (on
    lines, tail, log export), --names, --deadband, --expect, --forbid and can dump --id.
  - An empty value (`--session "$RUN"` with RUN unset) is refused for --session, --from,
    --to, --expect, --forbid, `wait --match`, `can dump --id` and `attach --alias` (exit 1);
    an empty --chan, --names or `lines --match` counts as not given.
  - PowerShell splits an unquoted a,b into two arguments: quote it (--names "state,vbat").
  - Text output shows line boundaries and, on a terminal, other control bytes escaped (\\x0b,
    \\u2028, \\x1b), colour (SGR) kept. --json carries the text as captured; --csv does too,
    except for an apostrophe before a leading = + - @ (a spreadsheet would run it as a
    formula), so parse a number like -12.5 from --json.
"""  # noqa: E501

CAN = """\
CAN: which frames are on the bus, how regular are they, and what stopped
  A port shows the frames its board reports (!can lines). With the standard monitor those are
  the ones it received, not its own: look for a node's frames on another board's port. Nothing
  in a frame says who sent it.

  mcu can ids [--session S]       which ids are on the bus: one line per port, bus and id
                                  with n= frames, period= (the median of the last 20 gaps),
                                  last= seen, age= and the newest
                                  data; an old age= is a node that went quiet, a small n= a
                                  rare event. --bus, --last-ms, --from, --to narrow it;
                                  --json: {"ids": [...], "truncated"}, can_id in decimal
  mcu can ids --gap-ms 150        adds, for each id, its longest gap, when that gap ended,
                                  and how many gaps were over 150 ms, all by the board's own
                                  clock: "gap=489ms at 07:37:12.345 over=9". One limit serves
                                  every id: over= says nothing for an id slower than it

A FRAME THAT COMES LATE, OR SOMETIMES STOPS
  Take --gap-ms at about 1.5 times the period, then read what the boards said around the end
  of the longest gap (07:37:12.345 above):
       mcu can ids --gap-ms 150
       mcu lines --from 07:37:11 --to 07:37:13 --no-data
  Do the other ids have their gaps at the same time? Then the whole board stalled, not one
  message. For every gap, not only the longest, export the frames and compute them:
       mcu can dump -i 100 --csv -o frames.csv
  from tick_ms, the board's own clock in ms: `ts` is the host's, and frames that arrive in one
  burst share it. Match the pattern against a text line that comes as often (`lines --match`).
  A gap while the port was disconnected is a hole in the capture, not on the bus:
       mcu lines --chan sys --match "connected|dropped"

FRAMES
  mcu can dump --id 100 -f        decoded CAN frames, live; the text does not say which board
                                  a frame came from: with several give -p, or take --csv
                                  (port column); --bus N one controller; -n N
                                  the newest N (default 20; -n 0 -f: follow only); polls
                                  failing for 30 s end it: exit 3 unreachable, 1 if it kept
                                  erroring
  mcu can dump -i 100 -i 200 --from 19:53 --to 19:54 --csv -o frames.csv
                                  -i/--id repeatable, hex, or a range (200-2FF); --csv
                                  streams every matching frame (no -n, no follow): time,
                                  id (the line id, not the frame's), ts, tick_ms, bus,
                                  can_id (DECIMAL: 256 is 100),
                                  ext, rtr, dlc, data, port, frame ("100#1E05", hex)
  --candump                       instead writes the log can-utils, python-can and SavvyCAN
                                  read (one port, -p)
  --last-ms, --session bound it too; --to is refused with -f (--follow)
  On the wire: !can TICK FLAGS ID DATA, FLAGS "-" for a plain frame, x extended, r remote;
  !can2 is bus 2. That is what --match sees: mcu wait --match "^!can [0-9]+ - 301 "
  mcu can stat                    the controller's counters and state (active, passive,
                                  busoff), for one board (-p); a firmware may not have it
  mcu can filter ID MASK | all | none        what the board reports; software only
  Sending: see `cmd`.
  "!e can bus <n> dropped": a frame for a bus above the build's MON_CAN_BUSES was dropped
  (sent once per init). can_undecodable= in status: !can lines that did not decode.
"""

PLOT = """\
PLOT: values the firmware plots (`!p <tick> name=value` or typed !pd/!ps streams)
  mcu plot channels [--active 60] channels with unit, last value, age, count (-p: one board;
                                  --active S: only those seen in the last S seconds), over the
                                  whole capture, not one session; at most 1000, the most
                                  recently sampled ("truncated": true and a stderr note when
                                  more exist). A lane of a packed bits field is a channel by
                                  itself here; its group ("io") is not
  mcu plot export --last-ms 10000 [--names vbat,temp] -o run.csv [--wide]
      every sample, no row limit, and every channel without --names; CSV columns
      time,ts,tick_ms,sid,name,value,port,unit; -p PORT scopes it to one board; --from/--to,
      --session bound it (there is no --since-id)
      --wide        one row per sample tick, a column per channel. Channels of one stream
                    only: name channels with the same s0, s1, .. in `plot channels`
      --decode      enum labels ("DONE", else 3), bit lanes as <channel>.<lane> columns
      --changes     with --decode: a row only when a value moved; --deadband vbat=0.05 with
                    --changes (a smaller move is none)
      --json        without -o: {"names", "format", "rows": [{"time", "ts", "tick_ms", "sid",
                    "name", "value", "port", "unit"}, ...]} (--wide: time, ts, tick_ms, one
                    key per channel, port); an enum label that is a decimal number (9600)
                    comes back as a number
  For min, max and mean export and compute them; there is no command for it.
  An empty --names is refused here (left out, it means every channel).

SAMPLES THAT ARE NOT IN THE EXPORT
  - A !ps sample is only decoded once its stream's !pd definition has been seen, and firmware
    repeats that about every 5 s. The first samples after a daemon start can come before it:
    they are in `mcu lines` as plain "!ps" and in no plot, without a warning.
  - plot_undecodable= and plot_name_refused= in `mcu status` count lines that drew nothing
    later on; `mcu lines --chan sys` says why.
  - Anything shorter than the sample period can fall between two samples.

THE LINES ON THE WIRE (what --match, --expect and --forbid see)
  !p 1234 vbat=12.5 temp=40             tick in decimal ms, values in decimal
  !pd 0 state:u1:=0=IDLE,1=RUN,4=FAULT vbat:u2*0.001:V io:u1:/pump,fan
                                        stream 0: a field per word, name:type*scale:unit;
                                        := gives an enum's labels, :/ the names of bits 0, 1, ..
  !ps 0 4D2 04,30D4,01                  stream 0, tick in HEX, one value per field in HEX with
                                        fixed width (u1 2 digits, u2 4, u4 8; s = signed,
                                        two's complement; f4 the IEEE bits): state=FAULT,
                                        vbat=0x30D4*0.001=12.5, pump on
  So "the state was FAULT" is --match "^!ps 0 [0-9A-F]+ 04,". For a check on a number, export
  and compare (see the script in `assert`).

THE FIRMWARE'S OWN ERROR NOTICES
  mcu lines --match "^!e"         "!e plot 3 badarg def" means the monitor rejected plot
                                  stream 3; the stream never appears.
                                  "!e event p overflow": !p lines over 255 bytes are being
                                  cut at a space (trailing pairs lost). Later cut lines
                                  carry no notice; "!e event p overflow cut=<n>" ends the
                                  run with its count, at a !p that fits, a cut of another
                                  type, or 1 s with no cut. A cut keeping nothing past the
                                  type or a marker's @<tick> is not sent at all; a !p whose
                                  first pair does not fit arrives as "!p <tick>".
                                  "!e txdrop <n>": n monitor lines (plots, CAN, events,
                                  replies) did not fit the board's TX buffer and were lost
                                  since the previous such notice. The first comes right
                                  after the loss; while losses go on, one every 1 to 16 s.
                                  The firmware's own printf text is not counted

PLOTJUGGLER
  mcu plotjuggler on [host:port] [--save]   mirror points to PlotJuggler's UDP Server; off
                                  stops, no args shows state; alias pj
"""

ASSERT = """\
ASSERT: one pass/fail answer instead of a log to read
  `wait` asks "did this line appear?"; `assert` asks "did this run pass?".
  Exit 0 = pass, 1 = fail (or empty). Several conditions at once, negative ones included.
  mcu assert --session boot-test --expect "CALIB DONE" --forbid "ERR|retry" --json
                                  judge a stored run after the fact (no --timeout:
                                  --session is retrospective only)
  mcu assert --send "selftest" --expect "SELFTEST OK" --forbid "PANIC" --timeout 5000
                                  live: send, then judge the window that follows
  mcu assert --last-ms 10000 --forbid "PANIC"   judge the last 10 s
  mcu assert --since-id N --expect "BOOT OK" --forbid "PANIC" --timeout 10000
                                  everything since line N (a mark made before a flash),
                                  then live; without --timeout only what is stored
  mcu assert --expect "BOOT OK" --forbid "ERR" --min-window 10000 --timeout 20000
                                  boot within 20 s AND stay clean for at least 10 s
  mcu assert --send reboot --expect-reset --expect "ready" --forbid "ERR" --timeout 15000
                                  a planned reset of a board on its own USB; begin the
                                  window before the reset (--send, or --since-id N)
  A live window closes as soon as every --expect is met, unless --min-window holds it open,
  and at the first --forbid that matches. With no --expect the whole window is used. A
  retrospective assert with no --session or --last-ms judges the whole capture. --chan, --raw
  and --eol work as in wait (see `cmd`). At most 16 --expect and --forbid patterns in total. A
  pattern matches a line as captured or without its colour codes, so --forbid '^<err>' also
  sees a red "<err>" line. A failed --forbid gives the line's id and time.

A PATTERN READS THE RAW LINE, not what --decode prints
  --forbid "state=FAULT" always passes on a !ps stream, whose lines are "!ps 0 1234 04,0E10":
  match that form (`plot` explains it), or have the firmware print the state as text. A
  --decode --match query that finds no line says so on stderr.

VERDICTS (--json "status"): pass (exit 0); fail, empty, incomplete, stale (exit 1); "reason"
  says why
  - "stale" (only with --fresh-ms N, live windows): every pattern held, but an --expect had
    also matched in the N ms before the window ("before" is that line), so the board may not
    have reacted at all. Expect a line only the new state prints.
  - "empty": the window held no lines (a --forbid over nothing proves nothing);
    --allow-empty accepts it. Your own --send, earlier tx rows, markers and sys notices do
    not count unless --chan names their channel, so a silent board plus a `mcu mark` is still
    "empty".
  - "incomplete": lines are missing from the window, unless a --forbid matched or there is no
    --forbid and every --expect matched (a missing line may have been the forbidden or the
    expected one). "dropped" > 0: the live feed shed them, so retry. "gaps" (list of texts):
    the capture itself lacks them (not stored yet, dropped before storage, a port disconnected or the daemon
    stopped part way, or a --session trimmed by retention; session list marks it
    "(trimmed)"), so a stored window stays incomplete and only --allow-dropped judges it
    anyway. Without -p every port counts, except one that was down throughout.
  - A board whose own USB is the serial port disconnects at every reset. For a reset you
    planned add --expect-reset: one disconnect that begins in the window and is back within
    10 s is accepted. Without it, or with a second one (a bootloader that opens the port
    too), the answer is "incomplete". Lines printed before the port reopened (up to about
    a second after the board reappears) are not judged; firmware that waits for the USB port
    to be opened before it prints loses none.
  - "disconnects": when a port was not open in the window ("expected": --expect-reset took it).
  - "resets": times the board's tick went back in the window, so it may have restarted. It
    never changes the verdict (a PASS in text adds a note); to fail on one, also run
    mcu assert --chan sys --forbid "target reset" --allow-empty over the window.
  - With -p X the daemon's own rows are not judged: use `mcu -p X mark ...` when a verdict
    should see the marker.

A CHECK SCRIPT FOR EVERY BUILD (sh; "start", state, vbat and the limits are examples)
  Text and state changes go to assert, numbers to an export. set -e stops at the first
  command that does not exit 0, a verdict over missing lines ("incomplete") included.
  --min-window goes on watching after the end state is reached:
       set -e
       mcu cmd ping
       N=$(mcu --json mark check | python3 -c "import sys,json;print(json.load(sys.stdin)['line_id'])")
       mcu session start check
       mcu assert --send "start" --expect "^!ps 0 [0-9A-F]+ 03," --forbid "^!ps 0 [0-9A-F]+ 04," --min-window 12000 --timeout 15000
       mcu assert --since-id $N --chan sys --forbid "target reset" --allow-empty
       mcu cmd ping
       mcu session stop check
       mcu plot export --session check --names vbat -o vbat.csv
       python3 -c "import csv;v=[float(r['value']) for r in csv.DictReader(open('vbat.csv'))];assert v and max(v)<=4.25,v and max(v)"
  An --expect that already holds passes at once: if the board can still be in its end state from
  the run before, reset it first and wait for it, or add --fresh-ms 2000 to be told.
  Try it on a build that is broken on purpose: a check that never failed proves little. A
  hang shows only at the end (ping), and firmware without ticks needs its boot banner
  forbidden instead of "target reset".
"""  # noqa: E501

SESSION = """\
SESSION: name a run, then query just that run
  The daemon opens an "auto-<timestamp>" session when it starts and again whenever a
  named one stops; naming one carves your run out of that, and it survives a restart.
  Names need not be unique: --session NAME (and session export/delete, purge --session)
  takes the newest of that name; an id (--session 2, from session list) reaches any.
  id:2 is the id and nothing else: use it when a bare 2 is refused as ambiguous (an older
  capture can hold a session named 2). session start refuses a name that is a number.
  Retention: min_sessions protects the newest N ended sessions; a daemon left running is
  one session, and its lines older than retention_days expire (counted as expired=).
  mcu session start boot-test [--note "..."]     everything captured from now belongs to it;
                                  a named session it ends is named on stderr and in "closed"
                                  (--json: {"id", "name"}, else null)
  mcu session stop [boot-test]    close it; with a name or id, refused (exit 1) when another
                                  session is the running one. Name yours when the board is
                                  shared: a bare stop ends whichever runs
  mcu session list [--limit N]    recent runs with their line counts ("auto" vs "named");
                                  --limit 0 lists none
  --session boot-test             scopes lines, log export, plot export, can dump, can ids
                                  and assert; not plot channels or status, whose counts
                                  (resets= too) cover more than one run
  A session holds what arrived while it was open: a sample already on its way when you sent a
  command is in it, before that command's own row (--chan cmd).

COMPARE TWO RUNS (soak-12 and soak-13 are examples; no board needed). For each of them:
       mcu lines --session soak-12 --no-data --limit 1000
       mcu lines --session soak-12 --chan sys
       mcu can ids --session soak-12
       mcu plot export --session soak-12 --decode -o soak-12.csv
  gives the text (boot banner, configuration, warnings), resets and disconnects, the period of
  each CAN id, and the values: compute min, max and mean per name, and the time in each state.
  Compare rates, not totals: `session list --json` has each run's started_ts and ended_ts.

ARCHIVE
  mcu session export boot-test -o run.db         archive it as a standalone capture DB
  mcu session export boot-test --bundle -o run.zip   everything about the run: the .db, the
                                  lines as text, a CSV per plot stream, the CAN frames as CSV
                                  and as a candump log per port, and manifest.json (each plot
                                  column's unit; "lost": notices of lost lines, {} when none;
                                  "trimmed": true when the run's oldest lines were deleted)

DELETE CAPTURE (not recoverable)
  mcu session delete boot-test --data -y         drop the label, and its lines with --data
  mcu purge (--session S | --before-days N | --id-from A --id-to B | --all) [--dry-run] [-y]
      the prompt shows the count; --dry-run only reports it; -y (--yes) skips the prompt;
      with no terminal on stdin and no -y both commands refuse, before counting; purge
      spans every port, so any -p is refused (exit 1)
"""

HEALTH = """\
HEALTH: what status and ports say, and how to attach a board
  mcu status                      daemon + port health, the capture's size on disk (and
                                  its cap), the web UI address; each port shows its state
                                  (connected / disconnected (REASON) / held (disconnected
                                  on request), the `manual` reason below / DEGRADED: N
                                  write failures since HH:MM:SS: RX flows, writes do not) and
                                  target=<name> from the monitor's ping at connect
    A connected port with no new lines says what it is doing (mcu ports too):
    silent 10m                     no byte for that long (rx_idle_s, last_rx_ts)
    nothing received               not one byte since it was attached (rx_idle_s null)
    N bytes received with no line ending: TEXT   waiting at a prompt (rx_pending); not
                                   captured until the line ends
    N bytes received with no line ending (wrong baud rate?)   not readable text: attach
                                   again with another --baud (or only blanks were echoed)
    Shown only when non-zero or set (--json: the field names):
    trimmed= / expired=            lines deleted by the size cap / for age (lines_trimmed,
                                   lines_expired)
    CAPTURE STOPPED: <why>         capture_error: the capture file was replaced or deleted,
                                   or its lock lost; nothing is saved until a restart
                                   (mcu daemon restart). When <why> contains "move
                                   <db>-wal and <db>-shm aside before restarting", do
                                   that first.
                                   <db>-wal.stale-<stamp> / -shm.stale-<stamp> files are a
                                   replaced capture's leftovers, safe to delete
    LINES NOT SAVED                write_errors: lines received and lost since the daemon
                                   started, and why the last one was
                                   (write_error_detail); often a full disk. `mcu purge`
                                   needs about 10 MB free there before it can free more
    CAPTURE UNREADABLE: <why>      db_read_error: the capture could not be read, so its size
                                   and session are not shown
    config warning: <text>         config_warnings: a setting the daemon refused or did not
                                   know, and runs without
    CAPTURE BLOCKED since T        db_locked_since: another program holds a write lock on
                                   the capture; close it
    DISK FILLING UP                disk_full_in_s: at the rate the capture grows it fills its
                                   disk within 3 days (disk_free_bytes: what is free).
                                   Nothing is deleted for it: tell the user, who can free
                                   space, `mcu purge` or set storage.max_db_bytes
    dropped= rx_replaced= plot_name_refused=   per port (status and ports): rx lines shed
                                   before storage; stored with U+FFFD for a byte above
                                   0x7F; plot lines (!p, !ps) past the 256 plot names
                                   per port (stored on chan debug)
    plot_undecodable= can_undecodable=   per port: plot lines the daemon could not read, so
                                   they drew nothing (the sys rows say why); !can lines
                                   that did not decode
    resets=                        per port, since the daemon started: times the board's tick
                                   (!p, !ps, !can, !m @tick) went back, which a reset does; a
                                   sys row says when: "tick went back A -> B (target
                                   reset?)". Ticks in units other than ms can miss one or
                                   invent one, a boot loop that always prints the same tick
                                   shows none, and neither does firmware without ticks

A PORT THAT IS NOT CONNECTED: disconnect_reason (--json, and in brackets above)
    connecting    no open attempt has resolved yet; wait one retry interval
    no_device     board powered off or unplugged: fix power/cable
    open_failed   present but will not open (another program has it, named in
                  disconnect_detail where visible; or permissions), or
                  for socket:// the far end is down; retried every few seconds on its own
                  (`mcu reconnect ALIAS` only skips the wait); disconnect_detail has the
                  OS error, shown in brackets by status and ports
    read_error    the link dropped mid-session; the daemon is retrying on its own
    manual        closed by `mcu release ALIAS`; resume with `mcu reconnect ALIAS`
  Waiting for a (re)connect: check `mcu ports --json` first; only if still disconnected,
    mcu wait --chan sys --match "port board connected" --timeout 60000

ATTACH
  mcu ports                       list attached ports (says so when there are none)
  mcu devices                     host serial devices: device, description, vid:pid, serial
  mcu attach /dev/ttyACM0 --alias board [--baud N] [--eol none|lf|crlf]
                                  or COM5, or socket://127.0.0.1:9900; --alias names it
                                  (default: the device's basename, or "board" for a URL; an
                                  existing alias is retargeted, with a note; no '/'); --baud
                                  default 115200; --eol what the port appends to every line
                                  it sends (default lf). Waits up to 1 s for the open and
                                  prints "(connected)" or "not open: <OS error>" with a
                                  hint, exit 0 either way: read port.connected and
                                  port.disconnect_detail in --json
  mcu attach DEV --save           also write it to the config (exit 1 if that fails, the port
                                  staying attached), so every daemon start attaches it;
                                  without it the port is gone after a stop, though not after
                                  `mcu daemon restart`. --no-identify skips the ping sent on
                                  connect (--identify is the default), for firmware that is
                                  not the monitor. Another saved alias of the same device
                                  stops attaching at start (a note on stderr names it)
  mcu attach --serial 0672FF3 --alias board
                                  by USB serial number (4th column of `mcu devices`),
                                  re-resolved on every open; a device or --serial, not both
  mcu detach board
  mcu release board               close the port so a flasher on the same UART can use it
                                  (any other program gets "busy" while it is attached);
                                  then `mcu reconnect board` opens it again and says whether
                                  it did, as attach does (it also skips a retry wait).
                                  Another alias waiting for the same device is released too
                                  ("also_released"), and stays so until its own reconnect
"""

DAEMON = """\
DAEMON: start and stop it, where it listens, the REST API
  mcu daemon status                  exit 0 running, 3 when nothing answers; a daemon of this
                                     machine at another address is named ("elsewhere" in --json).
                                     After an edit of [server], `mcu daemon restart` moves the
                                     running daemon to the new address
  mcu daemon start [--sim] [-c/--config PATH] [-t/--timeout S] [--open]
                                     serves the address of --url or MCUSCOPE_URL when
                                     given, else the config's [server] (the --config file,
                                     a 0.0.0.0 bind included); prints the serving pid
                                     ("pid N; launcher M" under a Windows venv
                                     launcher: act on N); the pid record
                                     then names this start, even after a race, so
                                     `daemon stop` works on a LAN URL;
                                     exit 1 "daemon already running" if one answers, so
                                     check status first (with --open its web UI is opened
                                     instead, exit 0, or 1 when it runs without the --sim
                                     or --config given); exit 1 "another daemon is already
                                     serving" when the answer is not its own daemon's (this
                                     start's own process is stopped at once, or named
                                     with "could not be stopped"); Ctrl-C after the
                                     spawn names a still-running process; --sim:
                                     in-process simulator, a board to practise on;
                                     --config: a missing file is refused, exit 1,
                                     "no such config file: <path>"; --timeout: readiness wait (env
                                     MCUSCOPE_START_TIMEOUT), a daemon that never answers
                                     is stopped and its stderr tail shown; one building an
                                     older capture's indexes (a one-time stderr note) is
                                     waited for, then given a fresh --timeout; past 600 s
                                     of building, exit 1 "still building index", left
                                     running; --open: browser
  mcu daemon stop                    POST /shutdown; a pid is signalled only when a local
                                     pid record names the one /status reports, never for
                                     a remote daemon
  mcu daemon restart [start options] stop if running, then start on the same config and
                                     sim port unless overridden. Attached ports are attached
                                     again, one line each ("ports" in --json: alias, device,
                                     result attached|released|config|renamed|new|failed); a
                                     released one stays released; renamed: the config has the
                                     same device under "now_alias"; exit 1 ("ok": false) if
                                     one failed, with its `mcu attach` line on stderr
  A daemon refusing with 401/403/429 is running: exit 1 naming it, no spawn. `start`
  knows its own daemon by the id it hands it (X-Mcuscope-Start-Id, on refusals too):
  one refusing is started, exit 0 with a note that it wants a token
  A daemon older than this mcu is refused (exit 1, naming both versions): upgrade it with
  mcu daemon restart. A dev build must match exactly. The `mcu daemon` commands work
  against any version.

WHERE IT IS
  --url URL         daemon base URL; else env MCUSCOPE_URL, else the config's [server]
                    host and port (the default config, or env MCUSCOPED_CONFIG; a 0.0.0.0
                    host is reached on 127.0.0.1), else http://127.0.0.1:8558
  --token TOKEN     access token for a remote daemon (or env MCUSCOPE_TOKEN)
  mcu config path                    where the default config.toml lives
  env MCUSCOPE_DATA_DIR | MCUSCOPE_CONFIG_DIR | MCUSCOPE_CACHE_DIR name those directories
  mcu --install-completion / --show-completion   shell completion (only right after `mcu`)
  ai-guide, config and daemon ignore -p; every other command refuses an unknown one.
  A closed or full stdout/stderr never changes an exit code; unwritable output (a full disk,
  a stdout closed at start) turns 0 into 1.

TIMING-CRITICAL WORK (anything faster than about 1 Hz)
  Every `mcu` call is a new process (about 200 ms). The daemon's REST API is the same
  thing without the start-up; two primitives:
    POST http://127.0.0.1:8558/send   {"port": "board", "line": "...", "eol": "none|lf|crlf"}
    GET  http://127.0.0.1:8558/lines?since_id=N&order=asc&limit=1000
         rows with id > N, oldest first; set N to the last id returned and repeat at once
         while "truncated" is true, so no row is skipped
  Check `mcu wait --repeat-ms` first: it runs a send-until-match loop inside the daemon.
"""

# In the order START lists them.
TOPICS: dict[str, str] = {
    "flash": FLASH, "crash": CRASH, "console": CONSOLE, "cmd": CMD, "read": READ, "can": CAN,
    "plot": PLOT, "assert": ASSERT, "session": SESSION, "health": HEALTH, "daemon": DAEMON,
}

TOPIC_NAMES = ", ".join(TOPICS)

# What an agent types for a page it has not seen the name of.
_ALSO: dict[str, str] = {
    "start": "", "lines": "read", "tail": "read", "log": "read", "decode": "read",
    "wait": "cmd", "i2c": "cmd", "spi": "cmd", "gpio": "cmd", "adc": "cmd", "send": "console",
    "break": "console", "sysrq": "console", "boot": "flash", "reset": "crash", "verdict": "assert",
    "verdicts": "assert", "sessions": "session", "purge": "session", "status": "health",
    "ports": "health", "attach": "health", "release": "health", "config": "daemon",
    "plotjuggler": "plot", "pj": "plot",
}

AI_GUIDE = "\n".join([START, *TOPICS.values()])


def guide(topics: list[str]) -> str | None:
    """The pages asked for (none: the start page), or None when a name is not a topic."""
    pages: list[str] = []
    for name in (t.lower() for t in topics):
        name = _ALSO.get(name, name)
        page = AI_GUIDE if name == "all" else TOPICS.get(name) if name else START
        if page is None:
            return None
        if page not in pages:
            pages.append(page)
    return "\n".join(pages) if pages else START
