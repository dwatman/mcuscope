# MCUscope System Specification

Version 1.1, describing the source tree it is in (first drafted 2026-07-03 as the pre-implementation design).

This document is the authoritative contract.
Where the implementation plan and this document disagree, this document wins.
Anything marked **[P2]** is a later phase: design for it, do not build it in v1.

---

## 1. Goals and constraints

Goal: let an AI agent (Claude Code) and a human interactively debug embedded systems through one tool: send bus transactions (CAN classic, I2C, SPI), control GPIO, read ADC, observe debug output, and perform "send X, wait for Y, timeout Z" interactions.

Constraints and environment facts (from the project owner):

- Host side must run on **both Linux (Ubuntu/Mint) and Windows 10/11**.
  - Serial devices are USB-serial adapters or the ST-Link V2/V3 virtual COM port (`/dev/ttyACM*` / `/dev/ttyUSB*` on Linux, `COMx` on Windows).
  - The entire host stack is cross-platform (Python, pyserial, FastAPI, SQLite, browser UI).
    The only POSIX-only piece is the simulator's optional pty mode, so tests reach the simulator in process or over TCP, and the pty-specific ones skip on Windows.
  - Serial I/O uses plain pyserial with a reader thread per port (NOT pyserial-asyncio, whose Windows support is unreliable).
- MCU side: STM32, **bare-metal superloop, no RTOS**, LL drivers preferred (CAN uses HAL because LL does not cover it).
  - The owner has an existing, reusable **DMA+interrupt UART driver with circular RX/TX buffers**.
  - The monitor module must sit entirely above that driver: it reads bytes from and writes bytes to the circular buffers via a shim, and is polled from the superloop.
  - It must never require an RTOS, dynamic allocation, or direct register access in its core.
- The owner has (or will write) small drivers for CAN/I2C/SPI access. The monitor's bus commands call **shim functions** the owner implements per project against those drivers.
- v1 peripherals: CAN classic (bxCAN), I2C master, SPI master, GPIO, ADC.
- Firmware flashing and MCU reset are out of scope: the agent drives the vendor tools (`st-flash`, `probe-rs`, `openocd`) directly.
- MCP server: **[P2]**. v1 AI interface is the CLI.
- Owner writing style rule: no em dashes or en dashes anywhere in this repo (code, comments, docs, commit messages). Use commas, colons, parentheses, or spaced hyphens.

Non-goals for the v1 core (phases 0 to 5): multi-user auth (the API binds to 127.0.0.1 only), CAN FD, RTT/SWO transport, DBC decoding, and OS-level autostart (systemd enable / Windows Task Scheduler integration; the daemon is started manually or via `mcu daemon start`).
A browser-based UI (enhanced serial terminal, setup, decoded views, realtime plots) is in scope as phases 6 and 7; see section 9.

---

## 2. Wire protocol (UART, MCU <-> PC)

### 2.1 Framing

- Encoding: 7-bit printable ASCII. Lines terminated by `\n` (LF). The parser must accept and strip a preceding `\r`. Both sides emit plain LF.
  - A receiver **may** reject a byte above 0x7F, and the two reference implementations differ: the firmware fails the whole line with `ERR 2 badarg` (5.4), the simulator accepts it. Both are conformant.
  - The firmware's command parser additionally tolerates low control bytes (0x01-0x1F and 0x7F) mid-line; 5.4 is the operative clause for what a command line must reject.
  - The daemon decodes every received line from the text it stores: CR and LF are folded to a space first, so a line classifies and decodes the same live as when replayed from the capture.
- Maximum line length: 255 bytes of content plus the LF terminator (256 bytes total on the wire), both directions.
  The firmware parser discards oversized lines and (if it was a command) replies `ERR 8 overflow` when the terminator finally arrives; if the seq could not be parsed, it stays silent.
  The host is more tolerant on receive: a terminated line over 255 bytes (a non-monitor application's debug print) is stored whole, up to a 4 KB safety cap.
  Past the cap, a terminated line or an unterminated partial one is dropped, counted in `rx_dropped`, and announced once per episode by a `sys` row.
- Tokens are separated by single spaces. No quoting or escaping in v1: all arguments are hex strings, decimal numbers, or bare names (no spaces).
  - A receiver splits on runs of U+0020 only: a tab or any other whitespace byte (0x1C-0x1F included) is part of the token it sits in, so the daemon, the web UI and the firmware read one line the same way.
- Decimal tokens (seq, error code, ticks, counts, enum values) are ASCII `0`-`9` only, with an optional leading `-` where a negative value is meaningful.
  - Another script's decimal digits are not accepted anywhere, in either direction, even though a permissive `int()`/`atoi()` would convert them.
  - A receiver may bound the digit count; the host bounds it at 20, past any value the protocol carries and well inside what its integer parser will convert.
- Hex data payloads are uppercase or lowercase hex pairs with no separators or `0x` prefix (e.g. `DEADBEEF`).
  - IDs and addresses are emitted as hex without `0x`; a receiver may accept an optional `0x`/`0X` prefix on them (both reference implementations do).
  - Data payloads never carry a prefix.

### 2.2 Line types, distinguished by first character

| First char | Direction | Meaning |
|------------|-----------|---------|
| `>` | PC to MCU | Command |
| `<` | MCU to PC | Response to a command |
| `!` | MCU to PC | Asynchronous event |
| anything else | MCU to PC | Debug output (normal application prints, untouched) |

Firmware requirement: every line (monitor responses, monitor events, and application debug prints) must be written to the UART TX circular buffer **atomically as a whole line**, so lines never interleave mid-line.
The owner's existing printf path already writes whole formatted strings; the monitor buffers each outgoing line and pushes it in one shim call.
Application debug lines must not begin with `<` or `!` (document this; do not enforce).
A firmware also sanitizes each outgoing line: any byte outside printable ASCII is replaced before the line is pushed, so application text reaching an event or response payload cannot embed an LF and forge a second protocol line.

The daemon stores a received debug line as ASCII, with U+FFFD for each byte above 0x7F.
It counts the lines that carried one (`rx_replaced` on `/status` and in `mcu ports`) and writes one sys row per episode, which ends after 10 s without such a line or at a reconnect (not at the first clean line: a degree sign printed once a second is one row, not one a second); a baud mismatch looks like this.
A received line the capture refuses is counted in `rx_dropped`; the sys row comes when a line stores again ("port X: N rx lines could not be stored between A and B (after lines F to L): reason"), since the failing store would refuse the row too.
Every episode's row text is also logged at WARNING when the episode closes.
A line refused only after a detach, release or reconnect had stopped waiting for the store is counted on the alias all the same, and the `dropped N more received lines` row below is written by the alias's next attachment.
Any other loss of received lines (over the line cap, unterminated past it, the rx queue full, cut off by a disconnect) writes a sys row at its first occurrence, and what is lost after that row is counted in further rows, `port X: dropped N more received lines between A and B (after lines F to L)`: one every 5 s while the episode goes on, and one when it ends.
A daemon killed during an episode so loses the count of its last few seconds only, which the next start's `previous run ended without a clean stop` row stands for.
Every one of these rows ends its description with where the loss is, `(after lines F to L)` or `(after line F)`: the newest stored line ids when the first line was lost and once the lines received before the last one were stored. The row itself can be written later.
- A row the store refuses is not lost with it: its count goes into the next closing row, on the next attach of the alias when the port was detached meanwhile. Until then the daemon holds it in memory only.
- The rows for a change of the link (connected, disconnected, a port error) are stored after the lines received before it and before those received after it.
- An unterminated line that ends only after other rows were stored gets a second row, `port X: dropped the rest of an unterminated line`.
- A loss row written after a session ended belongs to the rows after it: a session export does not copy it, and a purge or retention that takes those rows takes the record with them.
The opening words of these rows are fixed, since `/assert` reads them back to judge a stored window (3.4).
So are those that say when a port was open: `port X connected: <device>`, `port X disconnected` (alone, `(dropped a N-byte partial line)`, `on request; ...` or `to re-attach`) and `port X detached`.
An episode still open at detach, reconnect or shutdown closes then: its row is recorded if the store takes it, and the log line is the record if not.

PC to MCU traffic other than `>` commands is permitted (raw lines via the daemon's `send` API, for talking to non-monitor firmware); the monitor silently ignores lines that do not start with `>`.

### 2.3 Commands and responses

Command:

```
>SEQ CMD [SUBCMD] [ARGS...]
```

- `SEQ`: decimal 1 to 65535, assigned by the daemon, wraps around, never 0.
- A command line carries at most 12 tokens including the seq (section 5.4); a firmware rejects a longer one with `ERR 2 badarg` rather than truncating it.
- Response, exactly one per command, echoing the seq:

```
<SEQ OK [data tokens...]
<SEQ ERR CODE NAME [detail...]
```

A line whose seq parses but which carries no command name is answered `ERR 1 badcmd`.
Silence is reserved for the one case where there is no seq to echo.

Error codes (fixed table, shared constant between firmware and daemon):

| Code | Name | Meaning |
|------|------|---------|
| 1 | badcmd | Unknown command |
| 2 | badarg | Wrong argument count/format/range |
| 3 | timeout | Bus operation timed out |
| 4 | buserr | Bus error (CAN TX failed, SPI fault, etc.) |
| 5 | nack | I2C NACK |
| 6 | busy | Resource busy, retry later |
| 7 | nosup | Command known but not supported by this port layer |
| 8 | overflow | Line or buffer overflow |
| 9 | internal | Anything else |

An emitter uses only these codes.
A receiver accepts any decimal code and reports it with the name the line carried, so an unrecognized code from a project-specific handler still resolves its command rather than failing the parse.

A response that would exceed the 255-byte line limit is answered `ERR 8 overflow` rather than sent truncated, since a cut hex payload cannot be distinguished from a short one.
`i2c scan` is the one exception, because the fault that overflows it is the fault the command diagnoses: it cuts its address list on a whole token and ends it with a `...` token, so a cut list is never read as a complete one.

An over-long event line is cut back to its last space, so a token is dropped whole rather than altered (a cut `current_ma=123456` would decode as 12).
`<type>` is the event's first token (`p`, `m`, ...), or `?` when it is empty or over 16 characters.
A cut that would keep nothing past the type (and, for `m`, past its `@<tick>`) is not sent, since a bare `!q` or `!m @7` decodes as nothing.
A `!p` whose first pair does not fit keeps its tick (`!p <tick>`, stored as a generic event); only a bare type, or a marker's lone `@<tick>`, is dropped.
So is a line with no space to cut at.

Cut events of one type in a row are one **episode**, announced once so a high-rate over-long `!p` does not double the row count (2.5):
- The first cut is followed at once by `!e event <type> overflow`; later cuts of that type send only what they keep, and are counted.
- The episode ends at the next event of its type sent whole, at a cut of another type, or after 1 s with no cut (on a port with no clock, 2000 `monitor_poll` calls).
  It then sends `!e event <type> overflow cut=<n>`, `<n>` counting every cut line of the episode, the first included; the notice comes before the whole event that ended it.
- A closing notice the port refuses leaves the episode open, so the count goes out at a later end; only an episode replaced by a cut of another type loses it, as a dropped line.
- `monitor_init` drops an open episode without a count.

A line the port's `uart_write` refuses is dropped whole and counted.
The monitor announces it with `!e txdrop <n>`, `<n>` being the lines dropped since the previous notice:
- It is sent at the start of the first `monitor_poll` in which it fits, before anything else that poll sends.
  The lines were lost before the notice; lines sent after them and before that poll stand between the gap and the notice.
- After a notice the next one waits at least 1 s (on a port with no clock, 2000 `monitor_poll` calls), and carries everything dropped meanwhile.
  The wait doubles, up to 16 times that, each time it ends with new drops to announce, and returns to 1 s after a wait in which nothing was dropped.
  On a TX buffer with no room to spare the notice itself makes another line miss, which calls for the next notice; the doubling slows that to one line every 16 s, and only spare room for the notice (at most 21 bytes) ends it.
- It does not end an open episode of cut `!e` events (above).
- A notice that does not fit is retried on the next poll and is not counted as a dropped line.
- `monitor_init` forgets drops not yet announced.
- Only lines the monitor sends are counted; text the application writes to the UART itself is not.

A command reply `uart_write` refuses is held and retried at each `monitor_poll`, since a lost one reads as a timeout of a command that did run:
- No further command is read while a reply is held.
- After 50 ms (on a port with no clock, 100 `monitor_poll` calls) the monitor's other lines, except `!e txdrop`, are refused until the reply is sent, and counted.
  On a link overloaded for good, short lines would otherwise take every gap before a long reply fits.
- After 250 ms (500 calls) the reply is dropped and counted.

Handlers are allowed to block briefly (a few ms bus timeout) inside the superloop; this is accepted for v1 and must be documented in the firmware integration notes.

### 2.4 v1 command set

`ping` : Response: `OK monitor 1 <name>` where 1 is the protocol version and `<name>` is a short project identifier from the port layer.
A version above the one the host implements writes one sys row per connect naming both; the port works as before.

`info` : Response: `OK up=<ms> can=<n> mon=<version> [txdrop=<n>] <extra...>` where extra tokens come from an optional port hook (e.g. reset cause, firmware version).
`can=<n>` is the number of CAN buses the monitor addresses (1 to 9, see the bus selector below); a response without it means 1.
It says nothing about whether the CAN shims are implemented: a target with no CAN still answers `can=1` and `ERR 7 nosup` on use.
`mon=<version>` is the MCUscope release the monitor sources came from (`MONITOR_VERSION`, 5.2); a monitor older than 0.6.0, or another implementation (the simulator), sends none.
`txdrop=<n>` is the number of lines the port's `uart_write` refused since `monitor_init` (`monitor_tx_dropped`), sent only when it is not zero.
It is the running total; `!e txdrop <n>` (2.3) announces the same drops as they happen.
Unknown tokens must be tolerated by the daemon.

CAN (classic):

A target may have more than one CAN controller.
The bus is selected by a single digit `1` to `9` appended to the family token: `can2 tx ...`, `can2 filter ...`, `can2 stat`, with the event named `!can2` to match.
Bus 1 is **unmarked**: a sender writes `can tx` and `!can`, and a receiver accepts `can1` and `!can1` as synonyms.
So a single-bus target's wire is unchanged, and the argument positions of every `can` command are the same on every bus.
With a known subcommand (`tx`, `filter`, `stat`), `can0` or a digit above the target's bus count is `ERR 2 badarg` (an older monitor without bus support answers `ERR 1 badcmd`, since `can2` is not a family it knows).
An unknown or missing subcommand is `ERR 1 badcmd` whatever the digit, as in every family: `can0`, `can3 foo`, `spi`, `adc get`.
Software filters and `can stat` counters are per bus.
The commands below are written for bus 1; each has the same form on `can<n>`.

`can tx <id> <data|-> [flags]` : Transmit.
`<id>` hex.
`<data>` hex pairs, 0 to 8 bytes; `-` means zero-length.
`flags` optional token containing any of: `x` (29-bit extended id), `r` (RTR; data token then gives DLC as a single decimal digit instead of payload, e.g. `can tx 1A3 4 r` requests 4 bytes).
The event's no-flags spelling `-` is not a `can tx` flags token and is `ERR 2 badarg`.
Response: `OK` once queued/sent, or `ERR`.

  A **sender** emits that DLC as one ASCII decimal digit; a **receiver** may be more tolerant (leading zeros, or a multi-digit token it range-checks), and is conformant either way.
  The tolerance is asymmetric on purpose: being strict about what you send and lenient about what you accept is what keeps the two sides interoperable.
  Stated because the reference firmware's own integer parser has no length bound, so it accepts `08` where the host rejects it.
  Two conformant implementations disagreeing about a token neither will ever be sent in practice is not worth a firmware change and a downstream re-vendor.
  It does **not** extend to the character set: only ASCII `0`-`9`, never another script's digits (see the decimal-token rule in 2.1).

`can filter <id> <mask> [flags]` / `can filter all` / `can filter none` : Controls which received frames are streamed up as events.
`all` is the default at boot.
Matching is `(rx_id & mask) == (id & mask)`.
Only one software filter slot per bus is required in v1 (plus all/none).
The filter is software only in every form: the monitor never programs a CAN hardware filter, since it observes and must not change configuration the firmware relies on (5.3).
`flags` accepts `x` (extended): an `x` filter passes only extended frames, a plain one only standard frames, each with the id/mask match above.
`all` and `none` pass every frame and no frame, of either kind.
Whether a receiver also takes the full `can tx` flags token (a run of `x`/`r`, so a redundant `xx`) is unspecified, and the two reference implementations differ.
`r` is **rejected with `ERR 2 badarg`**: matching is defined over id/mask only, so there is nowhere for an RTR flag to take effect, and answering `OK` to a filter that cannot be honoured is worse than refusing it.
`<id>` and `<mask>` are hex with no range stated in v1: the reference monitor refuses anything wider than 32 bits with `ERR 2 badarg`, the simulator takes whatever its hex parser accepts, so a filter that can never match a receivable frame is not diagnosed.
Response: `OK`.

`can stat` : Response: `OK rx=<n> tx=<n> err=<n> state=<active|passive|busoff>`, for the selected bus only.
`rx`, `tx` and `err` are **cumulative since monitor init**, decimal, free-running (they may wrap at the implementation's counter width, 32 bits in both references).
Reading them must not reset them, so two clients polling `can stat` never steal each other's counts.
`state` is the controller's **current** state at the moment of the command, not a latch of the worst state seen.
Pinned after a bench firmware answered `err=0 state=passive`, which can only mean a since-last-read `err` next to a latched (or current) `state`; with these semantics unstated, two conformant firmwares could disagree and the host would display either number without comment.
A firmware whose controller cannot count one of these reports `0` for it permanently, which a caller cannot distinguish from a clean bus by this command alone.

I2C (master):

`i2c scan` : 7-bit address sweep 0x08 to 0x77.
Response: `OK 48 4A 68` (found addresses, hex, space separated; empty data section if none).
A list too long for the 255-byte line (a bus with SDA stuck low ACKs every address) is cut on a whole address and ends with a literal `...` token after the last whole address.

`<addr>` is a 7-bit address in hex, `00` to `7F`; anything outside that is `ERR 2 badarg`, not a bus error.

`i2c wr <addr> <data>` : Write bytes.
Response: `OK`.

`i2c rd <addr> <n>` : Read `<n>` (decimal, 1 to 64) bytes.
Response: `OK <data_hex>`.

`i2c wrrd <addr> <wr_data> <n>` : Write then read with repeated start (the register-read idiom).
Response: `OK <data_hex>`.

SPI (master):

`spi xfer <cs> <data>` : Full-duplex transfer of the given bytes with chip-select `<cs>` (a name from the port layer's CS table, e.g. `imu`) asserted around the whole transfer.
Response: `OK <miso_data_hex>` (same length as sent).

GPIO:

`gpio set <name> <0|1>` : Response: `OK`.

`gpio get <name>` : Response: `OK 0` or `OK 1`.

Names come from a port-layer table; unknown name is `ERR 2 badarg`.

ADC:

`adc read <name>` : Response: `OK raw=<n> mv=<n>` (mv is optional; port layer may return raw only, in which case just `OK raw=<n>`).

Project-specific commands: the registration API (section 5) lets application code add commands (e.g. `>7 sensor cal`); the daemon and CLI must pass arbitrary commands through without a whitelist.

### 2.5 Events

```
!can <tick> <flags> <id> <data|->
!can<n> <tick> <flags> <id> <data|->
```

- Emitted for each received CAN frame that passes the filter of the bus it arrived on.
- `<n>` is the bus digit of 2.4: a frame from bus 1 is emitted as `!can`, from bus 2 to 9 as `!can2` to `!can9`; a receiver treats `!can1` as `!can`.
  - A frame whose driver-reported bus is outside 1 to `can=<n>` is dropped, never emitted under a bus the target did not declare; a bus of 0 (a shim that never sets the field) means bus 1.
  - The reference monitor announces the first such drop after init with `!e can bus <n> dropped` and drops later ones quietly.
- `<tick>`: MCU milliseconds tick (decimal, wraps at 2^32) at reception.
- `<flags>`: `-` for none, else a token of `x` and/or `r` characters.
- `<id>`: hex.
  - The host decodes only an id that fits the width the flags declare (11 bits, or 29 with `x`) and stores any other `!can` line as a generic event.
  - The reference firmware does not range-check the id or an RTR DLC its driver hands it, and emits them as given, so an out-of-range frame is lost from the decoded view and announced by the sys row.
- RTR frames carry `<data|->` as a single decimal DLC digit, matching `can tx`.
- A data frame whose driver-reported DLC is 9 to 15 (classic CAN: 8 data bytes) is emitted with its 8 bytes, so the raw DLC is not carried.

Plot data (consumed by the phase 7 plot viewer; firmware may emit these from day one).
There are two formats sharing one downstream pipeline: an **ad-hoc** format for zero-setup throwaway debugging, and **typed streams** for continuous signal streaming (compact, supports floats without float printf, self-describing types).

Ad-hoc format:

```
!p <tick> <name>=<value> [<name>=<value> ...]
```

- `<tick>`: MCU milliseconds tick, decimal.
- `<value>`: decimal integer, fixed-point, or scientific notation (optional `-`, digits, optional `.` and digits, optional `e`/`E` exponent with optional sign), parsed as float64 on the host.
  - Emitted with plain `monitor_eventf("p %lu ax=%ld", (unsigned long)tick, (long)ax_mg)`; intended for "watch this one variable for an hour" use, not sustained streams.
  - The exponent form is accepted because firmware that does have float printf emits it unprompted (`%g` prints `1.2e-05`).
  - A literal that overflows to infinity (`1e999`) is malformed.
  - The daemon admits at most 256 distinct plot names per port (ad-hoc `!p` names and the channel names of `!ps` samples) within its run, kept across a detach and re-attach of the alias; a line it could not store spends none.
    - A `!p` line or `!ps` sample with a name past that is stored on chan `debug`, counted in `plot_name_refused` on `/status`, and announced by one sys row per attachment (no slot frees within the run).
    - Chan `debug`, not `event`, so a client charting stored `event` rows (the web UI) skips it; a `--chan event` filter skips it too.
    - A name already admitted keeps plotting.
    - The cap applies at ingest only: a client decoding stored rows (`mcu tail --decode`) decodes every name.

Typed streams (definition plus samples):

```
!pd <sid> <name>:<type>[*<scale>][:<unit>] [<name>:<type>... ...]
!ps <sid> <tick> <val>,<val>,...
```

- `<sid>`: stream id, a single ASCII digit `0` to `9`.
  - Multiple streams may run concurrently with different layouts and rates (e.g. fast IMU stream, slow battery stream); ten is ample since each stream carries multiple channels.
  - A firmware need not support all ten concurrently: the reference monitor holds 4 streams of up to 16 channels each and answers `ERR 2 badarg` past that.
- `<type>`: `u1 s1 u2 s2 u4 s4 f4` (unsigned/signed integer or IEEE754 float, size in bytes). `f4` is transmitted as its raw 32-bit pattern, so firmware needs no float printf.
- `<scale>` (optional): a float in the same grammar as an ad-hoc `<value>` above.
  - Scientific notation is therefore available, and usually more legible for the small factors this slot attracts (`ax:s2*9.8e-4:g` over `ax:s2*0.00098:g`).
  The host multiplies the decoded value by it before storage/display.
  When `1/<scale>` is an integer k of magnitude below 2^53 (`*0.1`, `*0.001`), it divides by k instead, which gives the double nearest the decimal (`87` with `*0.1` is `8.7`, not `8.700000000000001`).
  `<unit>` (optional): display label. Data lines carry no scale/unit cost. A firmware sends it as printable ASCII like every line (2.1); the host accepts any other character in it rather than dropping the whole definition.
- `<kind>` (optional): the `<unit>` slot may instead carry a leading sigil that selects a render kind other than plain analog, in place of a display unit:
  - `=<v>=<label>,<v>=<label>,...` declares an **enum/state** channel: each raw decoded integer is mapped to a label for display. Example: `state:u1:=0=IDLE,1=ARMED,4=RUN`.
    - Valid on integer types only (not `f4`); the host stores the raw decoded value unscaled and looks up the label for display.
    - `<v>` is a plain decimal integer with an optional leading `-` (no `+`, no `_` digit grouping); `<label>` is 1 to 16 chars from `[A-Za-z0-9_.]`.
    - A `*<scale>` is meaningless on an enum (or bits) channel and makes the `!pd` line invalid.
  - `/<lane>,<lane>,...` declares a **packed bits** channel: the raw integer is expanded into one 0/1 channel per lane, LSB-first (the first name is bit 0). Example: `gpio:u1:/led,irq,pwm_en`.
    - An empty name (`,,`) skips that bit without naming a channel.
    - At most `<type>` width in bits lanes may be given, and at least one lane must be named.
    - Valid on unsigned integer types only (not `f4` or signed types).
  - A malformed `<kind>` sigil (bad type, too many lanes, no lanes, bad label characters) makes the whole `!pd` line invalid.
    - The daemon stores it as a generic event and the sid's previous definition (if any) is left in place.
  - The whole `!pd` line, including any enum labels or bit lane names, must still fit within the 255-byte line limit (SPEC 2.1).
  - A firmware must not emit a `!pd` body it has not validated against this grammar.
    - The host keeps the previous definition and stores every subsequent `!ps` for that sid as a generic event, with no error visible on the target.
- `!ps` values: fixed-width zero-padded uppercase hex, **big-endian**, comma separated, in definition order.
  - Big-endian is the natural reading order; emission cost is identical to little-endian, the encoder just walks each field's bytes in reverse.
  - `<tick>` is unpadded hex (hex everywhere means no decimal division on the MCU). Example pair:

```
!pd 0 ax:s2*0.00098:g ay:s2*0.00098:g az:s2*0.00098:g
!ps 0 12D687 FC01,0200,4000
```

- The firmware re-emits `!pd` for each active stream roughly every 5 s, so a late-joining consumer (or restarted daemon) is blind for at most that long.
  - The reference monitor retries a `!pd` its port refuses at every poll and sample until it fits, and counts it as dropped (2.3) only when the next one falls due first.
- Consumers cache the latest `!pd` per sid and decode `!ps` against it; an `!ps` with no known definition (or a token-count/width mismatch) is stored as a generic event row and skipped for decoding.
- A `!p`, `!pd` or `!ps` line that decodes to nothing is stored as a generic event and counted in `plot_undecodable` on `/status`.
  - One sys row per episode and line type says why, naming the token: `port X: !p not plotted: bad value "21.5C" for temp`.
    An episode ends after 10 s with no such line, or at a reconnect; a line that decodes does not end it, so a good and a bad `!p` printed in turn are one row, not one per line.
  - A `!ps` with no definition yet is expected in the first 7 s after a connect (a definition repeats about every 5 s), and is neither counted nor announced then.
- A non-finite value drops that point only: an `f4` carrying inf or NaN, or a value its `*<scale>` carries past the float range.
  - The rest of the sample is decoded and stored as usual; a sample left with no point is stored as a generic event.
- Recovering definitions from stored lines is a bridge over that rebroadcast gap, not a source of truth, so both recovery scans are bounded.
  - The daemon on attach and the web UI on load each search only the newest 20000 line ids for `!pd`.
  - A stream whose last definition is older than that window is recovered by the next 5 s rebroadcast instead, and its `!ps` samples are stored as generic events until then.
  - Without the bound, a capture holding few or no `!pd` rows makes each scan a regex walk of the whole table.
- Channel `<name>`: `[A-Za-z_][A-Za-z0-9_.]*`, at most 16 chars, and must be unique across all streams and ad-hoc names (the host keys channels by name alone).
  - Nothing enforces this: a duplicate name merges the two channels into one series and the last definition seen wins for render metadata, with no error on either side.
    An export and `mcu --decode` read each sample through its own stream's definition instead (9.2, 4).
  - Within one line, names must be unique.
    - A `!p` naming the same field twice, or a `!pd` whose channel and lane names collide, is malformed: the sample is stored as a generic event, the definition is rejected.
    Two writers for one name in one sample cannot be stored or charted coherently.

Throughput: a tick plus four s2 channels is about 33 bytes/line, sustaining roughly 350 lines/s at 115200 baud and 8x that at 921600 (preferred for streaming-heavy work; the format saves about 30% over decimal, the baud rate is the bigger lever).
Binary (non-line) streaming is **[P2]** and so far unjustified.

Markers (timeline annotations from firmware):

```
!m [@<tick>] <text>
```

- `<text>`: free-form, to end of line, at least one non-space character. It is the user's text and is stored as given (only surrounding spaces are trimmed).
  - "Space" here is U+0020 alone, as in 2.1: a tab or a 0x1C-0x1F byte is text. A command's surrounding spaces are trimmed on the same rule before it is sent.
- `@<tick>` (optional): MCU milliseconds tick, decimal, with a literal `@`.
  - The sigil is required because `<text>` is free-form and often built at runtime, so a bare leading number would be ambiguous: `!m 12 cells balanced` must not silently lose its first word to a tick.
  - Omitting `@<tick>` is fully supported for firmware with no timebase, and is exactly what a forgotten sigil degrades to, so the mistake costs the tick and nothing else.
  - Text that genuinely starts with `@` followed only by digits is the one case the host reads as a tick.
- The daemon stores a well-formed `!m` as a **`marker` channel row** (not `event`).
  - A firmware marker therefore lands in the same filter, the same full-width divider and the same exports as `mcu mark` and the session boundaries.
  - `lines.raw` keeps the whole wire line; consumers strip the `!m [@<tick>] ` prefix for display.
  - A malformed one (no text, tick above 2^32-1) is stored as a generic event like any other undecodable line.
- Firmware emits one with `monitor_mark("calibration start")`, which fills the tick from the port's `tick_ms()`, or by hand with `printf("!m calibration start\n")`.

Error notices (firmware reporting a rejected call):

```
!e <subsystem> <detail...>
```

- Free text after `!e`, stored as a generic `event` row; the host does not parse it.
- The monitor emits `!e plot <sid> badarg def|body|len|full` once per sid when `monitor_plot()` rejects a stream (bad or duplicate-name definition, redefinition with a different body, sample length mismatch, all four slots taken); a NULL body or a sid outside `0`..`9` gives `!e plot ? badarg sid`, once.
  The latch is per sid: after the first notice, later rejections of that sid are silent until the monitor is re-initialised.
  Applications rarely check the return value, and a rejected stream is otherwise invisible: `mcu lines --match "^!e"` finds them.
- The monitor emits `!e event <type> overflow` right after the first event line of a type it had to cut to the line limit, and `!e event <type> overflow cut=<n>` when that episode ends (2.3), so a `!p` that lost its trailing pairs or a shortened marker is never silent.
  Between the two, further cut lines of that type carry no notice of their own.
- The monitor emits `!e can bus <n> dropped` once per init for a received frame on an undeclared bus (above).
- The monitor emits `!e txdrop <n>` when lines did not fit the port's TX buffer, `<n>` counting those lost since the last such notice (2.3).

Other event types may be added later (`!gpio`, `!adc` for change notifications); the daemon must store unknown `!` lines as generic events without failing.
In the v1 core, all plot lines are stored as generic event rows; decoding into `plot_points` (section 9.2) is added in phase 7.

Firmware rule: events must be emitted from main-loop context only.
The CAN RX interrupt (or driver) queues frames; the monitor drains that queue during `monitor_poll()` via a shim getter and emits the event lines.
This keeps IRQ context out of the monitor entirely.

---

## 3. Host daemon: `mcuscoped`

### 3.1 Technology

- Python >= 3.10, cross-platform: Linux and Windows 10/11.
  - Single package `mcuscope` in `host/`, one `pyproject.toml`.
  - Installable with `uv tool install mcuscope` or `pipx install mcuscope` once published (from a checkout: `uv tool install ./host` or `pipx install ./host`).
  - The package version is single-sourced from `mcuscope/__init__.py` (hatchling dynamic version).
  - Provides three console scripts: `mcuscoped` (daemon), `mcu` (CLI) and `mcu-sim` (simulator).
- Dependencies (keep to exactly these plus their transitive deps): `pyserial`, `fastapi`, `uvicorn`, `typer`, `httpx`, `platformdirs`, `websockets`, `tomlkit`, `regex`, `pydantic`.
  - `pydantic` is fastapi's own, named to pin it to v2 (`>=2.1,<3`): the server uses v2 names.
  - `websockets` is the CLI's WS client, and what uvicorn selects for the server side.
  - `regex` is mandatory, for the pattern-matching rules below.
  - `sqlite3` from stdlib.
    `tomlkit` for both reading the config and the write-back API (3.3.1): it round-trips comments and formatting so a hand-edited file survives UI edits, and stdlib `tomllib` is 3.11+.
  - Do NOT use `pyserial-asyncio` (unreliable on Windows).
  - Serial I/O: one blocking reader thread per port pushing into the asyncio loop via `loop.call_soon_threadsafe`.
    - The writer path is guarded by a lock (writes are small); thread lifecycle is tied to attach/detach.
- All three console scripts run their `main()` through one stdlib-only stdio wrapper (`_stdio.py`), so no startup failure is invisible.
  - Needed because a GUI-subsystem interpreter (`pythonw.exe`, which uv can pick as a tool venv's base when a vendored runtime is first on PATH) gets no console on Windows.
    `sys.stdout`/`stderr`/`stdin` are `None`, print output vanishes, and any library that probes the stream dies with a traceback that also vanishes.
    With no console there is no CTRL_C_EVENT, so the process cannot be stopped from the terminal that launched it.
  - The wrapper attaches or creates a console and points the null streams at it.
    - It installs a console ctrl handler so Ctrl-C reaches the main thread as SIGINT, and falls back to devnull only when no console can be had.
  - Any surviving startup crash is written as a traceback plus interpreter report to a crash file in the data dir alongside the pid file (3.2).
  - `mcuscoped` also writes a startup log there; a start that never serves (the capture will not open, the bind fails) rewrites it as `failed to start` with the exit code and a one-line reason.
    - A start whose host:port pid record names another live process (the winner of a start race) keys its startup and crash logs with its own pid as well, so it cannot overwrite that daemon's.
  - It is a no-op on POSIX beyond the crash file.
- Device strings are passed to `serial.serial_for_url`, so `COM7`, `/dev/ttyACM0`, and URLs like `socket://127.0.0.1:9000` (simulator, remote serial) all work.
  - The API is unauthenticated, so device strings from the network are restricted to bare paths and the `socket://` / `rfc2217://` / `sim://` schemes.
  - Other `serial_for_url` schemes (notably `spy://...?file=`, which opens an arbitrary file for writing) and any `?` query options are rejected, and per-line writes are capped at the 255-byte limit.
- The default bind is `127.0.0.1`. Default port `8558`, overridable in config and by `MCUSCOPE_URL` for clients.
  - Loopback clients are never authenticated; the local machine is the trust boundary.
    - The daemon is built for a single-user machine. On a host shared with other accounts, every local account has full control of it, device access through `POST /ports` included, and can bind 8558 first to stand in for it.
  - A web page the operator visits shares that boundary, so the daemon enforces a **same-origin guard**.
    - Any HTTP or WebSocket request carrying an `Origin` that does not match its own `Host` is refused (403 / close).
  - That blocks cross-site CSRF, cross-site WebSocket capture exfiltration, and DNS rebinding while leaving non-browser clients (the `mcu` CLI) unaffected.
    - A browser sends no `Origin` on a no-cors subresource load (`<img src>`, `<script src>`, `<iframe>`), and several GETs are not cheap (a session export writes a full copy beside the capture).
      A browser sends `Sec-Fetch-Site` only to a potentially trustworthy origin (HTTPS or loopback), so a loopback request with `Sec-Fetch-Site: cross-site` or `same-site` (another port on this host is same-site) is refused 403 too.
      A plain-HTTP load of a non-loopback address (the LAN address of a `0.0.0.0` bind) carries no `Sec-Fetch-*` header, so the guard does nothing there: the token is the bound, and without one such a page can still trigger a GET.
      The exception is a top-level navigation (`Sec-Fetch-Mode: navigate`) to `/` or `/ui/...`, so a link to the UI still opens it.
      The UI's own requests are `same-origin`, a typed URL is `none`, and non-browser clients send neither header.
  - Every response a route or guard produces carries `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'` (the plain-text 500 of an unhandled error does not, and has nothing to frame).
    A click inside a framed UI is a request from the daemon's own origin, which the same-origin guard passes, so framing is refused outright.
- **LAN access + token** (`--token`, env `MCUSCOPED_TOKEN`): binding a non-loopback address (e.g. `0.0.0.0`) is supported for LAN use.
  - The token is **runtime-only**: passed via the environment variable (preferred; not visible in the process list) or the `--token` flag.
    - It is deliberately **not** a config-file key, so the UI-writable config surface can never grant, change, or remove authentication.
  - When a token is set, every request or WebSocket handshake from a non-loopback client must present it.
    - Accepted forms: `Authorization: Bearer <token>` or `X-Auth-Token` header, or `?token=` query parameter (WebSocket only, since browsers cannot set WS headers).
    - An `Authorization` header with another scheme (a Basic-auth proxy's own) is ignored, and `X-Auth-Token` is read as if it were absent.
  - Failures get a 401 `{"error": ...}` envelope (WS: the handshake is refused with HTTP 403). Token comparison is constant-time.
  - Wrong-token attempts are rate limited per client address, an IPv6 client per /64 (the block one host is normally given): 10 failures within 60 s locks the address out for 60 s (HTTP 429 with `Retry-After`, WS handshake refused with HTTP 403, no comparison performed while locked).
    An online brute force is thus throttled to a rate at which any realistic token is unguessable.
  - Requests carrying **no** token do not count toward the lockout, and a correct token clears the address's failure record.
  - The failure records are capped at 1024 addresses; past that the oldest are evicted, live lockouts included, and the daemon logs one warning per episode (`token guard: N addresses with failed tokens; evicting the oldest, whose lockouts end early`).
  - The static UI files (`/`, `/ui/...`) are served without the token so the page can load and then prompt for it; all API and WS traffic is protected.
  - Clients pass it via `mcu --token` / env `MCUSCOPE_TOKEN`; the web UI stores it in localStorage after prompting.
  - Binding non-loopback **without** a token prints a loud startup warning (`mcu daemon start` repeats it on stderr, since it discards the daemon's stdout) and serves unauthenticated; do that only on a trusted network.
- User-supplied `match` regexes (`/lines`, `/wait`, `/assert`) are compiled with the **`regex` module, not stdlib `re`**.
  - They are evaluated off the event-loop thread on a **dedicated bounded pool** (with a private read connection for `/lines`); live `/wait` and `/assert` matching has a small pool of its own, so it never queues behind history reads.
  Both halves are load-bearing:
    - `re` holds the GIL for the whole of a backtrack, so off-loading alone is not containment.
    - A 7-character pattern such as `(a+)+$` froze the entire process, making this a remote denial of service wherever the daemon is LAN-exposed.
      `regex` releases the GIL while matching, so the pool separation becomes real.
    - `regex` accepts a `timeout=`, which genuinely interrupts a backtrack in progress.
      Matching is bounded twice: a per-`search()` ceiling (`MATCH_TIMEOUT_S`, small - no honest match on a 255-byte line comes near it) and a per-query budget (`MATCH_BUDGET_S`, generous - a legitimate scan of a multi-million-line capture must not trip it).
      Either alone has a hole: a per-call limit is unbounded across millions of rows, and a query budget alone lets one row spend all of it.
    - Exceeding either budget returns **400** with the standard `{"error": ...}` envelope.
      It is deliberately not a timeout result: `mcu wait` exit 2 already means "pattern valid, nothing matched in the window", and `mcu assert` never exits 2 at all, so a killed pattern must reach the caller as an error (exit 1).
      `/lines/export` runs its first page before sending headers, so a trip there is that 400 too; a trip on a later page can only cut the stream. The CLI exits `1` for a stream cut by a daemon that still answers `/status`, and `3` when it is gone.
    - The pool is separate from the default executor deliberately.
    - That one also joins the serial reader thread on detach and shutdown, and regex work sharing it would let a burst of slow patterns delay a detach.
    - `MAX_MATCH_LEN` bounds pattern length as a first gate only; it is not a defence, since 7 characters suffice to write a hostile pattern.

### 3.2 Responsibilities

1. Open and own one or more serial ports; auto-reconnect with backoff when a device disappears and reappears.
   - Device identity across replug: on Linux a port may be attached by its `/dev/serial/by-id/...` path, which follows the device to whatever port it enumerates on (the UI's "bind to this device" box); a plain `/dev/ttyACM0` opens whatever is on that port.
     - On either OS a port may instead specify `serial_number`, which the daemon resolves to a device via pyserial `list_ports` at each (re)connect attempt.
   - What a target sends before an open completes is discarded and not counted: pyserial clears its input buffer as the last step of the open, which on `socket://` can take the first lines of a peer that sends from the moment it accepts.
   - A local port is open to the daemon alone, on Linux as on Windows: two readers of one tty each get part of the bytes, and neither can tell.
     - Another program's open then fails with "busy", except as root; `mcu release` lends the port.
     - A port another program already has open is not opened (`open_failed`), and `disconnect_detail` names that program when the daemon may see it (its own user's processes). It is checked before the open, which would raise DTR.
     - A port is never left locked once nothing has it open: release, detach and stop unlock it, and after a kill the kernel does.
       The kernel's lock (`TIOCEXCL`) goes at the last close. If a program of root or another user has the port open too when the daemon is killed, the port stays busy until that program closes it.
       So it is not set on a pty, a Bluetooth `rfcomm` port or a serial console, which something else can keep open for good. Those take an advisory `flock` only, which MCUscope, esptool and other pyserial programs that ask for exclusive access respect.
     - One device takes one alias (3.4 `POST /ports`).
   - The backoff is presence-gated: while the device node is absent the daemon polls for it every 0.25 s (cheaply) and opens 0.15 s after it reappears.
     - A replug therefore reconnects within a fraction of a second instead of waiting out the grown interval.
   - The settle is there because a node can appear a moment before it is openable, and a reappearance resets the backoff to its minimum rather than continuing to double.
   - The doubling backoff, 0.5 s to 5 s, applies when the device *is* present but will not open (busy, permissions, udev rules still landing).
   - A connection that drops restarts it at 0.5 s only if it carried a byte or stayed open 5 s; one that opens and drops at once (a TCP bridge whose serial side is down) keeps doubling, since each round writes its connect and disconnect rows.
     - It also applies for transports with no presence test, i.e. `socket://`, `rfc2217://` and `sim://`.
   - "Present" is `os.path.exists` on POSIX and a match against the port enumeration on Windows (where `os.path.exists` cannot see a COM name).
     - For a `serial_number` port it is whether the enumeration resolves it.
   - Anything that cannot be tested without opening it counts as present, which is what puts plain backoff in charge.
   - Retries are **not** narrated line by line.
     - A disconnected episode records the loss once and the reason once (three distinct reasons at most, since a changed reason is news).
     - The reconnect records one row carrying the count of failed attempts behind it.
   - Retries repeat for as long as the device is away, so a row per attempt buries the capture in identical notices in exactly the state where it most needs reading.
     - The individual attempts go to the daemon log at debug level instead.
2.
   Split the RX byte stream into lines, classify each (`debug`, `resp`, `event`, and `marker` for a well-formed `!m`), timestamp on arrival, decode known events (CAN, plot, markers), and append everything to SQLite.
   Also log every TX line (`cmd` or raw `send`) and internal notices (`sys` channel: port opened/lost, `port X detached`, daemon start/stop) and annotations (`marker` channel: session boundaries, `POST /marker` from a client, and `!m` lines from firmware).
   Commits of received lines are held to one per 100 ms at any rate, since each commit rewrites every index's newest page.
   The first line after 100 ms without a commit is committed at once and those behind it together, so a row reaches readers up to about 200 ms after it arrives: a port hands the store one batch at a time, and a line can wait for the batch before it and then for its own.
   While a live `/wait` or `/assert` is open the interval is 10 ms.
   Nothing is held for a row its caller waits for (a command, a send, a marker, a session boundary), while a command waits for its response, or while a port has more lines queued than the batch it handed over.
   A port keeps at most 10,000 lines the capture has not taken yet; past that the oldest are dropped, counted in `rx_dropped` and announced by a `sys` row.
   A slow disk that holds one write up stops the whole daemon, but not the reading of the ports: after a stall over 0.25 s the bound is raised by what arrived meanwhile, up to 200,000 lines per port, and comes down by one line for every four stored, and to 10,000 above the lines still waiting.
   While more than 10,000 lines wait and the oldest is over 10 s old, a stall does not raise it: on a disk where every write takes that long, the queue would only grow.
   Opening an older capture builds any index it lacks before the daemon answers (about 2.5 s per million lines), logged as `building index <names>` and `built index <names> in <s> s`.
   `mcu daemon start` waits for the build rather than timing out, for up to 600 s of building (SPEC 4).
   - **Resets.** A tick more than 100 ms below the previous one of the same line type on the same port counts as a reset of the target (`resets`, 3.4), with one sys row: `port X: tick went back A -> B (target reset?)`.
     - The line types are `!p`, each `!ps` stream, each `!can` family tag, and `!m` with an `@tick`. They are compared apart: a `!can` tick is stamped at reception and printed later, a stream can send samples it buffered, and a hand-written `!p` may use another counter. After a reset every type starts again from its next line, so one reset counts once.
     - A wrap is not a reset: a counter of 16 or 32 bits that had time to reach its end since the previous tick (host time plus 1 s), and stands within 1 s plus 1 % of the elapsed time of where it would after wrapping. That allowance grows with the silence; past a quarter of the counter's range (16 bits: about 26 minutes) a wrap is no longer assumed.
     - A port gets at most one such row per second. Resets inside that second share the row at its end, which then ends `; N more since the last such row`, so the rows add up to the counter.
       A held-back reset is dated by its row: a session or `/assert` window that opens within that second counts it.
     - The last ticks are kept over a disconnect and over a release and reconnect of the same device, so a flash shows as a reset. They are not kept over a daemon restart.
     - The row is a question because ticks can mislead: in units other than milliseconds, from two counters printed on one line type, or garbled on the wire. A board that sends no ticks shows no resets, nor does one that restarts before its tick has passed the last value printed (a boot loop whose only ticked line is `!m @12 boot`).
     - Two can be missed: a reset seen when the tick happens to stand within that allowance of a 16-bit wrap, and one during a daemon restart.
3. Manage command sequence numbers and match responses: one in-flight command per port at a time (serialize with an asyncio lock; queue further commands).
   On timeout, mark the seq dead so a late response is logged but not delivered.
4. Serve the REST + WebSocket API below.
5.
   Enforce a retention policy: delete `lines` (and cascaded `can_frames` and `plot_points`) older than `retention_days` (default 10, so two successive weekends are always covered) on startup and hourly; `PRAGMA journal_mode=WAL`.
   - Age expiry is floored by `storage.min_sessions` (default 5): the lines belonging to the newest N *ended* sessions are never expired by age, however old they get.
   - Age alone is a poor measure of what is worth keeping: a board captured over a quiet fortnight would otherwise lose its only recorded run to the calendar.
     - So old data survives while there is little of it and expires only once newer runs have accumulated.
   - With fewer than N ended sessions recorded, all of them are protected. The floor keeps everything from the oldest protected session's first line to the newest ended one's last, lines captured between sessions included; lines before and after that span are not protected. `min_sessions = 0` disables it.
   - The running session is not protected: a daemon left running is one automatic session, so its lines older than `retention_days` expire like any others.
   - Each sweep that expires lines records a `sys` row `storage: expired <n> lines older than <local time>` and adds them to `/status` `lines_expired`, so a clock stepped forward cannot empty a capture without a trace.
   - Optionally also enforce a size cap, `storage.max_db_bytes` (default 0, meaning no cap), checked at startup and once a minute.
     - While live content exceeds it, trim the **oldest** lines until the capture is back under 90% of the cap, and record a `sys` row saying how many were lost.
   - The `min_sessions` floor does not hold against the size cap, which trims strictly from the oldest line up: first what precedes the protected sessions, then those sessions from their oldest line, then anything newer, the running session last.
     Trimming into protected sessions logs a warning. Sparing them would either suspend the cap silently, which is then no bound on disk use at all, or spend the run being captured now.
   - The cap is measured against live content (allocated pages minus the freelist), not the file size, because SQLite reuses freed pages rather than shrinking.
     - A file-size cap would keep reading "too big" after each trim and delete until the capture was empty.
   - Age retention is the primary bound; the size cap is an opt-in disk-space guard.
   - A capture on its way to filling its disk is warned about, and nothing is deleted for it.
     - Once a minute the daemon estimates the time until the disk is full, from the free space (freed pages in the file included), the rate lines came in, and what `retention_days` will delete meanwhile (from the age of the stored lines, at their average size).
       The rate is taken over every stretch of the last 2 hours and the soonest answer counts.
       A rate is projected at most 60 times the stretch it was measured over, so a flood is warned about within a minute or two and a steady stream within about an hour.
     - It warns when that is within 3 days, unless the size cap is reached first.
     - The warning is `disk_full_in_s` on `/status` (3.4), and one `sys` row a day while it lasts: `storage: the disk holding the capture will be full in about <time> at the rate the capture is growing (<n> MB free)`.
   - Both sweeps delete in committed chunks and count each chunk as it lands, so a sweep cut short (another process's write lock, a stop) still counts and records what it deleted; its row ends `; the sweep stopped early: <reason>`.
     A row that cannot be queued is folded into the next sweep's.
6. Own the capture database exclusively: exactly one daemon may write one capture.
   - `lines.id` is allocated by the daemon rather than by SQLite (which is what lets the writer insert a batch with one `executemany`), so two daemons on one file collide on the primary key.
     - The sequence only moves up: an id already handed out, to a client or inside a session's span, is not handed out again after the newest rows are deleted or a commit fails.
       A failed commit leaves a gap instead, across a restart too: the daemon records where the sequence stood (`meta` key `next_id`) with its next commit, at its one-minute check or at its stop, whichever lands first.
   - The listening port is not a sound guard for this: two daemons on different ports can share a `db_path`.
     - And uvicorn runs the app lifespan before it binds, so even the same-port case has already opened the database and written rows by the time the bind fails.
   - `mcuscoped` therefore takes an **OS lock** on `<db_path>.lock` before anything opens the capture, and holds it for the process lifetime.

   A lock, not a pid file, because the kernel drops it when the process exits however it exits: a crash, a `SIGKILL` or a power cut cannot leave one behind to be cleared by hand.
   The leftover `.lock` file is not a leftover lock.
   Two escape hatches cover what the kernel does not.
   Acquisition retries for ~2 s: the realistic stuck case is a restart racing its predecessor's shutdown rather than a crash.
   `mcuscoped --ignore-capture-lock` starts anyway with a warning, for a filesystem that does not implement locking (some network mounts).
   Refusal names the holding pid, host and start time, and points at the override.
   Byte 0 of the file is the lock target and holds a filler character; the holder's `{pid, host, started, db}` JSON is written from byte 1 on, outside the locked range.
   Windows fails reads *inside* a locked byte range, and a second daemon must still be able to say who holds it.

   Separately from the lock, the daemon probes every resolved bind address before uvicorn takes it and refuses to start when one is occupied, naming the address.
   This is ordering, not ownership: POSIX reports the collision by itself, but only from inside `uvicorn.run()`, which is after the pid record below is claimed, so a daemon doomed to fail the bind would take the running daemon's record on the way in and delete it on the way out.
   On Windows it is detection as well, since a bind can succeed against a listener that set `SO_REUSEADDR`; the probe sets `SO_EXCLUSIVEADDRUSE` there.

   Readers are deliberately unaffected: `sqlite3 capture.db`, a session export, or any other reader is safe under WAL and is never blocked.

   Another process on the capture is survived and announced:
   - A write lock held elsewhere (an unsaved edit in a database browser) holds writes, not the event loop.
     The writer waits at most 5 ms per attempt and retries the same batch with a backoff; `/status` `db_locked_since` is set for the episode, and when it ends a `sys` row records it: `storage: capture database locked by another process for <s> s from <HH:MM:SS>; writes were held meanwhile`.
     Lines the serial layer could not queue meanwhile are counted as dropped.
     A daemon stopped while the lock is held waits up to 5 s for its last rows and then exits without them, logging `capture <path> is still locked by another process; stopping without them: <n> rows not saved`; the next start then records the unclean stop below.
     The retention and size sweeps meet the same lock as part of that episode: a refused sweep is skipped without an error, an age sweep it put off runs on the next minute's check, and a check that finds the lock gone closes the episode with the same row.
   - A read held open elsewhere pins the WAL, which the size cap does not measure.
     Each minute the daemon runs a passive checkpoint; when two in a row leave the WAL past 64 MB it records once per episode `storage: another process is holding a read open on the capture; the WAL is <n> MB and cannot be checkpointed until that read ends`.
   - The capture is its file (device and inode), not its path.
     Each minute the daemon checks that `db_path` still names the file it opened, and runs the capture lock's own check; a read that would open the path is checked first.
     A file replaced while the daemon is opening it refuses the start, naming the capture.
     On a replaced or deleted file, or a failed check, capture stops for good: the writer stops (`writer_alive` false, every later line counted in `write_errors`) and `/status` `capture_error` says why.
     - Before any connection closes, the WAL is emptied into the old file, waiting up to about 1 s for open reads (the daemon's own or another program's) to end.
     - If a read outlasts that and the file at the path is no longer the capture, the capture's `-wal` and `-shm` are renamed to `<name>.stale-<YYYYmmdd-HHMMSS>`, so nothing is replayed into whatever file is now at the path.
     - If they cannot be renamed, `capture_error` contains `move <path>-wal and <path>-shm aside before restarting`.
     A restart then resumes capture.

   At start:
   - A capture SQLite cannot read fails the start with `capture <path> is unreadable (<sqlite error>): move it aside or set storage.db_path`; nothing past the file header is written.
   - One it cannot open for writing (write-locked by another process for the 5 s it waits, read-only, a directory) fails the start with `cannot open capture <path>: <sqlite error>`, and a disk too full for the first row with `cannot write capture <path>: <reason>`.
     On a full disk both add that a purge needs about 10 MB free first: SQLite writes before it frees anything, so a purge fails there too.
     Each is one line and exit 3: a daemon that cannot record does not start, where one already running waits a write lock out.
   - When the capture's newest lifecycle row is `daemon start` (the previous run never wrote `daemon stop`: a kill, a crash, power loss), a `sys` row records `previous run ended without a clean stop after line <id> (<local time>); lines in flight were lost`.
   - On POSIX a new capture is created 0600, which its `-wal` and `-shm` take on, and missing parent directories 0700; existing files and directories keep their modes.
   - `config.toml` and the update-check cache are created the same way (0600, directories 0700) and are replaced with the mode of the file they replace.
7.
   Record its own pid so `mcu daemon stop` can find it however the daemon was started: one file per bind address under `platformdirs.user_data_dir("mcuscope")`, named `mcuscoped-<host>-<port>.pid` and holding the pid as ASCII decimal.
   - The record is written by `mcuscoped` itself, not only by `mcu daemon start`, so a bare `mcuscoped` is stoppable (on a windowless Windows interpreter that is the only stop path there is).
   - It never overwrites a record naming a live process, and is removed on exit, including on `SIGTERM`, only while it still names this process.
   - On POSIX a `SIGHUP` (a closed terminal) is handled as `SIGTERM`, with the same graceful shutdown; an ignored `SIGHUP` (`nohup`) stays ignored.
   - On Windows, closing the console window a daemon runs in gets the same graceful shutdown, within the roughly 5 s Windows allows: on a console close the wait for in-flight requests is capped at 3 s (5 s otherwise), so the stop completes inside it.
   - It is a locator, not a lock: the single-writer guarantee is the capture lock above, and a daemon that loses the claim race runs unrecorded rather than stealing the record.
   - `docs/ARCHITECTURE.md` holds the race rules.

### 3.3 Configuration

Config lives at `platformdirs.user_config_dir("mcuscope")/config.toml` (`~/.config/mcuscope/config.toml` on Linux, `%LOCALAPPDATA%\mcuscope\mcuscope\config.toml` on Windows); the default db path uses `platformdirs.user_data_dir("mcuscope")`.
`MCUSCOPE_CONFIG_DIR`, `MCUSCOPE_DATA_DIR` and `MCUSCOPE_CACHE_DIR` each name that directory outright when set to a non-empty value, ahead of platformdirs and on every platform.
`mcuscoped --config PATH` (or env `MCUSCOPED_CONFIG`) selects a different file, which is how multiple setups are kept; the flag wins over the variable.
`--host ADDR` and `--port N` override `server.host` and `server.port` for one run without touching the file, which is what a systemd unit or a second bench daemon uses.
`--open` opens the web UI in the default browser once the server is up, `--sim` runs the bundled simulator in-process (section 7), and `--version` prints the version and the interpreter.
On the client side, `mcu daemon start` waits up to 20 s for the daemon to answer; `MCUSCOPE_START_TIMEOUT` (seconds, floored at 0.5) overrides that for a cold or network filesystem.

A named file (`--config` or `MCUSCOPED_CONFIG`) that does not exist is refused, so a mistyped name cannot run silently on the defaults and the user's real capture: `mcuscoped` prints `mcuscoped: no such config file: <path>` on stderr and exits 1, and `mcu daemon start` refuses the same way before spawning anything.
`mcuscoped --config ""` is refused for the same reason; an empty `MCUSCOPED_CONFIG` counts as unset.
At startup the daemon prints the config file it read, or that the default file was not found and defaults apply, and the capture database path.

All keys optional; a missing default file is valid (defaults, no ports), so a first run needs no setup beyond starting the daemon and opening the UI:

```toml
[server]
host = "127.0.0.1"      # bind 0.0.0.0 for LAN access (set a token!)
port = 8558

[storage]
db_path = ""            # default: <platformdirs user_data_dir("mcuscope")>/capture.db
retention_days = 10     # two successive weekends
max_db_bytes = 0        # 0 = no size cap; when set, the oldest lines are trimmed
min_sessions = 5        # newest N ended sessions never expire by age; the running one does (0 = age only)
auto_session = true     # open a session per daemon run, so the floor above has runs
                        # to protect even when nobody names one by hand

[[ports]]
alias = "board"                          # name used by clients
device = "/dev/serial/by-id/usb-STM..."  # or COM7, /dev/ttyACM0, socket://127.0.0.1:9000
# serial_number = "066BFF3..."           # alternative to device: resolve via USB
                                         # serial number at each (re)connect,
                                         # stable on both Linux and Windows
baud = 115200
autoconnect = true
# identify = false      # skip the connect-time `ping` for firmware that is not a monitor
# eol = "lf"            # line ending appended to outgoing lines: none | lf | crlf

[update]
check = true            # ask PyPI once a day whether a newer release exists (3.6);
                        # MCUSCOPE_UPDATE_CHECK=0|1 overrides this, config file or not

[plotjuggler]
enabled = false          # stream decoded plot points to PlotJuggler over UDP (3.7)
dest = "127.0.0.1:9870"  # host:port of PlotJuggler's UDP server (9870 is its default)
```

The access token is **not** a config key (see 3.1); a `server.token` key found in the file is ignored with a warning pointing at `MCUSCOPED_TOKEN`.
An unrecognised key or section is ignored, and warned about by name with a spelling suggestion where there is one - never refused, since the write-back path preserves unknown keys so a file written by a newer version still round-trips.
Every loader warning for the file the daemon started with is logged once at startup and served as `config_warnings` on `GET /status` (3.4); reading or saving the config later does not repeat them.

Value rules the loader enforces:

- Bounds:
  - `server.host` non-empty after stripping, with no whitespace or control character inside and encodable by IDNA (no empty label, none over 63 characters); anything else warns and binds `127.0.0.1`, since an empty host binds every interface.
    `--host` and `PUT /config/server` share the check and refuse.
  - `server.port` 1..65535.
  - `storage.db_path` without a character below 0x20; one refuses the start, since the default would be another capture.
  - `storage.retention_days` >= 1.
  - `storage.max_db_bytes` 0 (no cap) or >= 1048576.
  - `storage.min_sessions` >= 0.
  - `ports[].baud` >= 1.
  - `ports[].alias` matching `[A-Za-z0-9][A-Za-z0-9_.-]{0,31}`.
  - `ports[].eol` one of `none`, `lf`, `crlf` (default `lf`); any other value warns and keeps the default, like every other out-of-range port key.
  - `plotjuggler.dest` a non-empty `host:port` with port 1..65535 in plain ASCII digits; the host is a hostname or address literal, an IPv6 literal bracketed (`[addr]:port`).
- TOML types are not coerced.
  - A value of the wrong type in `[server]`, `[storage]`, `[update]` or `[plotjuggler]` fails the load and the daemon refuses to start, naming the file and the key.
  - The same mistake inside a `[[ports]]` entry warns and keeps that key's default, except where the default is the dangerous answer: a non-string `alias`, an out-of-range `baud`, and a non-bool `autoconnect` or `identify` skip that entry instead.
- A value of the right type but out of range warns, falls back to the **default**, and the daemon starts.
  - Falling back rather than clamping, because both out-of-range keys that matter govern deletion.
    - A `retention_days` clamped to 1 would delete nine days of capture the value was written to keep, and a sub-1 MiB `max_db_bytes` clamped to the floor still trims to 90% of it.
    The default is the only value that deletes nothing the operator did not ask to delete.
  - The 1 MiB cap floor is the loader's, not just the write-back API's: a hand-edited file is exactly the path that never sees the API's validation, and the same constant governs both.
- A `[[ports]]` entry with no alias, an invalid alias, neither `device` nor `serial_number`, or a `device` the network API refuses (3.1: a scheme outside the allowlist, `?` options) is skipped with a warning.
  Types are settled before that last check, so a wrong-typed `device` is nulled first and then skips the entry, rather than passing the check as truthy and becoming a port that retries on nothing for the daemon's lifetime.
- The file is read as UTF-8 and a leading byte-order mark is tolerated (PowerShell's `Out-File -Encoding utf8` writes one).
  A `db_path` beginning with `~` is expanded against the user's home directory.
  A relative `db_path` resolves against the directory of the config file it was read from, not the daemon's working directory, so a restart from anywhere opens the same capture; `/status` `db_path` and the startup banner report the absolute path.
  `db_path = ":memory:"` is SQLite's in-memory database: nothing is kept past exit.

Ports attached/detached at runtime via `POST /ports` / `DELETE /ports/{alias}` remain ephemeral; persistence is explicit, via the config endpoints below (the UI's attach dialog offers "Reconnect automatically when MCUscope starts", and `mcu attach` a `--save`, that simply also updates the saved ports list).
Both turn `autoconnect` off on every other saved alias of the same device (by-id links and serial numbers looked up in `GET /devices`, URLs not compared; the CLI also resolves any other link, a by-path or udev one, when the daemon is on its machine), since the start attaches the first of two and refuses the rest.
`mcu daemon restart` restores them, as it restores `--sim`: it reads the attached ports before the stop and attaches after the start those the config did not (section 4).
A port whose device the config now attaches under another alias counts as attached by the config; one whose entry was removed from the config is attached again until it is detached.
A crash, a reboot, or `stop` then `start` still loses them.

#### 3.3.1 Config write-back API

The daemon can edit its own config file so the whole setup is drivable from the UI, while the file stays hand-editable:

- Saving is **read-modify-write**: the current file is re-parsed with `tomlkit` at save time and only the affected keys are changed.
  - The result is written atomically (temp file + `os.replace`) with the parent directory created if needed.
    A config path that is a symlink stays one: the file it names is replaced. A failed write removes its temp file.
  - Comments, ordering, and unknown keys elsewhere in the file survive, including hand edits made while the daemon is running.
    A key the section lacks is added after its last one, so a comment standing above the next header stays there.
  - `PUT /config/ports` updates each `[[ports]]` table in place, matched by alias, so its unknown keys and comments survive; the list takes the body's order, a new alias appends a table and an omitted one drops its table.
    Comments above a `[[ports]]` header move with that table, and those above a dropped one stay, over what follows it.
    An entry the loader skipped (3.3) stays in the file unchanged, after the listed ones: `GET /config` never showed it, so its absence from the body asks for nothing. Listing its alias updates that entry instead.
    Of a repeated alias only the entry the loader read is kept.
    An inline `ports = [{...}]` array is rewritten as `[[ports]]` tables: its keys survive, its comments do not.
- The endpoints validate at least as strictly as the loader (alias grammar, device or serial_number required, bounds on port, baud, retention, cap and session floor).
  - The UI can therefore never write an entry the loader would skip.
  - `retention_days` (>= 1), `min_sessions` (>= 0) and `max_db_bytes` (0 or >= 1048576) take the loader's bounds, upper ones at 2^63-1 (one set of constants in `config.py`), so a value the file holds never makes a save of another storage field fail.
  - Several bounds are deliberately tighter than the loader's:
    - `host` 1..255 characters, `db_path` at most 1024, `plotjuggler.dest` 1..255.
    - `baud` 1..100000000.
    - `eol` one of `none`, `lf`, `crlf`; anything else is a 422, where the loader warns and defaults.
    - At most 64 saved ports, of which the daemon attaches at most 32 at once (3.4 `POST /ports`); a port's `device` at most 512 characters and `serial_number` at most 128 (422), the bounds `POST /ports` applies too.
    - A character below 0x20 in `db_path`, a port's `device` or its `serial_number` is a 400: tomlkit would write it as an escape no TOML 1.0 reader accepts.
  - Every other integer parameter of the API, query or body, carries an upper bound too, and an out-of-range value is a 422: id-like fields at 2^63-1 (the SQLite INTEGER range), millisecond windows at 10^15, `decimate` at 10^9.
    `since_id`, a cursor that may sit below every row, is bounded below at -2^63 as well.
    - A Python int has no width, so an unbounded one raised OverflowError at the float conversion or the SQLite bind: a 500 with a traceback for the caller's own bad input. Parameters the API documents as **clamped** (`limit`) stay clamped.
  - An interactive UI should refuse nonsense; a hand-edited file is held to the looser loader bounds above so an out-of-range value degrades to a warning rather than to a daemon that will not start.
- Saved config vs running state: edits take effect live where possible (`retention_days`, `max_db_bytes`, `min_sessions`, `auto_session`, and the ports list on next attach).
  - `server.host`, `server.port`, and `storage.db_path` only apply on restart.
  - Responses and `GET /config` carry `restart_required: true` whenever a restart would apply a saved value; the UI shows a persistent "restart to apply" badge.
    - `db_path`: the saved one names another file than the running one.
    - `host` and `port`: the saved value is neither the running one nor the one the file held when the daemon started. A `--host` or `--port` override therefore raises nothing by itself: the file is as it was, and a restart the same way would change nothing.
  - The daemon does not restart itself.
- **Revision**: `GET /config` carries `revision`, the hex sha256 of the file's bytes (`""` when the file does not exist).
  - Every `PUT /config/*` body accepts an optional `revision`; one that no longer matches the file is refused with 409 `config file changed since it was read; reload it and try again`, and nothing is written or applied.
  - Without `revision` there is no check (older clients, `mcu plotjuggler --save`): last writer wins.
  - The comparison and the write are one step against the daemon's other config writers, and every successful save returns the new `revision`.
- **Write protection**: `PUT /config/*` requests from non-loopback clients are refused with 403 when no token is set, even though the rest of the API serves unauthenticated in that mode.
  - Config write includes the bind address and a file path, so it is held to a higher bar.
  Loopback clients are always allowed; with a token set, the normal token rule applies.

`GET /config` : The **saved** config (the file), not runtime state:

```json
{"path": "...", "exists": bool, "revision": "hex sha256" | "",
 "server": {"host":..., "port":...},
 "storage": {"db_path":..., "retention_days":..., "max_db_bytes":..., "min_sessions":..., "auto_session":...},
 "update": {"check": bool},
 "plotjuggler": {"enabled": bool, "dest": "host:port"},
 "ports": [{...}],
 "token_set": bool, "restart_required": bool}
```

Never includes a token value.

`PUT /config/server {host, port}` / `PUT /config/storage {db_path, retention_days, max_db_bytes, min_sessions, auto_session}` / `PUT /config/update {check}` / `PUT /config/plotjuggler {enabled, dest}` : Update one section; each body also takes the optional `revision` above.
Returns `{"ok": true, "restart_required": bool, "revision": "..."}`.
A non-zero `max_db_bytes` below 1 MiB is refused, so a mistyped cap cannot trim a capture to nothing the moment it is saved; the loader holds a hand-edited file to the same floor, warning and keeping the default.
Turning `auto_session` on mid-run opens a session immediately, unless one is running; turning it off leaves the running one to close normally, since ending it early would fragment the run for no benefit.
`update.check` applies live in both directions (`restart_required` is always false): switching it off stops the next request being made, switching it on resumes on the cached schedule.
`PUT /config/plotjuggler` writes the file only and never touches the running stream; runtime state is `PUT /plotjuggler`'s job (3.7), so "save as default" and "apply now" stay two deliberate acts (`restart_required` is always false).
With `enabled: true` the dest must pass the check `PUT /plotjuggler` applies when it enables (it resolves, to a unicast address), or it is a 400: saved, it would come back from a restart as a stream that is off.
A dest saved with `enabled: false` is grammar-checked only.

`PUT /config/ports {revision?, ports: [{alias, device?, serial_number?, baud?, autoconnect?, identify?, eol?}]}` : Replace the saved ports list.
An omitted `identify` or `eol` keeps the saved value for that alias (the settings dialog shows and sends both), so a body that omits `eol` cannot reset a hand-written `eol = "crlf"`.
Returns `{"ok": true, "restart_required": false, "revision": "..."}` (ports apply live; the daemon does not auto-attach on save).

### 3.4 REST API

All request/response bodies are JSON.
Errors carry an appropriate HTTP status plus `{"error": "message"}`, and no other shape:

- **400**: a request the handler rejects.
- **413**: a request body over 64 KiB, refused on its `Content-Length` before any of it is read, or once the bytes received pass the cap, however the body is framed.
- **422**: a field outside its declared type or bound (the message names the field and the value, quoted up to 80 characters), a body field the endpoint does not declare, or a query parameter the route does not declare (`chans: unknown query parameter`). A string holding a lone UTF-16 surrogate (`"\ud800"`) is one too, in any field.
  The message lists at most five errors, then `; and N more`.
- **401** / **429**: the token guard.
- **409**: a config save naming a `revision` the file no longer has (3.3.1).
- **403**: the Host and same-origin guards and the loopback-only endpoints.
- **503**: the capture's subscriber cap is reached, too many session exports are in progress, the capture has failed (`capture_error`), another process holds its write lock and the request would send to a board, or the daemon is shutting down.
  A read of stored lines still running when the capture fails or the daemon shuts down is cut short and answers so too, and so does a session export or bundle still waiting or being built when the daemon stops.
  An export already streaming (`/lines/export`, `/can/frames`, `/plot/export`) has sent its 200: its connection closes without the final chunk, so the client sees a broken download and not a short file.
- **500**: an unhandled fault.

400 and 422 are distinct classes and a client may branch on them: a 422 is never a request the daemon could serve later.
A client value an error names (a port, a session reference, an undeclared field or parameter) is echoed whole up to 80 characters; a longer one is cut to its first 80 and followed by `... (N characters)`.
Every response, errors, 404s, streamed exports and the `/ws` accept included, carries `X-Mcuscope-Version: <daemon version>`; a client refuses a daemon whose response has no such header or names a version older than the client requires.
A daemon that `mcu daemon start` spawned also carries `X-Mcuscope-Start-Id: <id>` on each of those, guard refusals included: the random id that start handed it in `MCUSCOPED_START_ID` (4).
A value other than 16 to 64 lowercase hex digits is ignored with a startup note, and nothing is echoed.
It is sent unauthenticated, like the version: a fresh random value per start that nothing accepts as input, so it grants nothing.
Unknown fields and parameters are refused rather than dropped: a misspelled `session` or `timeout_ms` would otherwise be answered over a window the caller did not select, and a newer client's field would vanish against an older daemon.
`/ws` (whose `?token=` the token guard reads), the root redirect `/` and the static UI are exempt.
Body types are strict: `true` is not the integer 1 and `"yes"` is not a boolean; a JSON integer still fills a number field.
Query and path parameters hold the same line: an integer is ASCII digits (a leading `-` only on `since_id` and `decimate`), a number ASCII decimal with an optional exponent, a boolean `true`, `false`, `1` or `0`; anything else (`+2`, ` 3 `, `1_0`, `yes`) is a 422 `<name>: must be ...`.
The non-finite words (`inf`, `nan`) pass the grammar to the time bounds' own 400 below.
Times in queries are either absolute unix seconds (float) or relative via `last_ms`.
A client that disconnects before its answer to `/lines`, `/can/*`, `/plot/series` or `/sessions` stops the read behind it.

Every request is checked against a **Host allowlist** before it reaches a route: the `Host` header must name an IP literal (the unspecified `0.0.0.0` or `::` only when the daemon is bound to it), `localhost` (or `localhost.localdomain` / `ip6-localhost`), or the address the daemon was configured to bind.
Anything else is 403.
This is the DNS-rebinding defence, and it runs whether or not an `Origin` is present, because a rebound page's same-origin requests send none, so the `Origin`-vs-`Host` comparison of 3.1 cannot provide one.
Both refusals carry the same message, `cross-origin request refused`.
A daemon reached by a hostname it was not configured to bind therefore refuses every request: behind a proxy, or under a `.local` name, set `server.host` to that name.

`timeout_ms`, and `/assert`'s `min_window_ms`, are capped at **300000** (5 minutes) wherever they appear; larger is a 422.
A long soak is watched with repeated calls rather than one held request, so a stalled client cannot hold a port's command lock or a subscriber slot indefinitely.

`GET /status` : Daemon and port health:

```json
{"version": ..., "pid": n, "ppid": n, "uptime_s": ..., "now": ts, "db_path": ..., "config_path": ..., "config_warnings": ["..."], "db_size_bytes": ...,
 "db_content_bytes": n, "db_max_bytes": n, "disk_free_bytes": n | null, "disk_full_in_s": s | null, "lines_trimmed": n, "lines_expired": n, "write_errors": n, "write_error_detail": "..." | null,
 "db_locked_since": ts | null, "capture_error": "..." | null, "db_read_error": "..." | null,
 "writer_alive": true, "ws_dropped": n, "capture": "hex", "session": {...} | null,
 "update": {"latest": "0.2.0", "available": true, "checked_at": ts, "url": "..."} | null,
 "plotjuggler": {"enabled": bool, "dest": "host:port", "target": "addr:port" | null},
 "ports": [{"alias": "board", "device": ..., "serial_number": "0672FF3" | null, "baud": ..., "eol": "lf",
            "identify": true, "connected": true, "held": false,
            "disconnect_reason": "connecting" | "manual" | "no_device" | "open_failed" | "read_error" | null,
            "disconnect_detail": "[Errno 13] ..." | null,
            "resolved_device": "/dev/ttyACM0" | null, "description": "STLINK-V3PWR" | null,
            "lines_rx": n, "lines_tx": n, "rx_bytes": n, "last_rx_ts": ts | null, "rx_idle_s": 0.4 | null,
            "rx_pending": {"bytes": n, "text": "uart:~$" | null} | null, "rx_dropped": n, "rx_replaced": n, "plot_name_refused": n, "plot_undecodable": n, "can_undecodable": n, "resets": n,
            "write_failures": n, "last_write_error": "Write timeout" | null,
            "last_write_error_ts": ts | null, "write_failing_since": ts | null,
            "target": "charger" | null}]}
```

`now` is the daemon's wall clock (unix seconds, the clock row `ts` is stamped with); a client measuring a row's age uses it rather than its own clock.
`config_warnings` lists the loader's warnings for the config file the daemon started with (3.3), plus a configured PlotJuggler stream that startup could not enable (`plotjuggler: cannot enable for '<dest>': <reason>`), `[]` when there were none; it does not follow later edits to the file.
`update` is the release check (3.6), null until a check has succeeded (disabled, offline, or too soon after start).
`plotjuggler` is the running state of the UDP plot stream (3.7), which the config file may disagree with.
`session` is the running session (including the daemon's automatic one, distinguished by its `auto` flag) or null when none is open.
`db_size_bytes` is disk usage (database plus its `-wal`).
`db_content_bytes` is live content, allocated pages minus the freelist, and it is the figure `db_max_bytes` is enforced against.
SQLite keeps freed pages for reuse rather than returning them all at once, so the two differ after a trim and comparing the wrong one makes a working cap read as broken.
`db_max_bytes` is the size cap in force (0 = none) and `lines_trimmed` counts the oldest lines it has removed.
`disk_free_bytes` is the free space on the disk holding the capture, null when it cannot be read.
`disk_full_in_s` is the estimated time until the capture has filled that disk, null while that is more than 3 days off (3.2).
`lines_expired` counts the lines the retention sweep deleted for age (`retention_days`).
`db_locked_since` is when another process began holding the capture's write lock, null while no row or sweep has met such a lock; captured lines wait meanwhile.
`capture_error` says why the store stopped writing (the capture file replaced or removed, or its lock lost), null while it writes.
`db_read_error` is why SQLite refused the reads this answer needs (an I/O error, say), null when it did not: of `db_content_bytes` and `session`, the one it could not read is then 0 or null, and every other field still holds.
`rx_bytes` counts every byte a port read, ending in a line or not, and like `lines_rx` it survives a re-attach.
`last_rx_ts` is when the last one came and `rx_idle_s` how long ago that was (measured without the wall clock), both null until this attachment reads one.
`rx_pending` is what arrived since the last line ending, once no byte has come for 1 s or it is longer than a line (2.1): `bytes`, and `text`, the text after the last CR that has any, in its last 80 characters, without terminal codes, null when that is not printable ASCII or was discarded over the byte cap.
It is not captured: no row holds it until its line ends.
A port that shows no lines is thus quiet (`rx_idle_s` grows), at a prompt (`text`), or probably at the wrong baud rate (`bytes` without `text`).
A port's `device` is the device string it was attached with; a port attached by `serial_number` reports the device that serial number resolved to once it has connected, and the serial number until then.
`device` is the string the port was attached with; `resolved_device` is the port it landed on (a by-id path resolved to its `/dev/ttyACM*`, otherwise the same string) and `description` pyserial's description of it, both null until the first connect and kept across a disconnect.
`serial_number` is the serial number a port was attached by, null for a device attach.
`disconnect_reason` says why a port is down and is null while it is connected; a port whose first open attempt has not completed reports `connecting`.
`manual` is a port closed by `POST /ports/{alias}/disconnect` and not retrying (`held`).
`no_device` is the device node, or the serial number, not present on the host: the board is powered off, unplugged, or still enumerating.
`open_failed` is a device that is present but whose open raised: another process holds it, or permissions (udev rules still landing).
`read_error` is a link that dropped mid-session.
`disconnect_detail` is the failure's own text (the OS's or pyserial's), replaced with the reason; null while connected, held, or before the first attempt has resolved.
`mcu status` shows the reason in brackets after the state (`disconnected (no_device)`), with the detail after an `open_failed`, and the web UI carries it in the port chip's hover.
Unlike the `sys` rows above it is not latched: the next retry's outcome replaces it, so a link that dropped and is now unplugged reads `read_error` and then `no_device` within one retry interval.
`rx_replaced` counts received lines that carried a byte above 0x7F (2.2), and `plot_name_refused` the plot lines (`!p`, `!ps`) refused past the per-port plot name cap (2.5).
`plot_undecodable` counts the `!p`, `!pd` and `!ps` lines that did not decode (2.5).
`can_undecodable` counts the `!can` lines that did not decode (3.5); they are stored as events all the same.
`resets` counts the times the board's tick went back (3.2), which a reset of the target does.
`rx_dropped` is the running count of received lines a port could not capture: shed under back pressure (SPEC 3.2 drop-oldest), over the line cap, refused by the store, or cut off mid-line by a disconnect or detach.
`write_failures` is the count of consecutive writes that failed (timeout, closed handle, cut short), `write_failing_since` when that streak began, and `last_write_error`/`last_write_error_ts` the most recent failure, which stay on record after the streak; the next write that lands ends the streak, as does a disconnect.
A port whose RX keeps flowing while every write times out (an ST-LINK VCP after a target power cycle) is `connected` on every other field; `mcu status` shows such a port as `DEGRADED` with the streak, and a failed `/cmd` names the streak in its message from the second failure on.
`eol` is the line ending this port appends to everything sent to it unless a request names its own (3.4 `/send`).
`target` is the `<name>` from the `OK monitor 1 <name>` answer to the one `ping` the daemon sends on every connect, null until it answers or when the firmware is not a monitor.
A port configured with `identify = false` is never pinged (the raw escape hatch of 3.4 for firmware that speaks something else); the ping holds the port's command lock for at most 1 s, so a command issued at the moment of a reconnect waits that long.
The probe names the board behind a debugger that moves between boards; the exchange is captured as ordinary `cmd`/`resp` rows and a `sys` row `port <alias> target: monitor 1 <name>`.
`write_errors` counts the lines the store refused (one of the cases in `rx_dropped`) from the store's side across every port, so one failure moves both counters and they must not be summed.
`write_error_detail` is why the last of them failed (`commit failed: database or disk is full`), null while there is none.
Either non-zero means the capture has holes.
`writer_alive` is false when the store's single writer task has exited: nothing is being captured at all and every write now fails immediately, which no counter shows.
`ws_dropped` is the client side of the same question: rows a slow WebSocket subscriber missed (`/ws`).
The capture still holds them, so unlike `rx_dropped` and `write_errors` it is recoverable by re-fetching.
`capture` is the identity of this capture's id space; see `/ws` below for what changes it and what a client does about it.
`pid` is the serving process itself, which is what a fallback kill must target: the recorded pid can be a launcher shim's instead (Windows venv launchers spawn the interpreter as a child).
`ppid` is its parent: on Windows a venv launcher shim spawns the interpreter as a child, so the pid `mcu daemon start` spawned and recorded is the serving daemon's `ppid`.

`POST /shutdown` : Ask the daemon to shut down gracefully (lifespan runs: ports stop, the automatic session closes, the store is flushed).
Returns `{"ok": true}` and exits shortly after.
Loopback clients only (403 otherwise, token or not): stopping the daemon is a local operator action.
This is `mcu daemon stop`'s primary channel; it exists because Windows has no graceful signal that crosses console boundaries, so a REST call is the only clean stop that reaches a detached daemon there.
Servers embedding the app without wiring a shutdown callback (tests) answer 400 instead.

`GET /plotjuggler` / `PUT /plotjuggler {enabled, dest?}` : Read / set the **runtime** state of the PlotJuggler UDP stream (3.7); the saved config is untouched.
Both answer the resulting `{"enabled": bool, "dest": "host:port", "target": "addr:port" | null}`, which is how a client that omitted `dest` (keep the current one) learns what it kept.
`target` is where datagrams go, the address `dest` resolved to (`[::1]:9870` for `localhost:9870` on a host preferring IPv6), and null while the stream is off.
`PUT` is held to the same non-loopback bar as `PUT /config/*` (403 without a token), because it names the address capture data is sent to.

`GET /ports` / `POST /ports {alias, device?, serial_number?, baud=115200, eol="lf", identify=true, held=false}` / `DELETE /ports/{alias}` : List, attach, detach.
`POST` is held to the same non-loopback bar as `PUT /config/*` (403 without a token), because a device string can name a network destination (`socket://`, `rfc2217://`) that the daemon's serial traffic would then flow to.
One of `device` or `serial_number` is required (400 otherwise); `serial_number` is resolved to a device through pyserial `list_ports` (3.2).
`alias` must match `^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$`, and `baud` is 1..100000000, `device` at most 512 characters and `serial_number` at most 128 - the bounds `PUT /config/ports` enforces (3.3.1), so an entry the config loader would reject cannot be attached live either.
Any bound violated is a 422; a character below 0x20 in `device` or `serial_number` is a 400, as on `PUT /config/ports`.
Attaching with an existing alias replaces that attachment (this is how a baud change is done).
At most 32 ports are attached at once, released ones included; a new alias past that is a 400 `too many ports attached (max 32)`, and at startup a `sys` row and a log line for each configured port past it.
A device already attached under another alias, a released one included, is a 400 naming that alias, and changes nothing.
By-id links, serial numbers and the case of a COM name are resolved first; URLs are not compared.
An attach or reconnect that keeps the alias's own device is never refused for this: two aliases can come to mean one device after a replug, and then the second to open reports `open_failed` and retries.
The config's ports at startup are compared as written for the same reason; `mcu daemon restart` attaches the others through this endpoint, so of two such aliases it reports the second as failed.
The list answers `{"ports": [...], "stored": ["b2", "board"]}`: `stored` names every port with stored rows, attached or not (sorted, the daemon's own port `""` excluded), which a `port=` filter still accepts; it is `[]` while the capture cannot be read, so the attached ports are listed all the same.
`identify: false` skips the connect-time `ping` (3.2), as in the config.
`held: true` attaches without opening the device even once, the state `POST /ports/{alias}/disconnect` leaves; `mcu daemon restart` uses it for a released port, which a flasher may be using.
Attach returns `{"port": {...}}` before the first open attempt has resolved (`disconnect_reason` `connecting`); detach returns `{"ok": true}`, or 400 for an unknown alias.

`POST /ports/{alias}/reconnect` : Re-attach the named port with its own stored parameters (device/baud/serial_number), tearing down the old reader and retrying immediately - skips the reconnect backoff after e.g. replugging a device.
Returns `{"port": {...}}` like attach; 400 for an unknown alias, and 400 when the alias was detached, re-attached or disconnected while the reconnect was under way (none of those is undone).

`POST /ports/{alias}/disconnect` : Close the port and stop retrying, keeping the attachment: its status reads `connected: false, held: true`, and `reconnect` resumes it with the same parameters.
Held is in memory only: a daemon started afresh opens every configured port.
`mcu daemon restart` keeps it, passing the held ports to the new daemon in `MCUSCOPED_HELD_PORTS` (JSON: `aliases`; `names`, their devices and serial numbers; `open`, aliases that shared one of those and were not held) so that a configured one is not opened either, under its old alias or a new one.
Another alias of the same device (compared as `POST /ports` does) that is waiting for it to come free is released with it, or it would take the device from the program it is lent to; `also_released` names those.
One `sys` row records the disconnect of each.
Returns `{"port": {...}, "also_released": [...]}`; 400 for an unknown alias.

`GET /devices` : Enumerate candidate serial devices on the host via pyserial `list_ports`: `{"devices": [{"device": "/dev/ttyACM0" | "COM7", "by_id": "/dev/serial/by-id/..." | null, "description": "...", "vid_pid": "0483:374B" | null, "serial_number": "066BFF3..." | null}]}`.
Feeds the UI attach dialog and future CLI completion.

`GET /config` / `PUT /config/server` / `PUT /config/storage` / `PUT /config/update` / `PUT /config/ports` : Read and edit the saved config file; see 3.3.1.

`POST /send {port, line, eol=null}` : Write one raw line with no seq management, logged as chan `cmd`, seq null.
Returns `{"ok": true, "line_id": n}`, the id of that stored row: the `since_id` anchor for reading what the board answered.
A line that went out but whose row was refused, or is not stored within 1 s, answers `line_id` null and `not_recorded`, the reason: the board has it, so it is not to be sent again. The row is still stored if the capture recovers.
While another process holds the capture's write lock (`db_locked_since`), `/send`, `/break`, `/cmd` and the `send` of `/wait` and `/assert` answer `503 {"error": "the capture is locked by another process since HH:MM:SS; nothing was sent"}`; `repeat_ms` alone goes on writing.
`POST /marker`, `POST /sessions`, `POST /sessions/stop` and `DELETE /sessions/{id}` are refused in the same way when the lock is still held 0.5 s after the request, the text after the `;` saying what was not done (`no marker was stored`).
They look for the lock themselves, so they are also refused under one that has held up no row yet: `db_locked_since` is null then, the text gives no `since`, and a send still goes out.
A marker the lock catches on its way in is not lost: after 1 s it answers a 503 that ends `the marker is queued and is stored once it is released`.
This is the escape hatch for non-monitor firmware.

`port` may be omitted on a write (`/send`, `/break`, `/cmd`, and the `send` of `/wait` and `/assert`) only when exactly one port is attached, connected or not.
With several attached it is a 400 `port is ambiguous; specify one of: <aliases>`, whichever of them is connected: a board power-cycling must not hand its commands to another.

`eol` is the terminator appended to the line: `"none"` (nothing), `"lf"` or `"crlf"`; `null` uses the port's own setting (`ports[].eol`, default `lf`).
Any other value is a 422.
The same field is accepted by `/cmd`, and by `/wait` and `/assert` for their `send`.
The line body itself may still not contain CR or LF, and must be 7-bit ASCII; every other control character passes, so `POST /send {"line": "\u0003", "eol": "none"}` puts a bare Ctrl-C on the wire.
The stored `cmd` row records the body without the terminator, whichever ending was used.

`POST /break {port, ms=250}` : Hold the TX line in break for `ms` milliseconds; 1..2000, outside that a 422.
A port that is not connected is a 400, as `/send` is, and a transport that cannot send a break (a `socket://` link) is a 400 too.
A break the transport fails to send is a 400 `port <alias> break failed: <reason>`, including a USB adapter unplugged before its reader notices (on Windows the Win32 break results are checked, since pyserial discards them).
One `sys` row records it as `port <alias>: break <ms> ms`.
Returns `{"ok": true}`.
Its use is Linux magic SysRq over a serial console (break, then one character sent with `eol` `none`) and bootloaders that a break drops into.

`POST /cmd {port, cmd, timeout_ms=1000, eol=null}` : `cmd` is the command text WITHOUT `>` and seq (e.g. `"i2c rd 48 2"`).
The daemon assigns a seq, sends, and waits for the matching response or timeout.
Returns:
  ```json
  {"status": "ok" | "err" | "timeout",
   "seq": 17,
   "data": "raw-token-string-after-OK",        // when ok, may be ""
   "err_code": 5, "err_name": "nack", "err_detail": "...",   // when err
   "latency_ms": 12.3,
   "line_id": 12345,                            // lines.id of the response row, null on timeout
   "rx_lines": 12, "rx_bytes": 340, "ever_answered": false,   // when timeout
   "not_recorded": "the capture is locked ..."}  // only when the command or its answer has no row (yet)
  ```
The answer is returned whether or not the capture could store it; `line_id` is null when the response row is the one missing.
A lock taken after the command went out can keep the lines received since from being read: at the timeout that is a 503 saying the command was sent and its answer cannot be read.
One command is in flight per port. A command waits up to 4 s for the one before it and is then refused unsent: `400 {"error": "port <alias> is busy with another command; nothing was sent"}`.
`latency_ms` runs from the write to the arrival of the response line, and on a timeout to the timeout; the time the row took to commit is not in it.
On a timeout, `rx_lines` and `rx_bytes` count what the port sent while the command waited, and `ever_answered` says whether a well-formed response has arrived on it since the daemon started or the alias was attached to another device.
A command still waiting when the daemon stops answers `503 {"error": "daemon is shutting down; the command was cut short"}` (CLI exit 3); the command may already have reached the target.

`GET /lines?port=&chan=&match=&since_id=&since_ts=&until_ts=&last_ms=&id_to=&limit=100&order=desc&data=1&context=0` : Query the capture.
`match` is a Python regex. It matches a line when it matches `raw` as captured, or `raw` with its colour (SGR) sequences removed (`ESC [`, then any of `0-9 ; :`, then `m`).
So `^<err>` finds a line the firmware printed in red, and a pattern that names the escape still matches. Stored text and output are unchanged.
The same rule holds for every user pattern: `/lines/export`, `/wait` and `/assert`.
`chan` may repeat.
`data=0` leaves out the plot and CAN data lines: `event` rows whose first space-separated token is `!p`, `!pd`, `!ps`, `!can` or `!can1` to `!can9`.
Every other row stays, and the default keeps them all.
Returns `{"lines": [{"id":, "ts":, "port":, "dir":, "chan":, "seq":, "raw":}, ...], "truncated": bool}`.
`match` is bounded by `MAX_MATCH_LEN` (200 characters; longer is a 400), and by the size `regex` expands it to: counted repeats multiply through their nesting and siblings add, and past 100,000 it is a 400 `match regex too large: repeats expand to N (max 100000)` (`\d{65535}` is legal).
A pattern is compiled off the event loop, and in one dialect everywhere: `\d \w \s \b` are ASCII (as in the web UI's JavaScript), so `\d` does not match `٣`.
An inline `(?u)` or `(?L)` contradicts that dialect and is the pattern's 400.
`limit` is clamped to **0..1000** from above; a negative value is a 422 (it can only be an arithmetic slip, and an empty page with `truncated: true` would be a page with no cursor).
`limit=0` returns no rows: that is how a follower asks for "no backfill, stream from here".
The CLI (`mcu lines`, `mcu tail`, `mcu log export`) pages past the cap by walking `id_to` downwards, so any `--limit` is honoured and `log export` writes every matching row by default.
`truncated` still reports whether rows exist beyond those returned, so it is true for a non-empty window at `limit=0`.
`context=N` (0 to 100, else a 422) adds up to N rows before and after each match, as `grep -C` does.
  - It needs `match` (400 `context needs match`). Every other filter and window bound chooses the context rows as well, so nothing outside them is shown.
  - `limit` then counts matches, and `limit` x (2N + 1) may not pass 21000 (a 400 naming the largest `limit`).
  - Each row gains `match`, true when the pattern matches it, and `group`, a number counting up in time. Matches whose context overlaps or touches share a group, and no row is repeated.
  - `truncated` means more matches exist. One of them can already be in view as another match's context, with `match` true but without context of its own.

`GET /can/frames?port=&bus=&id=&last_ms=&since_ts=&until_ts=&since_id=&id_to=&limit=100&format=json` : Decoded CAN view.
Returns `{"frames": [{"line_id":, "ts":, "port":, "tick_ms":, "bus":, "can_id":, "ext":, "rtr":, "dlc":, "data_hex":}, ...], "truncated": bool, "next_since_id": n}` - the `truncated` and `limit` contract of `/lines`, but under its own key, because the rows are frames and not lines.
`next_since_id` is the highest line id the answer covers (the newest line when the answer was read, capped by `id_to`, never below `since_id`), read in the same snapshot as the frames: a follow resumes from it, so a port that sends no frames costs each poll only what is new.
`id` accepts hex like `0x1A3` or `1A3`.
`bus` is 1 to 9 (422 otherwise) and is always present in a row, since a machine reader wants a fixed shape; the "bus 1 unmarked" rule of 2.4 is for the wire and the human-readable CLI output only.
`id` also accepts a comma-separated list (`0x100,200`); an element that does not parse or is out of range is a 400 naming that element, and an empty element (`100,`) is a 400 saying `empty can id in list`.
An element can be an inclusive range (`200-2FF`), of standard and extended ids alike, as a single id is; a reversed one is a 400 naming it, and so are more than 100 ranges.
`format=csv` streams the same selection as CSV instead: header `time,id,ts,tick_ms,bus,can_id,ext,rtr,dlc,data,port,frame`, ascending by line id, every matching frame (`limit` is ignored, as an export has no cap - see `/lines/export`).
`id` is the line id, `can_id` is decimal and `ext`/`rtr` are 0/1, so the CSV carries the JSON row's values unchanged.
`frame` is the id and payload in candump's notation (`123#1E05`, `0000018A#2F`, `400#R8`): a spreadsheet reads the bare hex in `data` as a number (`1E05` as 100000, `00112233` as 112233) and leaves this one alone.
`time`, the first column of every CSV the daemon writes, is `ts` as local time, `YYYY-MM-DD HH:MM:SS.mmm`; `ts` stays the exact value.
`format=candump` streams it as a `candump -L` log, which can-utils, python-can and SavvyCAN read: `(<ts, 6 decimals>) can<bus> <frame>` per frame, media type `text/plain`, extension `.log`.
  - The times are host times, so frames that arrived in one serial burst share one; the CSV's `tick_ms` has the board's.
  - The format cannot say which board a frame came from, so without `port=` it is a 400 when the capture has several ports.

`GET /can/ids?port=&bus=&last_ms=&since_ts=&until_ts=&since_id=&id_to=&session=&limit=1000&gap_ms=` : one row per CAN id in the window.
Returns `{"ids": [{"port":, "bus":, "can_id":, "ext":, "count":, "period_ms":, "last_id":, "last_ts":, "rtr":, "dlc":, "data_hex":}, ...], "truncated": bool}`, the most recently seen first; two rows differ in port, bus, id or standard/extended.
`count` is the frames of that id in the window; `last_id`, `last_ts`, `rtr`, `dlc` and `data_hex` are its newest frame's, with `last_id` that frame's line id.
`period_ms` is the median gap between the ticks of its newest 21 frames, so one missed frame or one long silence does not move it; a backwards tick is skipped, and it is null without two usable ticks.
`gap_ms=N` (0 to 10^15) adds three fields to each row, over every frame of the window: `max_gap_ms`, the longest gap between the ticks of two successive frames of the id; `max_gap_ts`, the `ts` of the frame that ended it (both null without two usable ticks); and `gaps_over`, how many gaps were longer than `N` ms.
A backwards tick is a restart, not a gap; a gap while the port was disconnected counts, since the tick ran on.
`limit` is clamped to 0..1000, and `truncated` is true when more ids exist.
Every frame in the window is counted, so a read still running after 10 s is stopped and answered 400, asking for a shorter window.

`GET /lines/export?format=text|jsonl|csv` plus every `/lines` filter (`port`, `chan`, `match`, `since_id`, `since_ts`, `until_ts`, `last_ms`, `session`, `id_to`, `data`) : the capture as a downloadable stream.
Every matching row, ascending by id, streamed a page at a time; no `limit` and no row cap.
`text` is the rendering `mcu log export` writes (`<hh:mm:ss.mmm> <chan>| <raw>`, and `<hh:mm:ss.mmm> [<port>] <chan>| <raw>` when no `port=` is given and the attached ports and the ports with stored rows together number more than one (the daemon's own rows: `[-]`); each line boundary inside `raw` shown as `\xNN`/`\uNNNN`), `jsonl` is one `/lines` row object per line, `csv` has header `time,id,ts,port,dir,chan,seq,raw`.
When the first and last line of the window (whatever `chan`, `match` or `data` leave out) fall on different local dates, every `text` line starts with the date too: `<yyyy-mm-dd> <hh:mm:ss.mmm> ...`.
`mcu log export` follows the same rule, judging the lines it kept when `--limit` is given.
Media types are `text/plain`, `application/x-ndjson` and `text/csv`; any other `format` is a 400 naming the three.
An empty window is a 200: nothing at all for `text`/`jsonl`, the header alone for `csv` (so the file still parses).
`jsonl` is the faithful format: `raw` carries exactly what the row holds.
RFC 4180 quoting applies to every csv cell, and so does the spreadsheet-formula guard (a leading apostrophe on `=`, `+`, `-`, `@`, tab or carriage return), `raw` included: a csv is opened in a spreadsheet, and `raw` is the largest device-controlled text in it.
A formula character after a `;`, a tab or a line break inside a cell is guarded the same way: a reader whose list separator is `;` or tab starts a cell there whatever the quoting.
Only `dir`, a vocabulary the daemon writes (`-` on sys and marker rows), is left unguarded.
The first page is read before the headers are sent, so a `match` that exceeds its budget there is a 400 (3.1).

`GET /plot/channels?port=&limit=1000` (9.2) lists at most `limit` channels, clamped to 0..1000.
Past it the most recently sampled stay, still in name order, and `truncated` is true.

`port=` on `/lines`, `/lines/export`, `/can/frames`, `/can/ids`, `/plot/channels`, `/plot/series`, `/plot/history`, `/plot/export`, a retrospective `/assert` and `/marker` must name an attached port or one that some stored row carries; anything else is a 400 `no such port: X`.
A mistyped alias would otherwise scope the answer to nothing, which reads like a quiet board; a detached board's history stays addressable.
An empty `port=` on these names the daemon's own port `""` (its sys and marker rows), not every port.
A `port=` filter on a read also returns the daemon's own rows (port `""`); `/wait` and `/assert` judge only the named port's rows.
While the capture has failed (status `capture_error` set), a read that reaches the store answers 503 with the cause (`GET /ports` excepted).

`POST /wait {port, match, timeout_ms=2000, send=null, eol=null, chan=null, since="now", since_id=null, repeat_ms=null, fresh_ms=null}` : The key AI primitive.
Optionally send `send` first: if `send` looks like a monitor command (client sets `send_mode`: `"cmd"` or `"raw"`, default `"cmd"`), route it through the seq machinery.
Then block until a line matching regex `match` (optionally restricted to channel `chan`) arrives with `lines.id` greater than the position captured at call start (or than `since_id`), or timeout.
Without `since_id` the window holds what was received from the call on: a line the port had received before it, or a row the host had written, is not a candidate even when the capture stores it after the call (a commit can wait 100 ms, a locked capture longer). With `since_id` every line after that id is one, whenever it was received.
Only rows the target sent (`dir` `rx`) are candidates unless `chan` names a channel, whose rows are then candidates whoever wrote them (`cmd` for the host's tx rows).
The host's own rows (tx rows, and the `-` rows: markers the host wrote and sys notices) describe the stimulus, not the response: the call's own `send` is stored inside its window, and a pattern that also matches the command text would otherwise match the command itself.
The same rule decides what `/assert` judges and counts, live and retrospective.
Returns `{"status": "match" | "stale" | "timeout" | "send_failed", "line": {...} | null, "waited_ms": ..., "cmd_result": {...} | null, "dropped": n, "trimmed": bool, "before": {...} | null, "sends": n, "send_failures": m}`.
A `cmd`-mode `send` that waited behind another client's command (see `/cmd`) starts the window when it gets its turn, so `timeout_ms` counts from there and what was received while it waited is no candidate (same for `timeout_ms` and `min_window_ms` on a live `/assert`); refused as busy, it is the same 400 and nothing was sent.
A `cmd`-mode `send` answered `err` or not at all ends the call at once as `send_failed`, `line` null and the answer in `cmd_result` (`{"status": "disconnected"}` when the port disconnected before it): the stimulus never happened, so a match would answer a question nobody asked.
`sends` and `send_failures` are always present: writes that succeeded, and writes that failed, on this call's send path (0 and 0 when nothing was sent).
`eol` and `send_mode` apply to `send`; either given without it is a 400 (`eol applies to send; set send too`, `send_mode applies to send; set send too`) rather than a setting silently unused (same on `/assert`).
A daemon that stops while the call is parked answers `503 {"error": "daemon is shutting down; the wait was cut short"}` (same on `/assert`), which the CLI maps to exit 3; any other 503 (the subscriber cap) exits 1.
One that is parked when the capture fails ends with a 503 of the `capture_error` (same on `/assert`).
A call arriving after shutdown began answers `503 {"error": "daemon is shutting down; no new watch can start"}`; a match committed before shutdown began is still answered `match`.
Not a 200 timeout: the window was never run to its end, and "the board stayed silent" is a different verdict from "nobody was listening".

A client that disconnects ends the call, here and on `/assert`, `/cmd` and `/send`: nothing is sent for one already gone when the daemon gets to its request, `repeat_ms` stops writing, a command still waiting for another one's answer is not sent, and a command already sent is seen through to its answer or timeout.
Closing only the sending half of the connection counts as disconnecting.

  `repeat_ms` resends `send` every N ms until the match arrives or the window expires, for intercepting a bootloader's short autoboot window.
  It requires `send` and `send_mode: "raw"` (400 otherwise: a monitor command carries a seq and is not something to spray), and 10 <= `repeat_ms` <= `timeout_ms` (400 naming the bound).
  The match watch is armed before the first write, as it is without it.
  A failed write is **not** fatal: the call is normally started before the target is powered, so "port is not connected" and write timeouts are counted in `send_failures` and the loop continues to the next tick.
  Only the first write that succeeds is stored as a tx row (chan `cmd`, seq null), or the next if the capture refuses that row; the rest would bury the capture the wait exists to read.
  A write counts in `sends` once it is written, whether or not the row could be stored, and the repeats do not wait for the row.
  A `send` the port cannot encode (embedded newline, non-ASCII, over the line limit) is the same 400 it is without `repeat_ms`, checked before the first write rather than counted as a full window of failures.
  Concurrent repeats on one port are not serialized against each other beyond the port's write lock: each writes at its own period, and the interleaving on the wire is the caller's to arrange.
`since` has exactly one defined value, `"now"`; any other value is a 400 rather than a silently different window.

  `since_id` starts the window after that line instead of at the call: the stored lines above it are searched first, oldest first, then the live ones, and no line between the two is missed or seen twice.
  It is for an event that may be over before the call is made, such as the boot after a flash: take the id from `POST /marker` before it.
  The same field on `/assert` does the same for a verdict.
  - The search of the stored lines has the match budget of `/lines`, not `timeout_ms`; lines that arrived meanwhile are still judged after it.
  - It does not combine with `send` (400): a line older than the send would answer for it. `/send` returns the `line_id` to use.
  - An id above the newest line is a 400: a purge of the newest lines frees their ids, and no new line may pass such an id for hours. `since="now"` given beside it is a 400 too.
  - `trimmed` is true when the lines straight after `since_id` are gone (retention, the size cap, a purge): a `timeout` then does not prove the line never came. A purge of a later range is not looked for. An id of 0 or less asks for whatever is stored, and is never `trimmed`.

  `fresh_ms` (1 to 300000, here and on `/assert`) refuses a match that says nothing about the window: a line the board repeats anyway, such as a periodic status, would answer for the `send` within one period.
  - The line that matched counts only if no line of its port matched the same pattern in the `fresh_ms` before the window opened. Otherwise the status is `stale`, and `before` is the newest such line.
  - It looks back once the match is in, over the same rows the window judges (`chan`, `dir` `rx`), so the call waits no longer and the `send` goes out either way. Give it more than the line's period.
  - Only stored lines are seen: one that was lost, or sent while the port was disconnected, is not.
  - On `/assert` it covers every `expect`, whose entries carry `before`, and turns only a `pass` into `stale`: a verdict that fails anyway is not looked back for.
  - It needs a live window, does not combine with `since_id`, and on `/assert` needs an `expect` (400 each).

  Both `/wait` and `/assert` also report `dropped`: rows the live feed shed for that request while a match was running.
  The scan happens off the loop, so the capture keeps broadcasting during it, and a burst past the subscriber queue drops the oldest, which can be the very line being waited for.
  A non-zero `dropped` means the window has holes: a `timeout`, or a `forbid` that did not match, has not been judged over what it claims to cover, and the caller should retry rather than treat it as a negative result.
  `/wait` judges what had been received by its timeout, as a live `/assert` does (see its `gaps`), and counts the lines not stored within 500 ms of it in `dropped`.
  A `/wait` that ends as `timeout` also counts there the received lines its window lost before storage (`rx_dropped`'s causes, in the named port or in any without one, `chan` `cmd` and `sys` exempt), and with `since_id` each notice of such a loss after that line.
  Not a partial line that a disconnect cut off, which every reset can leave.
  A row stored while its port still held lines received before the window opened cannot be placed yet; one still in that state when the call answers is counted in `dropped` as well (both endpoints).
  A scan still running 1 s past the window's end is abandoned and its rows are counted in `dropped` too, so a call answers near its own deadline however busy the matcher is.

`POST /assert {port, expect=[], forbid=[], timeout_ms=0, min_window_ms=0, send=null, send_mode="cmd", chan=null, session=null, last_ms=null, since_id=null, allow_empty=false, allow_dropped=false, expect_reset=false, fresh_ms=null}` : One pass/fail verdict over a capture window.
Where `/wait` answers "did this line appear?", this answers "did this run pass?": several conditions at once, negative ones (`forbid`) included, reduced to a single result a caller can branch on without reading the log.
At least one pattern is required; each is bounded by `MAX_MATCH_LEN` (200 characters) and the expansion bound of `/lines` (100,000; a 400 naming the pattern past either), and `expect` and `forbid` together by 16 patterns per call.
The bound is on the total, and violating it is a 400 that says so (over 16 in one list alone trips the field bound first and is a 422).
It is a total because each pattern costs one query retrospectively, or one search per line live, and that cost is per call rather than per direction.

  Two modes.
  With `timeout_ms = 0` the assertion is **retrospective**: already-stored lines are judged, scoped by `session` (an unknown name is an error here, not an empty scope that would vacuously satisfy every `forbid`), `last_ms`, `port` and `chan`.
  Each pattern becomes one bounded `raw REGEXP ?` query that stops at its first hit, so cost scales with the pattern count, not the window size.
  With `timeout_ms > 0` it is **live**: the window opens at call time, optionally sends `send` first, and judges rows as they are stored.
  As on `/wait`, what was received before the window opened is not judged or counted, and a loss among those lines is not one of its `gaps`.

  The mode selectors are exclusive, and a field belonging to the other mode is a `400` rather than being ignored: `session` and `last_ms` require `timeout_ms = 0`, `send` and `min_window_ms` require `timeout_ms > 0`.
  `since_id` (as on `/wait`) goes with either: it narrows a retrospective scope to the lines after that one, and a live window then judges those stored lines before the live ones. `min_window_ms` still counts from the call.
  Accepting one silently would answer over a window the caller did not select while the verdict still reads authoritative - and a verdict is the one response nobody re-reads the log to check.

  A live window closes as soon as every `expect` has matched - absence cannot be proven early, so `forbid` is judged over whatever window actually elapsed, and an assertion with no `expect` runs the full timeout.
  `min_window_ms` decouples the two by holding the window open for a stated span after the expectations are met ("boot within 20 s, and stay clean for at least 10"); without it the `forbid` verdict silently covers only the time the expectations happened to take.
  It requires `timeout_ms` and may not exceed it.
  A matching `forbid` ends the window immediately: the verdict is already decided.

  A `send` in `cmd` mode that is answered `err` or times out fails the assertion at once: the stimulus never happened, and a forbid-only window would otherwise pass for nothing.
  One whose link drops before the answer does not, unless `chan` is `cmd` or `sys` (a 400): it was sent, `cmd_result` is `{"status": "disconnected"}`, and the window is judged with that disconnect in it.

  A window that checked no lines (a silent board, a scope that selects nothing) is `empty`, not a `pass` every `forbid` holds vacuously over; `allow_empty: true` judges it as `pass`/`fail` like any other.
  `checked_lines` counts only the rows `/wait`'s rule makes candidates, so a marker or a sys notice in a silent board's window leaves it `empty`.
  A window that checked no lines while `dropped` is non-zero stays `empty` whatever `allow_empty` says: lines came and nothing judged them, which is not a quiet window.
  A window that checked lines while `dropped` is non-zero is `incomplete`: a shed row may have held a forbidden or the expected line.
  So is a window the capture itself lost lines of, listed in `gaps`, whether or not it checked any:
  - Received lines dropped before storage inside it (`rx_dropped`'s causes), in the named port or in any port without one.
    Live, the counters are compared across the window. A stored window reads the drop sys rows (2.2), placed by the line ids they name (by its own id, a row from before they named any), and the losses no row records yet.
    A loss between a session's end and the next one's start is in neither. An episode counts for every session it spans, whichever of its lines were lost.
    A stored verdict covers what had been stored or lost when the call was made. In a window up to the newest line, lines received and not stored yet are a gap (`port X: N lines received in the window not stored in time to be judged (<why>)`) while another process holds the capture's write lock, or once the first of them has waited over 500 ms; a line on its way for less, as on any busy port, is in neither.
    A live one covers what was received from when it opened (without `since_id`), and one that ends by the clock what had been received by then: it waits up to 500 ms for the lines still on their way to the capture, and a line received later is not judged. Lines not stored in that time (`port X: N lines received in the window not stored in time to be judged (<why>)`) are in `gaps`.
    One that ends at its last `expect` covers what was stored then.
    `chan` `cmd` and `sys` are exempt: only the host writes those rows.
  - A `session` whose first line is gone: retention, the size cap or a purge took its oldest lines. With `since_id` inside the session, the lines straight after that id are what is checked instead, and only where the window's other bounds take them in.
  - A disconnect: a port that was not open for part of the window, since what the board sent then was never seen. A release, a re-attach or a detach inside the window counts like an unplugged board, and so does a daemon that was not running.
    - The text gives how long, or says that the port was not back when the window ended. There is one text per port.
    - A port already down when the window opened counts from there, one attached a moment earlier and not open yet included. In a stored window a port that was detached, or not attached yet in that daemon run, does not: its part begins when it opens. One attached before the window and still not open then does, a released one that `mcu daemon restart` brought back included, for as long as that daemon runs; only its memory holds that.
    - A window over the whole capture begins at the oldest stored line, so a disconnect from before a purge is not in it.
    - Without a named port, one that was down throughout is left out, unless no port was up. Named, it counts.
    - Live, the ports' own record is used. A stored window reads the sys rows (2.2, `daemon start`, `daemon stop`), and that record for what no row says yet. Where trimming took the rows from before a daemon restart in the window, the port is taken to have been open. One case is missed: a purge of only the rows that show it (`purge --session`, an id range), on a port that then sent nothing until the restart.
    - `chan` `cmd` and `sys` are exempt here too.
  `expect_reset: true` accepts a planned reset: a board whose own USB is the serial port disconnects at every one.
  - It accepts one disconnect in the whole window, over all the ports judged, which begins inside the window and ends within 10 s. Any other leaves every one a gap: a second, one already under way at the start, a daemon that was not running, a port that is not back.
  - A partial line that the accepted disconnect cut off is part of it and no gap. Every other loss counts as before.
  - What the board sends between coming back and the port reopening (3.2: 0.15 s after its return is noticed, which takes up to 0.25 s, or about 0.5 s on Windows and for a port attached by serial number) is not seen. The answer lists the disconnect either way; firmware that waits for the port to be opened (DTR) before it prints loses nothing.
  - A live window whose expectations are met while such a disconnect lasts stays open until the port is back, the 10 s are over or the timeout.
  - It is a permission: a window with no disconnect is judged as without it.
  Two outcomes are decided anyway: a `forbid` that matched (`fail`), and no `forbid` with every `expect` matched (`pass`).
  `allow_dropped: true` judges it as `pass`/`fail` anyway (`gaps` is still reported).

  Returns `{"status": "pass" | "fail" | "empty" | "incomplete" | "stale", "reason": "..." | null, "expect": [{"pattern":, "matched": bool, "line": {...} | null, "before": {...} | null}, ...], "forbid": [...same shape without `before`...], "checked_lines":, "elapsed_ms":, "dropped":, "gaps": ["..."], "disconnects": [{"port":, "start_ts": 1.0 | null, "end_ts": 2.0 | null, "seconds": 1.0 | null, "expected": bool}, ...], "resets": n, "cmd_result": {...} | null}`.
  `reason` says why a verdict is not the patterns' own: `send answered ERR <code> <name> <detail>`, `send got no response in <timeout_ms> ms`, `no lines were checked in the window`, `no lines were judged: N dropped unjudged`, `already there in the <fresh_ms> ms before the window: <patterns>`, the `gaps` texts, or `N lines were dropped unjudged; retry, or set allow_dropped` (joined with `; ` when both apply).
  `cmd_result` is the `/cmd`-shaped result of a `cmd`-mode `send`, as on `/wait`, and null otherwise.
  `disconnects` lists every time a judged port was not open in the window; `expected` is true for the one `expect_reset` accepted, and the others are in `gaps`. A null `end_ts` is a port that was not back; a null `start_ts` or `seconds` is not known.
  `resets` is how many times a tick went back in the window (3.2), on the named port or on every port without one: live from the counters, stored from the sys rows. It is reported and never changes the verdict.

`POST /marker {port=null, text}` : Insert an annotation row (chan `marker`, `dir` `-`).
`text` is 1..4096 characters, 422 outside that: it is bounded like a session note and not by the 255-byte device write cap (3.1), since nothing is sent to the device.
It is stored stripped of surrounding spaces (U+0020, 2.5) after line breaks fold to spaces; a text that is then empty is a 422 `must not be blank`.
`port`, when given, must satisfy the port alias grammar (400 otherwise): it is stored verbatim on the row.
Without the grammar check it was the hole through which unbounded text reached the capture past `text`'s own bound.
It must also name an attached port or one some stored row carries, as a read's `port` must.
A stored row is one line: CR and LF inside `text` (and inside any captured `raw`) are folded to a single space, or one row would export as two lines and be counted as two.
Returns `{"line_id": ...}`.

`POST /purge {session|before_ts|id_from/id_to|all, dry_run=false}` : Delete captured lines deliberately, rather than waiting for retention.
Exactly one selector is required.
Retention only ever truncates the oldest end of the capture; a purge removes exactly the span asked for, hole in the middle included.
`dry_run` reports the count without deleting: a purge is not recoverable, so the number has to be available before the delete and not only after it.
A `before_ts` more than 60 s in the future is a 400 naming `all` as the way to wipe everything: "older than T" with T ahead of now silently selects the whole capture, including the running session, and that is the one selector whose purpose is a bounded age (the 60 s covers clock skew).
A non-finite `before_ts` (JSON `NaN`, `Infinity`, `-Infinity`) is a 400 saying `before_ts must be a finite number`.
`before_ts` selects by time, not as an id range: every line stamped before it, wherever its id falls (ids follow commit order, which can differ from stamp order, see the time bounds below).
`id_from`/`id_to` report the lowest and highest id among them, and the delete takes no row above that `id_to`, so a line committed during the purge is not deleted outside the span reported.
Returns `{"deleted":, "id_from":, "id_to":, "dry_run":}`.
Deleting is chunked and commits per chunk, and freed pages are returned to the filesystem where the database was created with incremental auto-vacuum.
A purge cut short answers `purge stopped after deleting <n> lines: <reason>`, 503 for another process's write lock and 500 for the rest (a full disk); the chunks before it stay deleted.

`GET /sessions/{id|name}/export` : Download one session as a **standalone capture database**: same schema, ids preserved, the session row carried across.
The archive of a run is therefore queryable with exactly the same tools as the live capture instead of being a dead format.
It also carries the `!pd` rows in force as the session starts, the newest per port and sid within the 20000 line ids before it (2.5) for each port with a line in the session, so its first samples decode as they do in the capture.
Those rows keep their ids and lie before the session: a read of the session, its `lines` and its `trimmed` are the capture's, and only an unscoped read of the copy shows them. A daemon serving the copy expires them by age, as any line outside a protected session (3.2).
Built into a temp file with the live capture ATTACHed and read via `INSERT ... SELECT`, streamed, then removed - removed whether or not the download completed, since a cancelled one used to leave the copy behind.
Builds run on a pool of their own (2 at once, 2 more waiting); a request past that is a 503 `too many session exports in progress; try again shortly`, so a burst of downloads cannot hold up device writes or fill the disk with copies.
With `?wait=1` (on `/export` and `/bundle`) the request waits for a slot instead of the 503, with at most 8 waiting (4 per export worker); past that it is refused 503 `too many session exports waiting for a slot; try again shortly`.
A client that disconnects while waiting starts no build, and one that disconnects during its build abandons it: the build stops and its temp file is removed.
The web UI's `.db` download sends `wait=1`, since a browser download cannot show a refusal.
`?check=1` on `/export` answers what the same request would get now, without building anything: `{"ok": true}`, or the 400 or 503 it would be refused with (with `wait=1`, only the waiters' 503); the web UI asks before navigating.
The temp file is created in the directory holding the capture database (the file its path resolves to, symlinks followed), not the system temp directory: the copy is as large as the session, and `/tmp` is RAM on many Linux installs and world-writable on all of them.
It is named `mcuscope-session-<key>-*.db` (`mcuscope-bundle-<key>-*` for a bundle), `<key>` derived from that resolved path, the identity the capture lock uses, so two spellings of one capture share a key and a link retargeted between two starts does not.
A build whose request was cancelled removes its copy when it finishes, a daemon stop removes every copy still in flight, and startup removes any this capture's key names (a daemon killed mid-build) and nothing else in the directory.
`{id|name}` resolves as elsewhere (a name takes the newest match); an unknown reference, or a build that fails, is a 400.
The response is an `application/vnd.sqlite3` attachment named after the session, sanitized to a filename valid on every supported OS (Windows reserved device names included).

`GET /sessions/{id|name}/bundle` : Download one session as a **zip** (deflated): `capture.db` (the export above), `lines.txt` (the `/lines/export` text rendering, undecoded), one `plot_<port>_<sid>.csv` per port and stream in the session (wide, decoded through that port's definitions, every channel of that stream in definition order) plus `plot_<port>_adhoc.csv` in long format per port that sent ad-hoc points, `can.csv` when it carried frames, with a `can_<port>.log` (`format=candump`) per port that sent any, and `manifest.json` `{session, id, from_ts, to_ts, from_id, to_id, trimmed, daemon_version, lost, plots, files}`, `files` listing exactly the zip's entries.
`plots` describes each plot CSV: `{"file", "port", "sid", "channels": [{"name", "column", "type", "unit"}, ...]}`, a channel redefined during the session by its last definition; the wide CSV itself has no place for a unit.
`lost` is `{"<port>": {"notices": n, "first": "<sys row>"}}` for each port with received lines lost inside the session, and `{}` when there are none. Such a row can be stored after the session's end marker (2.2), where no other member shows it.
A loss with no sys row yet (its episode is still open, or the row is on its way) is listed with `notices` 0 and a `first` that says so.
`<port>` is the alias with anything outside `[A-Za-z0-9._-]` replaced by `_`, since a sid is unique only within a port (2.5).
Two ports that sanitise to the same text get `-2`, `-3` appended in the order the bundle meets them, so no two boards share a member name; the manifest lists the names as written.
The CSVs cover the session's whole id span; beyond it, `capture.db` holds only the definitions `/export` adds.
`manifest.json` also carries `from_id`/`to_id`, the id span **every** member covers: for a session still running that is narrower than the session, and is otherwise unrecoverable from the zip.
`trimmed` is the `/sessions` value: true when retention, the size cap or a purge took the session's oldest lines, so every member starts later than `from_id`, which stays the session's first id.
Every member covers that one span, and a purge or a retention sweep of it waits for a bundle in progress: the members are drained at different moments, so a delete landing between two of them would leave the zip disagreeing with itself.
A bundle joins those deletes only once it holds a build slot, so retention never waits behind a bundle queued for one.
Built into a temp file and streamed under the same rules as `/export` (the export pool and its 503, beside the capture, removed whether or not the download completed); an unknown reference is the same 400.
The response is an `application/zip` attachment named by the download naming rule, kind `bundle`.

`GET /sessions?limit=` / `POST /sessions {name, note}` / `POST /sessions/stop` / `DELETE /sessions/{id}?data=false` : Sessions name a span of the capture so one run can be queried and exported on its own.
A session is stored as an id range over the single capture timeline, not as a column on every line: nothing is written per row, existing captures need no migration, and scoping rides the primary key.
The cost is that sessions cannot overlap or nest - starting one closes the running one.
Starting and stopping each write a `marker` row, so a run's boundaries are visible in the terminal.
`GET` returns recent sessions with the number of lines still stored for each (retention can remove a finished run's lines, and it then reads as 0 rather than claiming rows that are gone) plus the running one.
`DELETE` forgets the label only; `?data=true` also deletes the lines it covers and reports `lines_deleted` (the field is always present, 0 when only the label went).
The two are separable on purpose: forgetting a mislabelled run must not destroy what was recorded, and destroying a recording deserves saying so.

  A session object is `{"id": n, "name": ..., "note": ..., "started_ts": ..., "ended_ts": ... | null, "start_id": n, "end_id": n | null, "auto": bool}`.
  List rows carry an extra `"lines": n`, the rows still stored in its span; the running session as reported by `active` below and by `/status` does not.
  `GET` returns `{"sessions": [...], "active": {...} | null}`, `limit` defaulting to 50 and clamped to 0..1000; `POST /sessions` returns `{"session": {...}, "closed": {"id", "name"} | null}` and `POST /sessions/stop` `{"session": {...}}`; `DELETE` returns `{"ok": true, "lines_deleted": n}`.
  `closed` is the named session this start ended, null when it ended none or an automatic one; it is decided with the start, so of several clients starting at once each session's end is reported to exactly one.
  `POST /sessions/stop` takes an optional body `{"id": n}`: a 400 that stops nothing when session `n` is not the running one.
  `POST /sessions` strips the name and refuses one that is then empty (422), as it does a name over 128 characters; names need not be unique.
  A name that would read as a session reference by id, all ASCII digits or `id:<digits>`, is refused too (422).
  Each listed session carries `lines`, the number still stored, and `trimmed`, true when its first line is gone (retention, the size cap or a purge took its oldest lines); `mcu session list` shows `(trimmed)`.
  `GET /sessions?name=<id|name>` returns just that session (an empty list when there is none), resolved server-side through the sessions name index like every other session reference.
  A client resolving a name must use it: the list is capped at 1000 rows and has no cursor, so paging cannot reach a session older than that.
  `DELETE` addresses a session by id alone and never by name, unlike `/export`, so a lookup for a missing id cannot land on a session merely named that number and delete its lines.

  **Automatic sessions.** With `storage.auto_session` (default on) the daemon opens a session named `auto-<local timestamp>` for its own run and closes it at shutdown, so "the newest N ended sessions" means "the newest N finished daemon runs" without anyone remembering to name one.
  A named session is not closed by shutdown: it belongs to the run on the bench, not to the daemon process, and a daemon that starts with one open resumes it (sys row `resuming session: <name>`) instead of opening an automatic one.
  While it stays open no automatic session is recorded for those daemon runs, and, like any running session, it is not protected by the retention floor (`min_sessions`) until it ends (3.2); `mcu status` shows how long it has been running.
  A daemon that starts with an *automatic* session left open (a crash) closes it at its newest row's id and time, with no end marker, whatever `auto_session` says.
  This is what makes `min_sessions` mean anything: the normal way to use MCUscope - daemon up, an agent issuing commands - names no sessions at all, so the floor would otherwise protect nothing.
  Sessions carry `auto: true|false`, and:

  - Starting a named session closes the automatic one; stopping the named one opens a fresh automatic session, so the capture is always covered by exactly one.
  - `POST /sessions/stop` reports "no session is running" when only an automatic session is open, and when the stop found nothing to close: two concurrent stops give exactly one 200, never a success envelope with a null session.
    It is not the caller's to stop - it belongs to the daemon run - and this keeps `session start` / `session stop` a matched pair.
  - An automatic session that recorded no device traffic is dropped when it closes.
    - No device traffic means only what the host wrote: `sys` rows, its own markers (`dir` `-`) and the commands it sent (`cmd`, including the connect-time `ping`); a firmware `!m` arrives on `dir` `rx` and does count, as does any response.
    A daemon started with no board attached is not a run, and a list full of those would bury the ones that are. Its lines stay; only the label goes.

  `/lines`, `/lines/export`, `/can/frames`, `/can/ids`, `/plot/series` and `/plot/export` accept `session=<id|name>` (a name resolves to the newest match).
  Here and wherever a session is named (`/assert`, `/purge`, `/sessions?name=`, the session exports), `id:<n>` is the session with that id and nothing else.
  A bare number is an id or, where no session has it, a name. An older capture can hold a session named with another one's id; that number is then a 400 naming both sessions and the `id:<n>` that reaches each.
  A reference that resolves to no session is a 400 saying `no such session: X`, as it already is on `/assert`, `/purge` and the session exports.
  It never widens to the whole capture, and it is not an empty 200 either: "this run captured nothing" and "you typed the name wrong" must not be the same answer.
  A session that exists and holds no lines is still a 200 with nothing in it.

`/lines`, `/lines/export`, `/can/frames`, `/can/ids`, `/plot/series`, `/plot/history` and `/plot/export` accept `since_id=<line id>`, an exclusive lower bound; it intersects every other bound given.
`/lines`, `/can/frames`, `/can/ids`, `/plot/series`, `/plot/history` and `/plot/export` accept `id_to=<line id>`, an **inclusive** upper bound: only rows at or below that line id are returned.
It exists so a client can fetch or export exactly what a paused surface shows, by recording the highest line id it had ingested at the moment of pause and passing it back.
Note the deliberate asymmetry with `since_id`, which is an exclusive cursor ("everything after what I have"), where `id_to` is a freeze ("everything up to and including what I show").
Every surface that can be paused records that bound and sends it: an export from a paused surface that runs to the live edge is a defect, not a variation.

With `session=`, the effective upper bound is the smaller of `id_to` and the session's `end_id`.
With `last_ms`, the window ends at the bound rather than at the request.
When an effective upper bound is in force (from `id_to`, or from a session that has ended), `last_ms` counts back from the timestamp of the newest line by id at or below it; with no upper bound it counts back from now, as before; an export freezing its own upper end at the newest line is not an upper bound for this.
`last_ms` below 0 is a 422; 0 is a window.
A `last_ms` window also has a ceiling: rows stamped more than the 10 s window slack (below) after its anchor are outside it, the anchor being the time of the newest line at or below the window's id bound, an export's own freeze included, or now when there is none.
"The last N ms" therefore holds no rows captured before a backwards clock step larger than the slack, until the clock is again within the slack of their stamps; from then on those rows are inside it by timestamp.
Intersecting a frozen id range with a now-anchored window otherwise returns almost nothing, and this also settles what `last_ms` combined with an *ended* session means, which previously returned an empty window rather than that session's tail.

`/lines`, `/lines/export`, `/can/frames`, `/can/ids` and `/plot/export` accept `since_ts=` and `until_ts=<epoch seconds>`: `since_ts` is the exclusive lower time bound `/lines` has always had (`ts > since_ts`), `until_ts` the **inclusive** upper one (`ts <= until_ts`).
Every bound given is applied, so `until_ts` intersects `session=`, `id_to=` and `last_ms=` rather than replacing any of them.
`until_ts` below `since_ts` is a 400 saying `until_ts is before since_ts`: an inverted window selects nothing, which is indistinguishable from an empty capture.
No other crossing is refused: a bound past a session's `started_ts`/`ended_ts` or past a `last_ms` window is answered like any other window, since rows are scoped by id and those stamps are not row bounds.
When such an export's effective `from` is after its `to`, its filename names both sides from `to`, so it never reads backwards.
A non-finite `since_ts` or `until_ts` (`inf`, `nan`) is a 400 naming the field (`since_ts must be a finite number`); an export whose finite bound the platform clock cannot format names that side `out-of-range` in its filename.
The upper bound is exact over the rows, whatever the wall clock did: an `until_ts` above every stored `ts` selects the whole capture even where a backwards clock step left `ts` out of id order.
`ts` is stamped on arrival and the id at commit, after the line has queued, so ids and times can disagree.
The lower bound is exact while no row is stamped more than 10 s after a row with a higher id.
Without a stall a saturated port queues about 1.4 s of lines at the writer's full rate, so the 10 s bound breaks only on a stall that takes over 10 s, catching up included (a loop stall while a port keeps sending, the computer suspended, the capture locked by another program), a writer draining a port below 1000 lines/s for a sustained period (a slow disk), or a backwards clock step over 10 s.
Beyond it, a row whose time is inside a `since_ts`/`last_ms` window can fall outside it, and such rows are announced in the capture with `sys` rows:

- `storage: rows are committing up to <s> s behind newer timestamps, past the 10 s window slack; time windows (since_ts, until_ts, last_ms) that reach across them select by a clock that went back, so they can miss rows or include rows from before the step` when the first one commits;
- `storage: rows are back in time order; <n> committed up to <s> s behind newer timestamps` once a batch commits without one.

Every streaming export sets `Content-Disposition: attachment` with the filename `<session>_<kind>_<from>-<to>.<ext>`.
`kind` is `lines`, `can`, `plot` or `bundle`; `session` is the session name with anything outside `[A-Za-z0-9._-]` replaced by `_`, or `capture` when no session scoped the request.
`from`/`to` are the effective bounds (the session span narrowed by `since_ts`/`until_ts`/`last_ms`) as local time `YYYYMMDDTHHMMSS`, or `start`/`end` for an unbounded side; `id_to` alone does not change the name. With `since_id`, `from` is also no earlier than the first line after it, and `to` is the newest line at or below the export's upper bound; an empty id range keeps the name above.

`/plot/export` also accepts `decode=1`, `changes=1` and `deadband=<name>=<value>,...` (section 9.2), and has **no row cap**: every matching row is streamed.
It refuses with a 400 naming **every** requested channel that does not exist, since a header-only CSV at exit 0 cannot be told from a mistyped name, and neither can a file that quietly holds one column fewer than was asked for.
A name that exists but has no points inside the window is not unknown: that window still exports as a header-only 200.

`GET /ws?port=` : WebSocket; streams every new line row as it is stored (optionally filtered by port).
Each message is a **JSON array** of one or more row objects: the daemon coalesces rows that are already queued for a subscriber into a single frame, so a burst costs one encode and one write instead of one per line.
Clients must iterate the array.
Used by `mcu tail -f` and the web UI.
The daemon offers permessage-deflate only on a non-loopback bind: on loopback it costs daemon CPU and saves nothing.

  A Host, same-origin or token failure, or a lockout (3.1), refuses the handshake itself with **HTTP 403** (a browser reports it only as close 1006). After the handshake the socket can close before any frame: **close 1008** with the reason `no such port: <alias>` for a `port` naming no attached port (the reason cut to the close frame's 123 bytes, ending `...`, when the alias does not fit), **close 1013** when the capture's subscriber cap is reached, **close 1001** with the reason `daemon is shutting down; no new watch can start` after shutdown began.
  At shutdown, rows queued before it are sent, then the socket closes.
  The unattached-alias refusal is `/ws` alone: it is live-only, so no row can ever carry that alias, where `/lines` and its siblings still hold the detached port's history.
  1013 is a capacity refusal and not an auth one, so a client retries rather than re-prompting for a token.
  When the capture fails for good, every open socket is closed with **1011** and the `capture_error` as the reason, after the rows stored before it: no row will come again. A new connection is still accepted.
  `/wait` and a live `/assert` answer that same cap with **503**.

  After 20 s with no rows the daemon sends an **empty array** as a keepalive.
  A client that vanished without closing its TCP connection is only detected when a write to it fails, and on a quiet capture there may be no write for hours.
  The idle frame bounds that detection by the network's own timeouts instead of by whether the target happens to be talking.
  Clients need no special handling: iterating an empty array does nothing.

  A frame may also begin with a **gap object**, `{"gap": n}`, meaning n rows were shed for this subscriber before the rows that follow.
  The daemon drops the oldest queued row rather than blocking the capture when a subscriber stops reading, so a slow client loses data; without this it lost it silently, and a client cannot infer the gap from a jump in `id` because `port=` filtering makes such jumps legitimate.
  A client that does not recognise the object skips it (it has no `id`); one that wants a complete view re-fetches from its last seen id via `GET /lines`.
  The bundled web UI deliberately does not re-fetch: its surfaces are bounded live windows (9.1).
  It marks the hole instead, a divider in the terminal panes and a break in every chart trace and digital lane, and leaves completeness to exports, which query the store.
  `ws_dropped` on `/status` is the lifetime total across all subscribers.

  A frame may also begin with a **capture object**, `{"capture": "hex"}`, naming the id space the rows belong to.
  The daemon sends it on the first frame of every connection (keepalives included, so a silent target still answers) and again whenever it changes under a live connection.
  A change is sent where it happened in the row stream: rows ahead of it in a frame belong to the old capture, rows after it to the new one, so a client that resets on it never takes an old row as the new capture's.
  It is an opaque token: clients only ever test it for equality.

  A client that caches rows by `id` must compare it against the one it holds and, on a change, discard everything and re-seed - its ids now name different rows, and a watermark that dedups by id would otherwise reject the whole new capture forever.
  A client that keeps no state (`mcu tail -f`) skips the object like any other with no `id`.

  The token changes when the capture is a different database (a fresh file, one deleted and recreated, a backup restored in place) and when a delete frees the highest `lines.id`. A running daemon never hands an id out twice, but a daemon started on that capture afterwards continues from the highest id still in it, so a freed id can then name a new line.
  It does **not** change when the daemon restarts against the same capture, nor when retention or the size cap trims the oldest end: both leave every id a client holds naming the row it always named, so a reconnecting client keeps its scrollback.

  This is stated as a fact on the wire rather than left to the client because it cannot be inferred.
  Ids going backward is the ordinary backfill/live overlap, not a reset; and a restored backup, or a reused id, arrives with ids and timestamps climbing exactly as they always do.

### 3.5 Storage schema

```sql
CREATE TABLE lines(
  id     INTEGER PRIMARY KEY,
  ts     REAL    NOT NULL,             -- unix epoch, host receive/send time
  port   TEXT    NOT NULL,             -- alias; '' for daemon-level sys/marker rows
                                       -- (a firmware !m marker carries its port)
  dir    TEXT    NOT NULL CHECK(dir IN ('rx','tx','-')),
  chan   TEXT    NOT NULL CHECK(chan IN ('debug','cmd','resp','event','marker','sys')),
  seq    INTEGER,                      -- for cmd/resp rows
  raw    TEXT    NOT NULL              -- full line, terminator stripped
);
CREATE INDEX idx_lines_ts ON lines(ts);
CREATE INDEX idx_lines_chan_id ON lines(chan, id);   -- id, not ts: /lines orders by id
CREATE INDEX idx_lines_port_id ON lines(port, id);   -- /lines?port=, and the per-port counts
CREATE INDEX idx_lines_port_chan_id ON lines(port, chan, id);   -- port with chan
CREATE INDEX idx_lines_host ON lines(id) WHERE dir <> 'rx';     -- a verdict's rx-only count
CREATE INDEX idx_lines_text_event ON lines(id, port)           -- /lines?data=0: the few event
  WHERE chan = 'event' AND <first token is not a data token>;   -- rows that are not samples

CREATE TABLE sessions(
  -- AUTOINCREMENT, not a bare rowid: a plain rowid is reused after the highest row is
  -- deleted, so a session id held by a client (an export URL, `mcu purge --session 4`)
  -- could come to name a different run. lines.id is a bare rowid and carries no such
  -- guarantee, which is what the capture token in `meta` exists to make visible (3.4).
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT    NOT NULL,
  note       TEXT    NOT NULL DEFAULT '',
  started_ts REAL    NOT NULL,
  ended_ts   REAL,                       -- NULL while the session is running
  start_id   INTEGER NOT NULL,           -- first lines.id in the session (inclusive)
  end_id     INTEGER,                    -- last lines.id (inclusive); NULL while running
  auto       INTEGER NOT NULL DEFAULT 0  -- opened by the daemon for its own run
);
CREATE INDEX idx_sessions_name ON sessions(name, id);
-- Partial: the "which session is running" lookup runs on the event loop from GET /status,
-- and with no active session an unindexed `ended_ts IS NULL` reads every row.
CREATE INDEX idx_sessions_active ON sessions(id) WHERE ended_ts IS NULL;

CREATE TABLE can_frames(
  line_id INTEGER PRIMARY KEY REFERENCES lines(id) ON DELETE CASCADE,
  tick_ms INTEGER,
  bus     INTEGER NOT NULL DEFAULT 1,  -- 2.4 bus digit; added by migration, so old rows read as bus 1
  can_id  INTEGER NOT NULL,
  ext     INTEGER NOT NULL DEFAULT 0,
  rtr     INTEGER NOT NULL DEFAULT 0,
  dlc     INTEGER NOT NULL,
  data    BLOB
);
CREATE INDEX idx_can_id_line ON can_frames(can_id, line_id);

CREATE TABLE meta(                       -- small key/value side table
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- key 'capture': the opaque identity of this database's id space, minted when the capture
-- is created and again whenever a delete frees the highest lines.id. Served on /status and
-- on /ws (3.4) so a client caching rows by id knows when they stop meaning anything.
```

Port `''` rows are context for every board: a `port=` read returns them beside the named port's (3.4), while `/wait` and `/assert` judge only the named port's rows.

A malformed `!can` line must still be stored as a `lines` row (chan `event`) even if decoding into `can_frames` fails; log a `sys` row noting the decode failure and its reason (`port X: !can decode failure: id "800" does not fit 11 bits`) once per episode, not per line: a new row after 10 s without such a line or after a reconnect, as for an undecodable plot line (2.5). Every one is counted in `can_undecodable` on `/status`.

A fifth table, `plot_points`, belongs to the same schema and is created with it; it is defined with the plot ingest it serves, in 9.2.

**Connection PRAGMAs**, set in this order on open: `auto_vacuum=INCREMENTAL`, `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`.
The order is load-bearing: `journal_mode=WAL` materialises the database header, after which `auto_vacuum` can no longer be changed.
A capture created before this daemon set it therefore keeps its freed pages forever and plateaus at its high-water mark instead of shrinking after a trim.
`foreign_keys` matters as much: SQLite defaults it **off**, per connection, and both `ON DELETE CASCADE` clauses above depend on it.
Deleting a `lines` row must remove its `can_frames` and `plot_points` children, which is how retention (3.2) and purge (3.4) reclaim anything.
With the pragma off SQLite raises nothing, the children are orphaned, and the size cap can never converge while the rows all still read as deleted.

The connection also registers a deterministic `regexp(pattern, text)` SQL function, backed by the `regex` engine with a per-call timeout; `match=` on the list endpoints compiles to it.

**Migration of an existing capture** happens in place on open and is idempotent: missing tables and indexes are created, `sessions.auto` is added if absent, and `sessions` is rebuilt once to acquire `AUTOINCREMENT`, which `ALTER TABLE` cannot add.
The rebuild preserves every id and seeds `sqlite_sequence` to the high-water mark, so an id is not reissued across it.
A superseded index is dropped only after its replacement exists, so an interrupted upgrade never leaves the table with neither.

### 3.6 Release check

The daemon may check whether a newer MCUscope has been published, so a bench running a version from six months ago is not the last to know.
Each check runs detached, with no bearing on anything else the daemon does:

- **Source and cadence**: `GET https://pypi.org/pypi/mcuscope/json`, at most once per 24 h.
  - The result (`{latest, checked_at}`) is cached under `platformdirs.user_cache_dir("mcuscope")/update.json`, so the interval survives restarts.
    - A daemon started twenty times in an afternoon still makes one request.
  - A failed request is logged at debug level, changes nothing, and is held off for an hour before another is attempted. The request times out after 5 s.
    A stop does not wait for one in flight, a stalled name lookup included.
  - The cache is advisory: missing, corrupt, non-finite or future timestamps only mean the next check happens sooner.
- **Triggered by demand, not by a timer**: the daemon considers a check once at startup and again on every `GET /status` - which is what both `mcu status` and the web UI's poll issue.
  - There is no polling task: the cache is what enforces the daily rate, and a timer would only have been asking it the same question on a schedule.
  - A check never blocks its trigger: the `GET /status` that starts one carries the previous answer, so a fresh daemon's first status reports `null` and the next reports the result.
- **Opt-out**: config `[update] check = false`, or `MCUSCOPE_UPDATE_CHECK` in the environment.
  - The environment variable wins over the config file in both directions and needs no config file to exist (this is what CI and the test suite use).
  - `1` / `true` / `yes` / `on` force the check on and every other value vetoes it, including one that is not recognised.
    - For the one switch whose purpose is not phoning home from a private bench, resolving a typo to "make the request" is the wrong way to be wrong.
  - Unset or empty means "follow the config file".
  - Disabled means no request is made at all, and the environment is re-applied whenever `update.check` changes at runtime.
- **Reporting**: only `GET /status`'s `update` field, and the two surfaces it drives: the UI badge (9.1) and a line in `mcu status`.
  - Both, not one: an agent or a headless bench never opens the browser, and a notice nobody sees is not a notice.
  - A disabled check reports `null` even with a cached result from an earlier run: off means "stop telling me about releases", not "keep showing yesterday's answer".
  - Nothing is written to the capture: an "update available" row would be an annotation on a hardware debug log that has nothing to do with the hardware.
- **Only plain releases count.** A version that is not `N(.N)*` (a pre-release, a local build) never reports `available: true`, in either direction.
  - A notice the user cannot act on with `uv tool upgrade mcuscope` (or `pipx upgrade mcuscope`) is noise.
  When the newest published version is not a plain release, `latest` is reported as `null` with `available: false`, and the successful round trip still resets the 24 h timer.

### 3.7 PlotJuggler streaming

The daemon can mirror decoded plot points to [PlotJuggler](https://github.com/PlotJuggler/PlotJuggler) live, over UDP, alongside the built-in plot viewer.
PlotJuggler needs no plugin for this: its stock **UDP Server** data source (default port 9870, message protocol **JSON**, its use-the-message-timestamp option enabled with field `ts`) parses the datagrams below as-is.

Wire format: one UDP datagram per decoded plot line (`!p` / `!ps`), JSON, no framing beyond the datagram itself:

```json
{"ts": 1756270000.123, "tick": 12.345, "board": {"temp": 25.1, "gpio.led": 1}}
```

- `ts`: host receive time, unix seconds - the intended PlotJuggler timestamp field, consistent across ports and reboots.
- `tick`: the line's MCU tick in seconds (`tick_ms / 1000`), so a jitter-free MCU-clock x axis stays available by pointing the parser at `tick` instead.
- Channels are nested under the **port alias**, so several ports never collide and PlotJuggler's tree groups them; dots in channel names deepen the tree further.
  - A port literally named `ts` or `tick` is emitted as `ts_` / `tick_`, so the timestamp keys always survive.
- Values are the scaled floats of 2.5: bits lanes arrive as their expanded 0/1 channels, enum channels as their numeric values (labels do not cross).
  - A non-finite value never reaches a datagram: the decoder drops that point (2.5), and the rest of the line is sent. Bare `Infinity`/`NaN` tokens are not JSON and would cost the receiver the whole line.
- Only plot points are streamed. Markers, CAN frames and generic events are not; a malformed plot line decodes to nothing and sends nothing.

Delivery is fire-and-forget: `sendto` on one shared non-blocking UDP socket, errors ignored, nothing retried or buffered.
The stream is a viewer path with no delivery guarantee; the capture in SQLite remains the record, and a send failure must never touch it.
A configured stream is enabled at startup without holding the daemon up: a name that takes over a second to resolve is finished in the background, `enabled` reads false until then, a failure is added to `config_warnings`, and a `PUT /plotjuggler` meanwhile takes precedence.
The destination is resolved when the stream is enabled or retargeted, not per datagram; a dest set while the stream is off is grammar-checked only, and pays its lookup on the next enable.
A name with several addresses resolves to the system's first `getaddrinfo` result (on a dual-stack host that can prefer IPv6); every surface reporting the stream (`/status`, `GET`/`PUT /plotjuggler`) carries that address as `target` beside the `dest` asked for, and the daemon logs it on every (re)enable.
A destination that resolves to a multicast, unspecified, or limited-broadcast (255.255.255.255) address is refused: it would widen the audience beyond the named recipient, which is what the write bar below exists to prevent.
A directed broadcast (x.y.z.255) cannot be told from a host without the netmask and is accepted; the socket carries no SO_BROADCAST, so sending to one fails inertly.

State is one daemon-wide pair `(enabled, dest)`, default disabled with dest `127.0.0.1:9870`:

- Startup: `mcuscoped --plotjuggler [HOST:PORT]` (alias `--pj`) wins over the `[plotjuggler]` config table; neither means off.
  The flag's bare form enables with the config's (or default) dest.
- Runtime: `GET /plotjuggler` / `PUT /plotjuggler {enabled, dest?}` (3.4), driven by the web UI settings section (9.1) and `mcu plotjuggler` / `mcu pj` (4). Changes apply immediately and do not survive a restart.
- Persistence: `PUT /config/plotjuggler {enabled, dest}` (3.3.1) writes the file only.
  The UI's "save as default" and the CLI's `--save` issue both calls, so saving is never silently also applying or vice versa.
- An invalid `dest` (not `host:port`, port out of 1..65535) is a 400 at the API and a warn-and-default at the config loader (3.3).

---

## 4. CLI: `mcu`

Thin HTTP client of the daemon.
Global options: `--json` (machine output), `--port/-p ALIAS`, `--url` / env `MCUSCOPE_URL`, `--token` / env `MCUSCOPE_TOKEN` (3.1), and `--version` (prints the client version and the interpreter; honours `--json`).
Every command, `mcu daemon start` included, finds the daemon at `--url`, else `MCUSCOPE_URL`, else the config's `[server]` host and port (3.3: the default config, or `MCUSCOPED_CONFIG`; for `daemon start`/`restart`, their `--config`), else `127.0.0.1:8558`; a `0.0.0.0` (`::`) host is reached on `127.0.0.1` (`::1`).
`mcu daemon start` passes `--host`/`--port` to the daemon only for an address from `--url` or `MCUSCOPE_URL`; otherwise the config's `[server]` stands, a wildcard bind included, and the pid record is keyed by that bind host.
A config file the CLI cannot read is a stderr warning, and the default address applies; `daemon start`/`restart` resolving their address from it refuse it instead (exit `1`, the config's error), before probing any address.
When the address came from the config (or is the default) and nothing answers there, `[server]` may have been changed since the daemon started, so the live pid records of the data dir are asked for the daemon:
- A daemon counts only when the address in its record's name answers as mcuscoped and its `/status` names the recorded pid. The question carries the token, so only an address of this machine is asked, and never through a proxy.
- It is this config's when its `config_path` is the config file above and that file was changed after the daemon started. Without such a change its address differs because it was given a `--port` or `--host` by hand, and it is only named. Any write of the file counts as a change, `attach --save` and the settings dialog included.
- `restart --config X`, with nothing at the address found without `--config`, looks for X's daemon and never acts on the default config's. A daemon already at the address X has now is left running, and the start is refused (exit `1`).
- `daemon stop` and `restart` act on this config's daemon, with a stderr note of its address, and `restart` starts it on the address the config has now, after checking that it can be bound.
- With two on this config, one started with an address given by hand, or one that does not answer its `/status`, they stop nothing, name what runs and exit `1`. So does `stop` with only daemons of other configs, and `restart` when one of those has this config's capture open.
- The "daemon unreachable" message, and `daemon status`, name what runs and where: `--json daemon status` prints `{"running": false, "elsewhere": [{"url", "pid", "config_path"}]}`, the list empty when nothing runs, `config_path` null when the daemon did not report an absolute one.
- None of this applies to an address from `--url` or `MCUSCOPE_URL`; `--json daemon status` then has no `elsewhere`.

A command that writes to a board (`cmd`, `send`, `break`, `sysrq`, the bus sugar, `wait`/`assert --send`) needs `-p` whenever more than one port is attached, whatever their state: without it the daemon refuses (exit `1`) and the CLI lists the aliases. With one port attached, that port is the default.
A read without `-p` spans every port; its text rows then carry a `[port]` column after the time whenever more than one board can appear: the attached ports, the ports with stored rows (`GET /ports` `stored`) and the result's own rows counted as one set, the rule the daemon's text export applies, so the shape of a finished result does not depend on which boards it happened to hold.
The daemon's own rows (port `""`) show `[-]`, which no alias can spell.
A read with `-p X` also returns the daemon's own rows (3.5); `wait` and `assert` judge only X's.
`tail -f` adds each row's port to that set as it arrives, so a board attached during the follow turns the column on from its first row.
A detached board's history stays readable with `-p`.
An unknown `-p` is refused (`no such port: X`, exit `1`) on reads and writes alike: by the daemon where the command sends it, and by the CLI against `GET /ports` (attached or stored) on the commands that send none (`status`, `ports`, `devices`, `plotjuggler`, `attach`, `detach`, `release`, `reconnect`, `session`); `ai-guide`, `config` and `daemon` ignore it, and `purge` refuses any `-p` (exit `1`, `purge removes every port's rows; -p does not scope it`).
An empty `-p` is a usage error on every command (`-p/--port is empty`, exit `1`), refused before any request: the daemon's `port=` reads `""` as its own rows (3.5).
An empty `--session`, `daemon start --config`, `--from`, `--to`, `--expect`, `--forbid`, `wait --match`, `can dump --id` or `attach --alias` is a usage error too (exit `1`): it is an unset shell variable, and dropped, it widened a verdict to the whole capture. An empty `--chan`, `--names` or `--match` on a read counts as not given, but `plot export` refuses an empty `--names`: left out, it means every channel.
A loopback daemon address is reached directly, whatever proxy the environment names; any other address follows `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, except that the WebSocket of `tail -f` prefers `HTTPS_PROXY` and does not read `ALL_PROXY`. A proxy or certificate setting the client cannot use is exit `1`.
A token with a control character or outer white space is a usage error (exit `1`).
`mcu daemon start` with a `--url` or `MCUSCOPE_URL` that is not `http://HOST:PORT` is a bad url (exit `3`): the daemon could not serve it.
Env `MCUSCOPE_START_TIMEOUT` overrides how long `mcu daemon start` waits, defined in 3.3; a value that is not an ASCII decimal number warns naming the variable and 20 s applies.
An option that takes one value is a usage error when given more than once (exit `1`, naming the option), since only one of the values could apply; a repeated flag is harmless and accepted.
The repeatable options are `--chan` on `lines`, `tail` and `log export` (rows of any of the channels), `--names` and `--deadband` (joined into one list), `--expect`, `--forbid` and `can dump --id`; `--chan` on `wait` and `assert` takes one channel.
A command or option people try that `mcu` spells another way (`mcu grep`, `mcu tail --last-ms`) is refused with the command to use; these are hints, not aliases.
Every numeric option and argument is ASCII decimal: `0`-`9` with an optional leading `-`, and for a number of seconds a decimal point and exponent too.
Other scripts' digits, `_`, `+`, padding, `nan` and `inf` are usage errors (exit `1`), refused before any request.

The CLI refuses a daemon older than itself: every response and the `/ws` handshake must carry `X-Mcuscope-Version` (3.4) of the CLI's own version or newer, or the command exits `1` with `daemon at URL is mcuscope X, this mcu needs >= Y` and the advice to restart it, or `URL is not an mcuscope daemon (no version header)`.
A pre-release (`a`, `b`, `rc`) orders before its release; any other version (a dev or local build) passes only when it equals the CLI's.
The check reads the first answer, so a write sent to an older daemon has already reached it.
The `mcu daemon` subcommands are exempt, so an older daemon can still be stopped and replaced.

Exit codes (contract for AI use): `0` success/match, `1` error (bus ERR, HTTP error, bad usage, a daemon that stopped answering), `2` a timeout the daemon reported, `3` daemon unreachable.

With `--json`, a fatal error is the object `{"error", "kind", "exit_code"}`: `error` is the message without the human `error: ` prefix, and `kind` is one of a fixed vocabulary, so a caller picks its next step without parsing prose:
`ambiguous_port`, `no_such_port`, `port_disconnected`, `no_such_session`, `bad_regex`, `usage` (anything the CLI refused or failed at itself, an interrupt (`interrupted`, `aborted`) included, and a request the daemon refused as malformed: 400, 413, 422), `unreachable` (exit `3`), `daemon_error` (anything else the daemon failed or refused).
A 400 whose request was right has the kind of its cause: `port X disconnected` (also `during the reconnect`) is `port_disconnected`, and a port that is busy, detached, re-attached during the reconnect or failed the write or the break, and a failed export, are `daemon_error`.
A 422 names the CLI's flags rather than the daemon's fields (`--timeout`, not `timeout_ms`).

`mcu assert` reads `1` as **assertion failed** rather than "could not answer": a window that closes with an expectation unmet is a verdict, not an inability to reach one, so it never exits `2`.
Every other command keeps `2` for timeouts.

`mcu daemon status` reports an absent daemon as exit `3` with "not running" rather than as an error, so the check and the contract agree.
A daemon that accepts the connection and does not answer within 5 s is not absent: `status`, `start` and `restart` exit `1` naming it, and its pid where the record has a live one, and spawn nothing.
A daemon that answers with its own 401, 403 or 429 refusal is running: every `mcu daemon` subcommand exits `1` naming the refusal, and `start` does not spawn a second daemon.
The one exception is the daemon `start` has just spawned itself: a refusal from it means the start succeeded and this CLI holds no token, so it is exit `0` with the started line and a note on stderr.
A daemon that accepts a request or a WebSocket connection but never answers (no response within the request's timeout) is exit `1` on every command, `tail -f` and `can dump -f` included, with a message saying the daemon stopped answering: exit `2` is kept for a timeout the daemon reported (a command the board never answered, a wait that matched nothing).
A request carrying a `--match` pattern (and a retrospective `mcu assert`, per pattern) waits longer than the daemon's per-query match budget, so the daemon's own answer arrives.
A daemon at its subscriber cap is running, so the cap is exit `1` on every command: the 503 on `mcu wait`/`mcu assert` and the close 1013 on a WebSocket follow (`mcu tail -f`) alike, both naming "too many subscribers".
A follow still exits `3` when the stream ends with no close code, or with 1001 at shutdown; one whose keepalive goes unanswered is a daemon that stopped answering, exit `1`, and one closed because the capture failed (1011 with a reason) prints that reason, exit `1`.
`mcu can dump -f` gives up after 30 s of failed polls: exit `3` when the daemon cannot be reached, `1` when it kept answering with an error or accepted the request and stopped answering; the first poll that cannot connect says so at once on stderr (`warning: daemon unreachable at URL: ...; retrying for 30s`).
A closed or full stdout or stderr never changes the exit code a command reached; output that could not be written turns a `0` into `1` with `cannot write output` on stderr, and a closed stdout ends a `-f` follow with `0`.
A stdout already closed when `mcu` starts (POSIX, `>&-`) is output that cannot be written: exit `1`, and a `-f` follow ends at once.
Text output shows each line boundary inside a row or a name (CR, LF, VT, FF, FS, GS, RS, NEL, U+2028, U+2029) as `\xNN`/`\uNNNN` on every sink, so one row is one line; on a terminal it also shows every other C0 or C1 control byte as `\xNN` and each bidirectional format character (U+061C, U+200E, U+200F, U+202A to U+202E, U+2066 to U+2069) as `\uNNNN`, and keeps SGR colour sequences (`ESC [ ... m`), stderr included, resetting them (`ESC [0m`) before each LF and at the end of each write, so a colour cannot outlive its row; `--json` carries the captured text, and `--csv` does too but for the formula guard of 3.4 (an apostrophe before a leading `=`, `+`, `-` or `@`).
A confirmation prompt (`purge`, `session delete --data`) is refused unless stdin is a terminal: exit `1`, naming `-y`.
A WebSocket upgrade answered with an HTTP status is exit `1`, as the same refusal over REST, whose reason (`missing or invalid access token`) it prints; `3` is kept for no answer and for a gateway's 502 or 504 (nothing answered behind it).
Interrupting a `-f` follow with Ctrl-C is exit `0`, since the stream was unbounded by request; Ctrl-C anywhere else is `1`.

| Command | Behavior |
|---|---|
| `mcu status` | Daemon + port health, with the capture's size on disk (`db_size_bytes`; under a size cap also `db_content_bytes` of `db_max_bytes`) and the web UI address; beside the size cap's `trimmed=` it shows, each only when non-zero or set, `expired=` (`lines_expired`), `LINES NOT SAVED: write_errors=N since the daemon started; the last: <write_error_detail>`, one `config warning: ...` line per `config_warnings` entry, `CAPTURE STOPPED: <capture_error>; restart the daemon` (`then restart` when the cause says to move the WAL aside first), `CAPTURE BLOCKED: ... since <db_locked_since>`, `DISK FILLING UP: full in about <disk_full_in_s> ... (<disk_free_bytes> free)`, `CAPTURE UNREADABLE: <db_read_error>`, and per port `dropped=`, `rx_replaced=`, `plot_name_refused=`, `plot_undecodable=`, `can_undecodable=` and `resets=`, then what a connected port with no new lines is doing: `N bytes received with no line ending: <text>` (`(wrong baud rate?)` in place of text that is not readable), `nothing received`, `silent 10m` from 10 s on (as `mcu ports` does) |
| `mcu ports` / `mcu attach (DEV \| --serial SN) [--baud N] [--alias A] [--eol none\|lf\|crlf] [--no-identify] [--save]` / `mcu detach A` | Port management; `attach` waits up to 1 s for the first open and prints its result, exit `0` either way, since attaching a board that has no power yet is supported: `attached A -> DEV (connected)`, or `attached A -> DEV, not open: <OS error>; MCUscope keeps retrying` with a hint for a permission error or a busy port (`--json`: `port.connected`, `port.disconnect_reason`, `port.disconnect_detail`, `saved`); `--no-identify` skips the connect-time ping; `--save` also writes the port to the config, replacing a saved entry of that alias, and exits `1` when that fails, the port staying attached; without it a note on stderr says what the next daemon start does; `--eol` sets what the port appends to outgoing lines (default `lf`); `--serial SN` attaches by USB serial number (3.3), re-resolved on every open so a replug under another name still attaches; a device and `--serial` together, or neither, is a usage error; re-pointing an existing alias at another target prints `note: <alias> was attached to <old>; it now names <new>` on stderr, a serial binding written `serial <SN>`; `detach` refuses an alias containing `/`; `mcu ports` shows `dropped=`, `rx_replaced=`, `plot_name_refused=`, `plot_undecodable=` and `resets=` per port when non-zero |
| `mcu release A` / `mcu reconnect A` | Lend the port to another program, such as a flasher on the same UART, and take it back; a waiting alias of the same device is released with it and named (`POST /ports/{alias}/disconnect` and `/reconnect`); `reconnect` waits for the open and reports it as `attach` does, and on a port that is merely down retries at once |
| `mcu cmd "i2c rd 48 2" [--timeout MS] [--retry-ms MS] [--eol E]` | Send monitor command, print response data (`ok` when it has none; ERR to stderr, after `ERR 1 badcmd` with a `note:` that the firmware has no such command); no response is exit `2` with `timeout: no response to '<cmd>' [on port P] within N ms; <what the port did>; raise --timeout, or check the port with 'mcu status'`, where the middle is `the port sent nothing meanwhile`, `it sent N bytes with no line ending (wrong baud rate?)` or `it sent N other lines`, the last followed, when `ever_answered` is false, by `, but has not answered as a monitor since the daemon started; for a plain console use 'mcu send'`; `--retry-ms` retries `ERR 6 busy` until the deadline |
| `mcu send "raw text" [--eol E]` | Raw line, no seq, no response wait (a monitor ignores it); `--eol none` appends nothing, for a bare control character; a text starting with `-` is sent as it is unless it reads as a global option (`--json`, `-pNAME`: put `--` first), and a lone `-` is refused (it is not stdin); `--json` prints `{"ok", "line_id"}`, the stored tx row to read on from with `--since-id`; a line sent but not recorded (`not_recorded`, 3.4; `mcu cmd` too) is a warning on stderr, exit `0` |
| `mcu break [--ms N]` | Serial break, 1..2000 ms (default 250) |
| `mcu sysrq CHAR [--ms N]` | Break, then one printable ASCII character with no terminator: Linux magic SysRq (`b` reboot, `t` tasks, `w` blocked tasks); any other character is a usage error, refused before the break. On a port that also runs the monitor, follow it with `mcu send ""` so the next command is not read as part of the line |
| `mcu tail [-n N] [-f] [--chan C]... [--match RE] [--no-data] [--decode] [--changes] [--names A,B] [--deadband N=V,...]` | Recent lines / follow via WS; human format `HH:MM:SS.mmm chan| raw` (`HH:MM:SS.mmm [port] chan| raw` across boards); `-n 0 -f` follows only. Text output prints no truncation note, the last N being what was asked for; `--json` keeps it, `-n 0` excepted |
| `mcu lines [--last-ms MS] [--from T] [--to T] [--chan C]... [--match RE] [-n/--limit N] [--since-id N] [--session S] [--order asc\|desc] [-C/--context N] [--no-data] [--decode] [--changes] [--names A,B] [--deadband N=V,...]` | Query capture; every filter is optional; `--order` overrides the default order (text oldest first, `--json` newest first). `--limit` counts raw rows, before `--changes`/`--names` drop any. `--since-id N` returns the `--limit` rows just above N (asked oldest first, printed in the usual order), and `truncated` then means more follow: call again from the newest id returned (with `-C`, from the id the note names, which is the last match `--limit` counted: under `--json`, the `--limit`-th row with `match` true, oldest first). `-C N` needs `--match` and prints N lines each side of every match (`context`, 3.4): `>` starts a matching line, two spaces a context line, and a `--` line parts groups that do not touch; `--limit` then counts matches (at most 1000), `--json` rows carry `match` and `group`, and `--changes` and `--names` are refused, since they would hide lines |
| `mcu wait --match RE [--timeout MS] [--since-id N] [--send CMD] [--raw] [--eol E] [--chan C] [--repeat-ms N] [--fresh-ms N]` | The wait primitive; prints matching line. A timeout (exit 2) names the pattern, the port given with `-p`, the wait and, after `--send`, the send count on stderr when the daemon reports one. `--raw` sends `--send` verbatim instead of as a command, and is refused without it. A `--send` the monitor answers with ERR or not at all ends the wait at once with `status: "send_failed"` (3.4): exit `1`, `--send '<cmd>' failed: <ERR, or no response and what the port did, as for `mcu cmd`>; nothing was waited for` on stderr, and no line printed. A timeout on a port that is not connected appends `; port P is <state>` (the `mcu ports` state), and one on a port whose `rx_pending` has text `; port P holds text with no line ending, which no pattern matches: <text>`. A timeout whose `dropped` is non-zero (warned on stderr) is not a clean negative: the match may have been shed, so retry it. Only lines the board sent are matched: the send's own `tx` row, markers and sys rows are candidates only when `--chan` names their channel. `--repeat-ms` resends it every N ms until the match (implies `--raw`), for catching a bootloader prompt; safe to start before the target is powered. `--since-id N` looks through the lines stored after line N first, then waits (3.4): `mcu mark` before a flash prints the N to use. It is refused with `--send`; `trimmed` is warned about on stderr. `--fresh-ms N` does not accept a line that was already there in the N ms before the wait: `stale`, exit `1`, with the earlier line on stderr |
| `mcu assert [--expect RE]... [--forbid RE]... [--session S \| --last-ms MS \| --timeout MS [--min-window MS]] [--since-id N] [--send CMD] [--raw] [--eol E] [--chan C] [--allow-empty] [--allow-dropped] [--expect-reset] [--fresh-ms N]` | The verdict primitive; exit `0` pass, `1` fail, empty, incomplete or stale; at most 16 patterns in total. It judges and counts only lines the board sent, as `wait` matches them, so a window that held no such line answers `status: "empty"`, exit `1`, unless `--allow-empty` (body `allow_empty: true`) accepts it. A window the daemon shed lines from, or in which a port was disconnected, answers `status: "incomplete"`, exit `1`, unless a `--forbid` matched (fail), there is no `--forbid` and every `--expect` matched (pass), or `--allow-dropped` (body `allow_dropped: true`) judges it anyway. `--expect-reset` (body `expect_reset: true`) accepts one disconnect that begins in the window and is back within 10 s; the verdict then has a `note:` line with its length. `--fresh-ms N` (body `fresh_ms`) makes a pass `status: "stale"`, exit `1`, when an `--expect` also matched in the N ms before the window. `--since-id N` judges only lines after line N, stored ones first and then, with `--timeout`, live ones; it is refused with `--send`. A `PASS` over a window with `resets` is followed by a `note:` line that says so. The text verdict line (`PASS`, `FAIL`, `EMPTY`, `INCOMPLETE`, `STALE`) goes to stdout. A `--send` answered with ERR or no response fails the verdict and is printed as a FAILED send line, its `--forbid` patterns as `not judged` |
| `mcu session start NAME [--note T]` / `stop [NAME]` / `list [--limit N]` | Name a span of the capture; `start` ends the running session, and when that was a named one says so on stderr (`note: this ended the running session ID (NAME)`) and in `closed` under `--json` (`{"id", "name"}`, else `null`; the daemon's automatic sessions are not reported); `stop NAME` (a name or id) exits `1` and stops nothing when that session is not the running one, a start that gets in first included; names need not be unique, and a name selects the newest session carrying it (an id reaches any, and `id:N` is the id and nothing else where a bare number is refused as ambiguous, see 3.4); `start` refuses a name that is a number or `id:N`; `list --limit 0` lists none and says so, and a list cut by `--limit` or at the endpoint's 1000 says so on stderr and in `truncated` under `--json` |
| `mcu session export NAME -o FILE.db [--bundle]` / `mcu session delete NAME [--data] [-y]` | Archive a run as a standalone capture (`--bundle` writes the zip of 3.4 instead, and refuses a `.db` name in any case, since Windows has only one); delete a label (and with `--data` its lines), printing `deleted session NAME; N lines deleted` |
| `mcu purge (--session S \| --before-days N \| --id-from A --id-to B \| --all) [--dry-run] [-y]` | Delete captured lines deliberately; the prompt shows the count, `-y` skips it, and a prompt refused for a non-terminal stdin shows none (`--dry-run` does); `--id-from` above `--id-to` is a usage error; a real delete that finds nothing prints `nothing to delete`, with `--json` `deleted: 0` and `dry_run: false` |
| `mcu can tx ID [DATA]... [--ext] [--rtr N] [--bus N] [--retry-ms MS]` | Sugar for `cmd "can tx ..."`; `--bus 2` sends `can2 tx ...`, the default 1 sends the unmarked form; DATA is hex bytes in one or more arguments (`0102` or `01 02`), each a whole number of bytes, so `1 2` is a usage error |
| `mcu can dump [--bus N] [-i/--id ID]... [--last-ms MS] [--from T] [--to T] [--session S] [-n N] [-f] [--csv \| --candump] [-o FILE]` | Decoded CAN frames from capture; `-n` and every `-f` poll page down `id_to` past the endpoint's 1000-frame cap, and a poll moves the follow past the answer's `next_since_id` (3.4) even when it held no frame (a stderr note says when older frames exist beyond `-n`); `-n 0` with `-f` means no backfill, follow only; the follow starts from the backfill's own `next_since_id`, so no frame falls between the two; rows print `bus=N` only for a bus other than 1. `--id` is repeatable and selects any of the ids; one can be a range, `--id 200-2FF`. `--csv` (implied by `-o`) streams every matching frame from `/can/frames?format=csv`: no `-n` limit, and it does not follow. `--candump` does the same with `format=candump`; of several boards it needs `-p`. `--to` with `-f` is a usage error: the follow is live and has no upper bound to honour; `-f` with `--session` follows inside the session. With `-o`, `--json` prints `{"file", "frames", "bytes"}`; `--csv` or `--candump` with `--json` and no `-o` is a usage error |
| `mcu can ids [--bus N] [--last-ms MS] [--from T] [--to T] [--session S] [--gap-ms MS]` | One line per port, bus and id from `/can/ids` (3.4), sorted by them: `id=` (hex), `-` or `x` (extended), `n=` frames, `period=`, `last=` seen and its `age=`, `dlc=` and `data=` of the newest frame. `bus=N` prints only for a bus other than 1, and `[port]` only with more than one board. With no frame it prints `no CAN frames in this window`, exit `0`; a cut list says so on stderr. `--gap-ms N` appends `gap=<longest>ms at <time it ended> over=<gaps longer than N ms>` (`gap=- over=0` for an id with one frame). `--json` prints the endpoint's object |
| `mcu can stat [--bus N]` / `mcu can filter [--bus N] ...` | Pass-through sugar, one bus per call (default 1) |
| `mcu devices` | List serial devices the host can see, with VID/PID/serial |
| `mcu plotjuggler [on\|off] [DEST] [--save]` (alias `mcu pj`) | Show or set the PlotJuggler UDP stream (3.7); `--save` also writes the config |
| `mcu i2c scan` / `mcu i2c rd ADDR N [--reg HEX]` / `mcu i2c wr ADDR DATA...` | Sugar; `--reg` uses `wrrd`; DATA as for `can tx` |
| `mcu spi xfer CS DATA...` | Sugar; DATA as for `can tx` |
| `mcu gpio set NAME 0|1` / `mcu gpio get NAME` / `mcu adc read NAME` | Sugar |
| `mcu mark "text"` | Insert marker |
| `mcu log export [--last-ms MS] [--from T] [--to T] [--chan C]... [--match RE] [-n/--limit N] [--session S] [-o FILE] [--csv] [--no-data] [--decode] [--changes] [--names A,B] [--deadband N=V,...]` | Dump matching lines as text, JSONL (`--json`) or CSV (`--csv`); every row by default (`--limit 0`) |
| `mcu plot channels [--active S]` (scoped to one board by `-p`) / `mcu plot export [--names A,B] [--session S] [--last-ms MS] [--from T] [--to T] [--wide] [-o FILE] [--decode] [--changes] [--deadband N=V,...]` | List channels with the age of their last sample (`--active S` hides stale ones); export history as CSV (9.2), every channel without `--names`, scoped to one board by the global `-p`; `--decode`/`--changes`/`--deadband` are passed through to `/plot/export` (9.2); `plot channels` notes on stderr when the daemon's 1000-channel list is `truncated`; `plot export --json` without `-o` prints `{"names", "format", "rows"}` (`names` null when none were given), each row an object keyed by the CSV header (a decimal cell a number, an empty one `null`, an enum label and `name`, `port`, `time` and `unit` strings, except that a label which is itself a decimal number, such as `9600`, is a number; in a wide export a channel called `port` or `time` takes that key, with a note on stderr, and one called `ts` or `tick_ms` is refused, exit `1`) |
| `mcu daemon start [--config FILE] [--sim] [--timeout S] [--open]` / `stop` / `status` / `restart [start options]` | Convenience: spawn/kill mcuscoped as a detached process, cross-platform (start_new_session on POSIX, DETACHED_PROCESS on Windows); `start` prints `started mcuscoped (pid N)` naming the serving process (`/status` `pid`), `(pid N; launcher M)` when the spawned process is a launcher (a Windows venv), with `--json` `pid` and `launcher_pid`, and the web UI URL (`--open` launches the browser; against a daemon already running it opens that one's page and exits `0`, or `1` when `--sim` or a config was asked for and the daemon runs without it) and appends the daemon's stderr to `<data dir>/mcuscoped-<host>-<port>.err` (never truncating it: two starts racing for one host:port share it), whose lines appended since this start began are shown when the start fails (the file is shared, so another start's lines can be among them), or, when there are none and its disk is full, that and what to do; a start whose daemon's stderr announces an index build (`building index <names>`, 3.2) is not stopped at `--timeout`: it prints `mcuscoped is building index <names> on an older capture (one time); waiting. Ctrl-C leaves it building (pid N)` once on stderr, waits for `built index`, then allows one more `--timeout`; past 600 s of building it exits 1 with `mcuscoped is still building index <names> after 600s; left running (pid N)` and leaves the daemon running (stopping it would restart the build); the notices are matched only as the store's whole log lines (`capture <path>: building index ...`), so a path quoting the words is not a build; `start` hands its child a fresh random id (`MCUSCOPED_START_ID`, 3.4) and takes an answer, a guard refusal included, as its own daemon only when it carries that id in `X-Mcuscope-Start-Id`, whatever launcher sits between them; any other answer fails the start (exit 1, `another daemon is already serving at <url>`, with ` (pid N)` when `/status` names one), which then stops its own child at once if it is still running (inside the capture lock's retry it would otherwise take the lock and the port as soon as the winner stops; a child still running 15 s after the terminate is killed), removes a pid record that names that child, and shows this start's stderr lines; a child that cannot be stopped keeps its record and is named (`this start's own process (pid N) is still running and could not be stopped (pid file P)`, then its stderr lines); a child that exits just after answering with the id is a failed start (exit 1, `mcuscoped exited with status N just after answering at <url>`); Ctrl-C after the spawn exits 1 and names the spawned process if it still runs (`this start's own process (pid N) is still running`), or removes its record if it has exited; `stop` asks `POST /shutdown` and signals a pid only when the local pid record for that host:port names the process `/status` reports (its `pid`, or on Windows its `ppid`, the venv launcher `start` recorded; a `ppid` match is judged on `/status` going quiet and signalled only if `/status` still names it after the grace, and `restart` waits for that launcher to exit before starting), so neither a daemon on another machine (a remote `--url`, a tunnelled port) nor a process that inherited a stale record's pid is signalled; otherwise success is `/status` going quiet; `restart` is stop-if-running then start, and puts the attached ports back (3.3): it prints one line per port that was attached (`--json`: `ports`, each `{"alias", "device", "result"}` with `result` `attached`, `released` (attached, not opened, 3.4), `config` (the config attached it, and wins where it differs, with `was` and `now`), `renamed` (the config attached its device under another alias, `now_alias`, with `held`), `new` (attached by the new daemon, not attached before) or `failed` with `error`) and exits `1`, with `ok` false, when one could not be attached; a restart that fails, is interrupted or could not attach a port prints on stderr the `mcu attach` line of each port it failed on or had not reached; a `--config` (or `MCUSCOPED_CONFIG`) naming a file that does not exist is refused with exit 1 and `no such config file: <path>` before anything is stopped or spawned (`~` and a relative path are resolved first, and the resolved path is what the daemon is given), while a missing default config still means defaults, which `restart` keeps by not forwarding a running daemon's default `config_path`; a non-default `config_path` a running daemon reports is checked the same way before the stop (the daemon reports it absolute, resolved at its own startup, so the check holds from any directory); the global `--token` both forwards to the spawned daemon and authenticates this CLI, and a readiness probe that `start`'s own daemon refuses (401/403/429, carrying the id) is a started daemon: exit 0, with a stderr note that later commands need `--token` or `MCUSCOPE_TOKEN`; once an answer carries the id, `start` makes the local pid record name its own spawned process, replacing a record that names another pid (a racing loser's that landed last; stderr `note: <pid file> named pid N; it now names this start's pid M`), unless it already names that process or the serving daemon; a start's first write never replaces a live record, and takes a stale one only while it still names the dead pid (a live one gets stderr `warning: <pid file> names another process; replaced only if this start's daemon answers`); a losing start removes only a record that names its own child, and every such removal (the CLI's, the daemon's on exit, a stale record's by `claim` or `stop`) puts back a record written between its read and the removal, so `stop` finding a stale record changed meanwhile leaves it (`... changed or could not be moved, so it was left as it is`, exit 1); a put-back that fails keeps the copy beside the record and says `could not put back <pid file>, which names pid N: <error>; it is kept as <file>` (`names no readable pid` for an unreadable copy) (after `warning: ` from `mcu`, `mcuscoped: ` from the daemon); `stop`, `status` and the pid record do not use the id itself; a systemd user unit is also provided as a Linux convenience |
| `mcu config path` | Print the default `config.toml` location (3.3) |
| `mcu ai-guide [TOPIC]...` | Print a usage guide written for an AI agent (see 6): the start page, or the page of each topic named, or `all`. An unknown topic is a usage error that lists them. `--json` prints `{"guide", "topics"}` |

`--eol none|lf|crlf` overrides the port's line ending for that one send; omitted, the port's own setting applies.
`mcu sysrq` refuses more than one character, and needs the target's kernel SysRq enabled with its console on that UART.

`--from`/`--to` take `[YYYY-MM-DDT]HH:MM[:SS[.fff]]`, local time, today unless a date is given (an overnight window needs the date form); `--from` after `--to` is a usage error.
Rows print their time cut to the millisecond, so a `--to` with three fraction digits includes the whole of that millisecond, and with it the row it was copied from.
`--from` maps to `since_ts` and `--to` to `until_ts`, both applied by the daemon (3.4); `--last-ms` is converted to one absolute `since_ts` before paging, counted back from the daemon's clock (`/status` `now`) or an ended `--session`'s newest line, so a walk that takes time does not slide its old edge (`purge --before-days`, `plot channels --active` and every printed age use that clock too); that anchor plus the 10 s window slack becomes its `until_ts` (the smaller of it and `--to`), the ceiling the daemon gives a `last_ms` window (3.4).
`--last-ms` takes 0 to 10^15 (1 to 10^15 on `mcu assert`, whose daemon refuses an empty retrospective window); outside that range it is a usage error.
The bounds are not alternatives: every one given is applied, so `--session`, `--last-ms`, `--from` and `--to` intersect rather than replace one another (9.2), on `mcu lines`, `mcu log export`, `mcu can dump`, `mcu can ids` and `mcu plot export` alike.
`--decode` renders `!ps` rows as `s<sid> name=value ...` from the stream's `!pd`: enum labels, bit lanes joined by `|` (`-` when none set), unit appended (`vbat=25.54V`); an ad-hoc `!p` row renders as `p:<names> name=value ...`.
`!pd` rows themselves are dropped and a sample with no known definition is shown raw.
Definitions are taken as of the window's first row, the newest per port and sid (looking back at most 20000 rows, as the daemon does, and past a `--session` start), and every `!pd` inside the window is applied as it is passed, including those a `--match`/`--chan` filtered out of the output, so a stream redefined mid-window decodes each part with its own definition.
Numbers are rendered with 6 significant digits (`plot export` has them in full), and `--changes` compares them as rendered.
`--changes` prints a stream's sample only when a rendered field differs from that stream's previous one; `--names` restricts the rendered fields (a lane name selects its group) and drops samples with none left; either implies `--decode`.
`--deadband N=V,...` (repeatable) makes `--changes` treat a numeric move of V or less in field N as no change, measured from that stream's last printed sample, so a slow drift still shows.
A field with no band shows every change, and an enum label or a lane group always does.
It is refused without `--changes`, and for a bad item, in the words `/plot/export` uses (9.2); a name that banded no rendered numeric field in a finished result is named on stderr (`warning: --deadband X: ...`), since one command often spans boards.
`--no-data` leaves out the plot and CAN data lines (3.4 `data=0`).
With `--names`, a sample carrying a named field stays, decoded; the rest go.
So `mcu lines --no-data --names state,vbus --changes --deadband vbus=1` is the firmware's text with its state changes between.
A `--names` entry no sample in a finished result carried is named on stderr (`warning: --names X: no sample in the window carries that field`); a `tail -f` follow does not judge it.
`--match` applies to the raw line, never to the decoded text (so do `wait` and `assert` patterns), and a decoded `lines`, `tail` or `log export` whose `--match` selected no line says so on stderr (`note: no line matched ...`); `tail -f` applies it to live rows itself, in the daemon's dialect and 200-character limit (3.4). In `--json` mode the decoded text is in `decoded` and replaces `raw`.
`mcu log export` streams the window from `/lines/export` (3.4), which renders it daemon-side: text without `--json`, JSONL with it, CSV with `--csv`.
`--csv` and `--json` are two output formats and refuse each other.
`--limit N` (newest N) and `--decode`/`--changes`/`--names` need the rows themselves, so those page `/lines` a page at a time rather than holding the window whole, and `--csv` refuses them.
Either way `-o FILE` prints `wrote N lines to FILE` (with `--json`, `{"file", "lines", "bytes", "truncated"}`).
Every `-o` (`log export`, `plot export`, `can dump`, `session export`) is written whole or not at all: the bytes go to a temp file beside the file `FILE` resolves to, created only once the daemon has accepted the request and moved onto it on completion, so a refusal, a stream that dies mid-transfer or a signal leaves `FILE` as it was (a kill can leave a `.mcu-*.partial` temp behind). A rename that fails names `FILE` and removes the temp. Where no temp file can be created beside it (a read-only directory), `FILE` is written directly, with a stderr warning that an interrupted export leaves it partial. A replaced `FILE` is a new file: hard links to the old one keep the old bytes, and its owner, ACLs and extended attributes are not carried over.
On POSIX a `FILE` that is the command's own stdout (`/dev/stdout`) is written to that stdout, whatever it is redirected to, so `>> log.txt` keeps what the file held. The summary (`wrote N ...`) then goes to stderr as text, `--json` included.
A symlink is kept and the file it resolves to replaced, keeping that file's mode; a FIFO or device (`/dev/null`) is written in place, never replaced.
`-o -` is a usage error on every command that takes `-o` (`mcu log export`, `mcu plot export`, `mcu can dump`, `mcu session export`): the token would name a file called `-`, and stdout is what omitting `-o` gives.
On the same commands an empty `-o`, one ending in a path separator, and one whose final path (after `--bundle` appends `.zip` to an extensionless name) is a directory are usage errors.

With `--json`, every command prints exactly one JSON object (the API response, lightly wrapped), no prose.

The exception is a command that emits rows one at a time: it prints JSONL, one object per line, because a `-f` form is an unbounded live stream that no single object could hold, and a bulk dump would have to be buffered whole to wrap it.
Today that is `mcu log export`, `mcu tail` and `mcu can dump`.
All stay parseable line by line, which is why notes and warnings go to stderr in every case, `--json` or not.

On these commands a fatal error appends its `{"error", "kind", "exit_code"}` object as the final JSONL line rather than replacing the stream.
A stream cut at `-n`/`--limit` says so only in the stderr `note: results truncated at N rows`, since every line of the stream is a row.
A follower that has already consumed rows needs an in-band statement of why the stream stopped, and stderr is not in the stream.

The list is enumerated here *and* pinned by a test, because an enumeration is what failed before: the sentence was corrected for `mcu tail` while `mcu can dump`, which had the identical shape, went unlisted for another round.
A new per-row emitter fails that test until it is added here deliberately.

Phase 7 adds `mcu plot channels` and `mcu plot export` (see section 9.2).

---

## 5. Firmware monitor module

### 5.1 Files and portability rules

```
firmware/monitor/monitor.h          public API + shim declarations (the contract), the
                                    MON_WEAK portability macro, and a clearly marked
                                    internal section shared by the two .c files (5.1
                                    forbids a private header)
firmware/monitor/monitor.c          core: line assembly, parse, dispatch, response/event formatting
firmware/monitor/monitor_cmds.c     built-in v1 command handlers (can/i2c/spi/gpio/adc/ping/info)
firmware/monitor/port_template/monitor_port.c.txt   every shim stubbed with TODOs; copied to
                                    monitor_port.c (.txt, so a build of every .c skips it)
firmware/monitor/INTEGRATION.md     step-by-step integration into an existing STM32 LL project
firmware/monitor/README.md          what the module is and how the files fit together
```

Core rules: C99, no dynamic allocation, no HAL/LL/CMSIS includes anywhere in `monitor.c`/`monitor_cmds.c`, no floating point, static buffers only, main-loop context only (or, under an RTOS, one recursive mutex around every call).
`monitor.h` declares everything with C linkage when included from C++.
Footprint, measured for 0.6.0 with arm-none-eabi-gcc 13.2, `-ffunction-sections -fdata-sections`, `--gc-sections` and newlib-nano, as the linked total the monitor adds to an otherwise empty program (library members included):

| Calls used | M0+ -Os | M4F -Os | M0+ -O2 |
|---|---|---|---|
| `monitor_init`, `monitor_poll` | 4.8 KB | 4.8 KB | 6.6 KB |
| plus `monitor_plot` | 6.7 KB | 6.7 KB | 9.6 KB |
| plus `monitor_mark` | 7.6 KB | 7.6 KB | 11.2 KB |

- The core uses its own short loops in place of `strcmp`, `strlen`, `strncmp`, `memcmp` and `memcpy`: newlib's Cortex-M4 versions of the first two alone take about 0.9 KB.
- The monitor calls no printf itself, so these hold whether or not the application links one.
  `monitor_eventf` is the exception: it uses `vsnprintf`, about 3.9 KB more (0.2 KB if the application already links printf).
- Link with newlib-nano (`--specs=nano.specs`): against standard newlib, `vsnprintf` pulls in float printf, soft-double and malloc, so a build that calls `monitor_eventf` takes 22 to 29 KB more flash and 1.7 KB more RAM than on newlib-nano (24 to 31 KB and 2.1 KB more than a build that does not call it).
- RAM is 996 bytes on Cortex-M, 1128 once `monitor_plot` is called, 1152 with `monitor_mark` too (the plot registry and the over-long-event notice link only into a build that uses them), 12 more per extra CAN bus, plus about 0.4 KB of newlib stdio state once `monitor_eventf` is linked into a build with no other printf. On x86-64 (gcc `-O2`, objects before `--gc-sections`) it is 1364 bytes of `.bss`.
  The objects: three ~256-byte buffers (RX line, response payload, outgoing line), a 64-byte RX staging buffer, the 4-stream plot registry and the 8-slot app-command registry.
  The port layer's CAN RX queue is on top of that.
- Stack: about 0.35 KB below `monitor_poll` (M0+ -Os, static `-fstack-usage`), plus the bus shims and any registered handler; `monitor_eventf` needs about 0.45 KB below its caller. Exception frames are extra.
- A board without a bus can drop its command family with `-DMON_NO_CAN`, `-DMON_NO_I2C`, `-DMON_NO_SPI`, `-DMON_NO_GPIO` or `-DMON_NO_ADC`: every command of that family then answers `ERR 7 nosup`, as an unimplemented shim does.
  Savings at M0+ -Os (-O2): CAN 1188 (1664) B flash and 20 B RAM (the RX drain and filter go too), I2C 428 (568), GPIO 144 (160), ADC 144 (176), SPI 104 (120), all five 2276 (3104) B.

### 5.2 Public API (contract; implement exactly this)

```c
// monitor.h
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <stdarg.h>

#define MONITOR_LINE_MAX 255
#define MONITOR_PROTO_VERSION 1
#define MONITOR_VERSION "<release>"   // equals the host package's __version__; `info` mon=
// Largest OK payload a handler can return and still be sendable: "<SEQ OK " is up to
// 10 bytes at seq 65535, plus the trailing LF.
#define MON_OK_PAYLOAD_MAX (MONITOR_LINE_MAX - 10)

// Weak-symbol portability for the default bus shims (5.3). Where the toolchain has no
// weak support MON_WEAK is empty, the defaults become strong symbols, and providing your
// own shim alongside one is a duplicate-symbol link error; use an #ifdef-selected stub
// there (INTEGRATION.md section 4). MON_PRINTF has GCC/Clang check monitor_eventf's
// arguments against its format string, and expands to nothing elsewhere.
#if defined(__GNUC__) || defined(__clang__)
#define MON_WEAK __attribute__((weak))
#define MON_PRINTF(fmt_idx, arg_idx) __attribute__((format(printf, fmt_idx, arg_idx)))
#elif defined(__ICCARM__) || defined(__CC_ARM)
#define MON_WEAK __weak
#define MON_PRINTF(fmt_idx, arg_idx)
#else
#define MON_WEAK
#define MON_PRINTF(fmt_idx, arg_idx)
#endif

typedef struct {
    // Pull up to max bytes from the UART RX circular buffer. Returns bytes copied.
    size_t   (*uart_read)(uint8_t *buf, size_t max);
    // Push one complete line (includes trailing \n) atomically to the TX circular
    // buffer. Returns false if it does not fit (monitor drops the line and counts it).
    bool     (*uart_write)(const uint8_t *buf, size_t len);
    // Optional. A port with no clock degrades twice: monitor_mark() emits no @tick, and
    // the 5 s !pd rebroadcast falls back to a fixed poll count (10000 monitor_poll calls).
    uint32_t (*tick_ms)(void);
    const char *name;        // short project id for `ping`
} monitor_port_t;

void monitor_init(const monitor_port_t *port);
// Call from the superloop. Drains RX, dispatches at most one command per call,
// drains the CAN RX queue into events, and rebroadcasts due plot definitions.
// Announces dropped lines (2.3). Cheap when idle. A handler may call it to keep the superloop alive while it waits;
// that nested call skips RX (argv still points into the line buffer), so the next
// command waits for the handler to return.
void monitor_poll(void);

// --- extending the command set (application code) ---
// argv[0] is the command name; write the OK payload into resp (no "OK" prefix,
// no newline). The payload must be NUL-terminated. Return 0 for OK, or a MONITOR_ERR_*
// code; the emitter reports a non-zero code outside 1..9 as 9 (internal), since 2.3 fixes
// the table and a negative code is off-grammar.
// resp_max is the buffer size, NOT the sendable payload size: the response goes out as
// "<SEQ OK <payload>\n", whose prefix is up to 10 bytes, so a handler that fills the
// whole buffer produces a line the emitter must reject with ERR 8 rather than truncate.
// A variable-length payload past MON_OK_PAYLOAD_MAX answers MONITOR_ERR_OVERFLOW.
typedef int (*monitor_handler_t)(int argc, char **argv,
                                 char *resp, size_t resp_max);
bool monitor_register(const char *name, monitor_handler_t fn);   // static table, N=8 extra slots
// `name` must have static lifetime: the registry caches the pointer and registrations
// survive monitor_init, so a stack-buffer name dangles forever.

// Emit an async event line "!<fmt...>" from main-loop context. An over-long line is cut
// at its last space, and each episode of cuts announced once, then counted (2.3). The one
// call that links vsnprintf; cast fixed-width integers to the type the conversion names.
void monitor_eventf(const char *fmt, ...) MON_PRINTF(1, 2);

// Emit a marker (protocol 2.5): "!m @<tick> <text>", the tick taken from the port's
// tick_ms() automatically. Main-loop context only. Returns 0, or MONITOR_ERR_BADARG for
// text that emits nothing: NULL, empty, or only spaces (U+0020, as 2.5; a tab is text),
// and on a clockless port text whose first word is an "@<digits>" tick sigil, which would
// read back as a tick nobody set.
int monitor_mark(const char *text);

// Lines the port layer refused to send (SPEC 5.2). Monotonic during a run; only
// monitor_init() clears it. `info` reports it as txdrop=<n> (2.4), and monitor_poll
// announces new drops as "!e txdrop <n>" (2.3).
uint32_t monitor_tx_dropped(void);

// --- typed plot streams (protocol 2.5) ---
typedef struct {
    char        sid;    // stream id digit '0' to '9'
    const char *body;   // definition body, e.g. "ax:s2*0.00098:g ay:s2*0.00098:g"
} mon_plot_def_t;
// Emit one "!ps" sample line. data points at a packed little-endian struct whose
// fields match the definition in order; len must equal the summed field sizes
// (else MONITOR_ERR_BADARG). The monitor parses each stream's definition once,
// on first use (static registry, max 4 streams), caching field widths; it emits
// each field as big-endian hex and re-emits the "!pd" definition line
// automatically every 5 s while the stream is active. Main-loop context only.
// Returns 0 or MONITOR_ERR_*.
// The body is validated against the whole 2.5 channel-spec grammar at registration, not
// just the widths this parser needs, and a body that fails is MONITOR_ERR_BADARG: a
// stream the host would refuse must not register on the target and then look fine there.
// One gap remains by design: an out-of-range scale exponent such as "*1e999" is
// in-grammar and only the host rejects it.
// Re-registering a sid with a different body is MONITOR_ERR_BADARG; the same body is a
// no-op. def->body is cached as a raw pointer, not copied, so it must have static
// lifetime (a string literal or equivalent), never a stack buffer.
// Performance contract: after the first call per stream, the hot path is a
// length check, nibble-lookup-table hex encoding into a static line buffer, and
// one uart_write call. No printf/snprintf, no division, no allocation. Order of
// a few hundred cycles for a typical 4-channel line. While the port is refusing a due
// "!pd", each call also formats and offers that line again.
// Channel and lane names share one namespace per stream. The first rejection of a
// sid emits "!e plot <sid> badarg def|body|len|full" once (section 2.5), tried again at
// the next rejection if the port refused it (one dropped line, however many tries).
int monitor_plot(const mon_plot_def_t *def, uint32_t tick,
                 const void *data, size_t len);

#define MONITOR_ERR_BADCMD   1
#define MONITOR_ERR_BADARG   2
#define MONITOR_ERR_TIMEOUT  3
#define MONITOR_ERR_BUSERR   4
#define MONITOR_ERR_NACK     5
#define MONITOR_ERR_BUSY     6
#define MONITOR_ERR_NOSUP    7
#define MONITOR_ERR_OVERFLOW 8
#define MONITOR_ERR_INTERNAL 9
```

### 5.3 Bus shims (owner implements per project against own drivers)

Declared in `monitor.h`, referenced by `monitor_cmds.c`, defined in the project's `monitor_port.c`.
Every shim has a default weak (or `#ifdef`-selected stub) implementation returning `MONITOR_ERR_NOSUP`, so a project that has no SPI simply never defines `mon_spi_xfer` and the command answers `ERR 7 nosup`.
A build flag (`-DMON_NO_SPI`, 5.1) gives the same answer without linking the family's handlers.

The CAN bus count is `MON_CAN_BUSES` (`monitor.h`, default 1, `#ifndef`-guarded so a build can pass `-DMON_CAN_BUSES=2` and keep the vendored copy pristine; 1 to 9, enforced at compile time).
It sizes the per-bus software filter table (static, no allocation) and is what `info` reports as `can=<n>`.
A bus in a command outside 1 to `MON_CAN_BUSES` is refused with `ERR 2 badarg` before any shim is called; the shims therefore only ever see a valid `bus`.

```c
typedef struct {
    uint32_t id;
    uint8_t  dlc;
    uint8_t  data[8];
    bool     ext;
    bool     rtr;
    uint32_t tick_ms;       // set by the driver at reception
    uint8_t  bus;           // 1..MON_CAN_BUSES: set by the monitor on TX, by the driver on RX
} mon_can_frame_t;

int  mon_can_tx(const mon_can_frame_t *f);                       // ERR_* or 0
bool mon_can_rx_pop(mon_can_frame_t *f);                         // drain driver's RX queue
int  mon_can_stat(uint8_t bus, uint32_t *rx, uint32_t *tx, uint32_t *err, const char **state);

int  mon_i2c_xfer(uint8_t addr7,
                  const uint8_t *wr, size_t wr_len,              // may be 0
                  uint8_t *rd, size_t rd_len);                   // may be 0; both = wrrd
int  mon_spi_xfer(const char *cs_name,
                  const uint8_t *tx, uint8_t *rx, size_t len);
int  mon_gpio_set(const char *name, bool level);
int  mon_gpio_get(const char *name, bool *level);
int  mon_adc_read(const char *name, int32_t *raw, int32_t *mv);  // *mv = INT32_MIN if n/a
int  mon_info_extra(char *buf, size_t max);                      // optional tokens for `info`
```

Output buffers a shim fills are read defensively, since a shim is third-party code by design:
`mon_info_extra` must NUL-terminate within `max` (and is called with one byte of headroom, terminated by the caller anyway);
`mon_can_rx_pop` need only set the fields it has, the monitor zeroing the frame before every call so untouched fields read as 0 (and a `bus` of 0 as bus 1, so a single-bus shim never sets it);
`mon_i2c_xfer`/`mon_spi_xfer` must fill all `rd_len`/`len` bytes when they answer 0, and the monitor zeroes both buffers first so a short fill cannot put residue on the wire.

`i2c scan` is implemented in `monitor_cmds.c` as a loop of zero-length `mon_i2c_xfer` probes (wr_len 0, rd_len 0 means address-probe; the shim returns 0 on ACK, `ERR_NACK` on no ACK).
Any other probe result (`ERR_NOSUP` from the weak default, `ERR_BUSERR`, `ERR_TIMEOUT`, `ERR_BUSY`) means the bus could not be probed, and the scan answers that error rather than `OK` with an empty or partial list.
Document this convention prominently in the shim comments.

There is no CAN filter shim: `can filter` is the monitor's software filter (2.4), and a shim must not program a CAN hardware filter for the monitor.

The scan response is clamped to `MON_OK_PAYLOAD_MAX` and truncated on a whole address token rather than failing: SDA stuck low makes all 112 probed addresses appear to ACK, and a short list is a more useful answer to that fault than `ERR 8`.
One command line carries at most 128 payload bytes (`MON_MAX_DATA`) for any `i2c wr`/`rd`/`wrrd` or `spi xfer`.

### 5.4 Parser notes

- Line assembly: accumulate into a static buffer until LF; on overflow, discard until next LF, then respond `ERR 8 overflow` if a seq was parseable from the discarded prefix, else stay silent.
- Ignore lines not starting with `>`.
- Tokenize in place (replace spaces with NUL); max 12 tokens.
- Reject rather than truncate: a 13th token, a byte above 0x7F, or an embedded NUL fails the whole line with `ERR 2 badarg`, silently if no seq could be recovered from it.
- The seq must be decimal 1 to 65535.
  A line whose seq does not parse is dropped in silence, since there is nothing to address a reply to.
  A valid seq with no command token is `ERR 1 badcmd`.
- A bare CR is discarded anywhere in the line, so a CRLF sender needs no configuration.
- `monitor_poll` issues at most one `uart_read` per call, into a 64-byte staging buffer, and clamps a returned length larger than that buffer.
  A shim that returns "bytes available" rather than "bytes copied" must not be able to walk the parser into adjacent SRAM.
  A length above `SIZE_MAX / 2` is an int-returning driver's negative error and counts as nothing read: the buffer still holds the previous read, and parsing it would run those commands again.
- Dispatch: two-level lookup, first token then optional second token, over one static table of `{ "can", "tx", handler }`-style rows; registered app commands match on first token only.
- Responses are formatted into the outgoing line buffer and pushed via `uart_write` in one call.

---

## 6. AI integration

Two artifacts, both part of v1:

1.
   `mcu ai-guide [TOPIC]...`: prints a reference in pages, since an agent's tool output is cut somewhere around 30 KB.
   Without a topic it prints the start page: the first commands to run, the list of topics with when to read each, the exit-code contract, the rules that prevent a wrong answer, and the options of every command.
   Each topic is one page of at most 9000 characters: a job (`flash`, `crash`, `console`) or an area (`cmd`, `read`, `can`, `plot`, `assert`, `session`, `health`, `daemon`), with worked recipes; `all` prints everything.
   A command's own name selects its topic where that differs (`wait`, `i2c`, `attach`).
   This lets an agent that only knows "run `mcu ai-guide`" self-serve the details on demand instead of bloating CLAUDE.md.
2.
   `docs/CLAUDE_SNIPPET.md`: a short block (a dozen-odd lines) the owner pastes into `~/.claude/CLAUDE.md`, saying: hardware debug bridge available; check `mcu status`; run `mcu ai-guide` for usage; typical loop is `mcu cmd`, `mcu wait`, `mcu lines`; `--json` for an answer to parse or branch on, text for reading log lines.

**[P2]** MCP wrapper: a separate small stdio MCP server exposing `cmd`, `wait`, `lines`, `can_dump`, `marker` as typed tools, calling the same REST API.
Nothing in v1 may preclude this.

---

## 7. MCU simulator (required for development and CI)

The simulator lives in the host package as `mcuscope.sim` (console script `mcu-sim`; `tools/mcu_sim.py` remains as a source-checkout shim), so an installed daemon can run it in-process: `mcuscoped --sim` autoconnects to it as port `sim` - the zero-hardware demo path.
It speaks the full monitor protocol over one of three transports:

- `sim://<name>`: the simulator core behind a link in the same process, with no socket and no serving thread.
  This is what `mcuscoped --sim` attaches, and what the host test suite drives.
  It is not served by `serial_for_url`: a daemon reaches it only when the simulator's link opener was supplied to it, and a `sim://` device attached to any other daemon fails to open.
- TCP (cross-platform, the standalone default): a listener on `127.0.0.1` (port via `--tcp-port`, default 9900, `0` for ephemeral with the chosen port printed).
  - A daemon attaches with `device = "socket://127.0.0.1:<port>"`.
  This is how `mcu-sim` is reached from another process.
- `--pty` (POSIX only): opens a pty pair and prints the slave path, for attaching exactly like a real `/dev/tty*` device.

Behavior on either transport:

- `ping`, `info` per spec.
- A fake I2C bus: device at 0x48 acting like a simple temperature sensor (reg 0x00 reads two bytes, value slowly drifting), device at 0x50 acting like a small EEPROM (readable/writable 256-byte array).
  `i2c scan` finds exactly these.
- SPI: echoes TX inverted (`rx[i] = ~tx[i]`), cs names `imu` and `flash`.
- GPIO: names `led`, `en_5v` (state retained); ADC: name `vbat` returning a slightly noisy value around 3300 mV.
- CAN: accepts `can tx`; emits a periodic `!can` heartbeat frame (id 0x100, 10 Hz, counter payload).
  - Echoes any transmitted frame back with id+1 after 20 ms, the id wrapping within its own range, so `can tx 7FF` echoes as id 0.
  - Alongside the heartbeat runs a standing multi-id bus, on every transport, so the decoded CAN view has realistic traffic.
    The bus: 0x200 at 2 Hz (dlc 2), extended 0x18A at 1 Hz (dlc 8), 0x321 at 5 Hz (dlc 1), and remote frame 0x400 at 0.5 Hz (dlc 8), the data frames carrying a rolling counter.
  - A second bus (`info` answers `can=2`) carries 0x610 at 2 Hz (dlc 4) and 0x611 at 1 Hz (dlc 2) as `!can2` events, with its own filter and counters; `can2 tx` echoes on bus 2 the same way.
    Bus 1 is exactly the single-bus simulator above, so a fixture written against it never sees a `!can2` line unless it asks for one.
- Narrates itself in plain debug text, so the terminal is readable with no command typed.
  It prints a line on each step of the 1 Hz state machine (`state: IDLE -> ARMED`) and a reading at 0.5 Hz (`vbat=24.98V iout=1.24A temp=41C`).
  A warning-shaped and an `ERR`-shaped line each appear about once a minute.
  Under 2 lines/s in total, and none of it is wire syntax.
  A burst of debug lines follows any `gpio set` (to exercise interleaving).
- Emits an unsolicited marker every 15 s (`!m @<tick> sim marker <n>`), so asynchronous markers have a hardware-free path.
- `mark <text>`: answers `OK` and emits a firmware marker (`!m @<tick> <text>`), the simulator's stand-in for `monitor_mark()`, so the marker path is exercisable end to end with no hardware.
  Empty text is `ERR 2 badarg`.
- `sim ...`: simulator-only fault controls, answered `ERR 1 badcmd` by a real monitor.
  - `sim can[N] state <active|passive|busoff>` sets the `state` that `can stat` reports for that bus, and `sim can[N] err <n>` its `err` counter (decimal, 0 to 4294967295), so the three states and a non-zero `err` have an end-to-end path.
  - `sim fail <code|name> [n]` answers the next `n` commands (default 1, at most 1000) with `ERR <code> <name> injected`, so every error code of 2.3 can be provoked on demand; `sim fail off` cancels it.
    Any command is failed, `ping` and `info` included, but `sim` itself never is.
  - A bad argument is `ERR 2 badarg` and changes nothing.
- Flags to inject faults: `--drop-response N` (swallow the response to the Nth command), `--garbage` (occasionally emit binary junk; bypasses the outgoing sanitizer by design, so it stays a real fault injector).
  `--symlink PATH` gives the `--pty` slave a stable name.
  RTR and extended-id coverage needs no flag: both are on the standing CAN bus above.
- `--plot`: exercise both plot formats.
  - Ad-hoc `!p` lines at 20 Hz with three channels (`sine`, `noisy` being the first plus noise, and `rpm` around 2400, whose magnitude exercises independent y scales).
  - A typed stream (`!pd 0 tri:s2*0.01:V ramp:u2*0.1:mA ftest:f4:degC` with `!ps` samples at 20 Hz, ftest being a slow sine so f4 decode is visually verifiable), including the 5 s `!pd` rebroadcast.
    Each channel declares a unit and the first two a scale, so the unit and scale paths have more than one channel behind them.
    `ramp` steps once per sample and wraps at 256 (0 to 25.5 mA over 12.8 s), under `--demo` too.
  - A `--plot-late-def` flag delays the first `!pd` by 5 s to test the undecodable-sample path.
  - Two further typed streams exercise the digital/enum panel: `!pd 1 state:u1:=0=IDLE,1=ARMED,2=RUN` stepping every ~1 s, and `!pd 2 gpio:u1:/led,irq,pwm_en` as packed bits at mixed rates.
- `--demo`: what `mcuscoped --sim` runs, so the web UI's default sidebar can hold the CAN table, one analog chart and the digital/enum panel at once.
  - It implies `--plot` without the ad-hoc `!p` stream (given with `--plot` it still drops `!p`), leaving typed stream 0 as the one analog chart.
  - The standing CAN traffic is cut to one id per table feature: the 0x100 heartbeat (a changing standard id), extended 0x18A, remote 0x400, and 0x610 on bus 2.
  - The typed signals are slowed so each trace and lane reads at the UI's 30 s window and still moves at 5 s.
    `tri` a 10 s triangle, `ftest` a 24 s sine, `state` stepping every 6 s (the narration follows it).
    `led` toggling every 2 s, `irq` a 300 ms pulse every 2.5 s, `pwm_en` 1 s on and 2 s off.
    `--plot` keeps the faster set above.
- `--flood N`: emit N extra plain debug lines per second, catching up on whatever is owed since the last serve pass so the requested rate is met regardless of poll timing.
- `--flap SECONDS`: drop the TCP client after that many seconds and accept the next one, to exercise reconnect handling without hardware.
  - Every reconnect, flapped or not and on either transport, meets a simulator that restarted clean, as a power cycle would leave a board.
  - This is how the capture path and the web UI's high-rate behaviour are exercised without a real board that can saturate a link.
  - The catch-up is capped at 5000 lines per serve pass, so a scheduling stall never produces one enormous write.
  - A backlog past that cap is a stall, not a hiccup: the flood resumes at its rate from now and the backlog is dropped, since the lines are synthetic.

The simulator doubles as executable documentation of the protocol and lets the owner try the whole system with zero hardware on either OS.
`mcuscoped --sim` attaches to it in process, and a standalone `mcu-sim` is attached over its TCP socket (or pty) exactly as a real port would be.

---

## 8. Testing strategy

The `host/tests/` suite, roughly 3 minutes with `-n 4`, no hardware and no daemon subprocess by default.
`docs/ARCHITECTURE.md` "What the tests attach to" is the authority on which tier attaches to what and why; the tiers themselves are:

- `host/tests/test_protocol.py`: pure unit tests for line classification, command formatting, response parsing, `!can` decoding, seq lifecycle including timeout and late-response handling.
- `host/tests/test_e2e.py`: a fixture stands the daemon up in process (uvicorn on a background thread, ephemeral HTTP port, temp db) with its port attached to the simulator over `sim://`.
  - It then exercises the REST API and WS end to end.
  Covered: cmd ok/err/timeout paths, wait with and without send, lines queries, can dump, marker, WS tail, sim fault flags.
  No subprocess, so it runs identically on Linux and Windows.
- `host/tests/test_cli.py` is the CLI tier: it spawns the **installed `mcu` console script**.
  - `python -m mcuscope.cli` is not the artifact a user runs (different program name in every message, CWD on `sys.path`).
  A declared but missing console script fails `test_scaffold.py` rather than skipping.
- `host/tests/test_reconnect.py` covers the port going away and returning.
- The serial transports keep their own tests, because `sim://` exercises neither.
  - The TCP listener and one whole-stack run through pyserial's `socket://` handler in `test_sim_tcp.py`.
  - The POSIX-only `--pty` path in `test_sim_pty.py` (skipped on Windows).
  A stack test that means "this device never connects" uses an unopenable device name, which is a real failure, not a stand-in for one.
- The rest are grouped by the module under test, never by review round: `test_<module>_<area>.py` (`test_store_*`, `test_server_*`, `test_cli_*`, `test_serial_link_*`, ...), so a change to one module runs with its own files.
  - A test pinning a flow across modules goes in a `test_flow_*.py` file.
  - `test_security.py` holds the hostile-input and bind-policy guards.
  Per-feature files cover assert, sessions, plot, config, pidfile and the update check.
- Web UI JavaScript: `host/tests/test_webui_js.py` runs `node --test` over the `*.test.mjs` files in `host/tests/webui_js/`, against the shipped `webui/*.js` modules under a hand written DOM stub.
  No npm packages, no browser driver; skips cleanly without node 22+.
  Logic reachable only through a laid-out canvas is out of the stub's range and belongs in a DOM-free module instead, as `timewindow.js` does for the time-to-pixel projection.
- Firmware: `monitor.c`/`monitor_cmds.c` must compile with a host compiler.
  `firmware/tests/` holds a host-side harness (fake shims, feed lines in, assert responses), wired into pytest by `test_firmware_monitor.py` through a makefile and skipping cleanly with no compiler.
  It is built and run twice, plain and under ASan/UBSan, which is what makes the reject-rather-than-truncate paths in 5.4 worth asserting.
- Real-hardware smoke checklist in `INTEGRATION.md` (manual, not CI).

---

## 9. Web UI (phases 6 and 7)

The UI is a browser page served by `mcuscoped` itself: an enhanced serial terminal for viewing traffic and decoded data, occasional manual commands, port setup, and (phase 7) realtime plotting.
It is purely another client of the REST/WS API and must not add any code paths to the serial or storage core beyond the endpoints already specified (plus the plot ingest in 9.2).

### 9.1 Phase 6: terminal, setup, decoded CAN view

Technology constraints: static files in `host/mcuscope/webui/` mounted by FastAPI at `/ui` (redirect `/` to `/ui`).
`index.html` is served with the daemon's version in `<meta name="mcuscope-version">` (its `__MCUSCOPE_VERSION__` placeholder) and an ETag of the stamped page, so a page restored from cache knows which build it is.
**No build step, no npm, no CDN or network fetches** (must work offline): one `index.html`, one `style.css`, and vanilla-JS ES modules split by panel.
The modules: `app.js` plus `api.js`, `state.js`, `terminal.js`, `plots.js`, `digital.js`, `can.js`, `cmdbar.js`, `settings.js`, `statusbar.js`, `theme.js`, `chrome.js` for the shared colour store, colour picker and window selector, `freeze.js` for the pause-all surface registry, `plothistory.js` for the stored samples behind the ones the page holds, `pane.js` for the pane model, `timewindow.js` for the time-to-pixel projection and the shared time axis, `markers.js` for the marker lines on the charts and lanes, `layout.js` for the sidebar layout and the chart titles, windows and hidden channels remembered per browser, and `exportdlg.js` with `exportrange.js` for the shared export dialog and the range it remembers.
No framework.
Logic reachable only through a laid-out canvas or a dialog lives in the DOM-free modules (`pane.js`, `timewindow.js`, `markers.js`, `plothistory.js`, `freeze.js`, `layout.js`, `exportrange.js`), because the test DOM stub cannot lay one out and untestable drawing code is where the bugs hid.
The original "roughly 1200 lines total" guidance has been overtaken by the digital/enum panel and the plot work; treat the no-build-step, no-network rule as the hard constraint and the size as advisory.
Dark theme default (it is a terminal, after all).
In both themes hint text (`--text-faint`) meets WCAG AA (4.5:1) on every surface it sits on and stays quieter than label text (`--text-dim`).
The light accent as text meets AA on every light surface, including over its own `--accent-soft` tint.

Layout is a terminal column beside a resizable right sidebar holding the CAN table and the plot/digital panels.
Sidebar chrome: a CAN / Plots / Both switch, hide (with a reopen tab), an expand toggle that widens the sidebar for chart work, and draggable dividers that double-click back to their defaults.
The sidebar divider is also a focusable separator: Left and Right resize it by 20 px (100 with Shift), clamped and remembered like a drag.
Below 860 px the sidebar stacks under the terminal and is always shown; a saved hide applies again in a wider window.
A window too low for the panels (560 px, or 900 px when it is at most 600 px wide) scrolls as a page, with the panels at a fixed height.
The sidebar view (CAN / Plots / Both), its width, the expand and hide state, and the CAN cap persist per browser (localStorage), validated on read: a width saved in a wider window is clamped to leave the terminal its column, expand is a share of the current window, and the CAN cap is a percent of the sidebar body.

Three keys work from anywhere but a text box, a select or an open dialog, and never with Ctrl, Alt or Meta; the tooltip of what each reaches names it:

- `/` puts the caret in a pane's regex box: the pane holding the focus, else the last one.
- `:` puts it in the command box.
- Space presses pause-all, only while nothing has the focus: on a focused button it is that button's key, and in a scrollback it pages.
  Where the button the keyboard was on has just gone away, the next Space is taken as meant for it and does nothing.

Panels:

- **Status / setup bar**:
  - A request the page made on its own (the status poll, a backfill) that the daemon refuses 401 opens no prompt, which would take the keys of whatever is being typed: a `token needed` badge shows beside the daemon chip, and a click on it, or the next request a user action makes, asks for the token.
    Such requests leave out a token the daemon has just refused, trying it again once a minute, so a page left open cannot lock its own address out (3.1).
  - The daemon version beside the brand.
    When `/status` reports a version other than the one the daemon stamped into the page it served, a `daemon updated: reload` badge offers a reload: the open page is still running the old build's modules.
    A page carrying no stamp compares against the first version it saw.
  - A daemon chip with the address and the total lines/s (`rx N/s`), whose hover adds uptime and capture size.
    While nothing answers it reads `daemon unreachable` and its hover gives the command that starts one.
  - Then one chip per port (below), or `no ports attached` when the daemon reports none.
  - "Attach" opens a dialog:
    - Device dropdown populated from `GET /devices` (port name and description); attaches the port name as picked.
    - "Bind to this device" box, shown only when the picked device has a by-id path: attaches that path instead, so the attachment follows the device rather than the port.
    - Baud dropdown (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1M, 2M, 3M, plus a custom field).
    - Serial number field (optional) and a line-ending select (LF, CRLF, none), both sent on the attach and written to the config with the values the attach used.
    - `Identify the board (sends "ping")` box, ticked by default (`identify`).
    - `Reconnect automatically when MCUscope starts` box: also saves the port to the config file.
    - Alias text field, prefilled from the device as `mcu attach` derives it (the path's last component, `board` for a URL) until the user types one.
  - Clicking a port chip's name opens the same dialog filled in for that port, titled `Port <alias>`, with **Apply** in place of Attach and the alias fixed.
    - Applying attaches the port again under its alias (`POST /ports`); nothing is attached when no attach value was changed, and a released port stays released.
    - The reconnect box shows whether the saved config attaches the port at start; unticking it saves `autoconnect = false`.
  - A port chip shows:
    - The alias, and the board behind it (`target`, what it answered to `OK monitor`; not repeated when it equals the alias).
    - A lines/s figure in a reserved fixed-width box, derived from the `lines_rx` delta between two status polls.
    - The short port name it landed on (`resolved_device`) and the baud rate.
    - What a connected port with no new lines is doing, as `mcu status` says it: `812 B, no line ending` in the warning colour, `pending: <text>`, `nothing received`, `silent 10m`.
    - Its dropped-line and `write_failures` counts (a port that receives but cannot send is critical, as `mcu status` calls it DEGRADED).
    - In its hover: description, the requested device string when it differs, `last_write_error`, and a disconnected port's `disconnect_reason` in plain English.
    - Those sit in the hover so a by-id path cannot wrap the bar.
    - While disconnected, a short reason on the chip itself (`no device`, `open failed`, `link lost`, `opening`, `disconnected`), in the warning colour when it is a fault.
  - The chip's dot is the connect switch: green -> click disconnects (`POST /ports/{alias}/disconnect`, held, red); red -> click reconnects.
  - Detach button per port; a chip disconnected by device loss also offers **reconnect** (`POST /ports/{alias}/reconnect`), which skips the remaining backoff wait after a replug.
  - A light/dark theme toggle sits in the bar.
  - Dialogs:
    - Errors show inline in the dialog.
    - Every dialog is named by its heading (`aria-labelledby`), and its field hints are attached with `aria-describedby`.
    - It focuses its first field on open.
    - Enter submits it except from a textarea or a button (Settings: Enter saves the section the field is in).
  - Every segmented control (`role="radiogroup"`) is one tab stop on the checked button.
    - The controls: the time base, the sidebar view, cmd/raw, each chart and lane window selector.
      The zoom chip beside a selector is a plain button, a tab stop of its own.
    - The arrow keys move the tab stop and the selection together, wrapping and skipping disabled or hidden buttons.
  - A failed action outside one (detach, disconnect, reconnect, session start or stop, an export or history fetch) flashes the daemon chip and leaves its reason in a one-line strip under the bar.
    A long reason wraps in the strip and scrolls past six lines.
    The strip stays until dismissed, replaced by the next failure, or cleared by the next such action that succeeds; a status poll does not clear it, since every action polls straight after.
- **Terminal view**: one or more independently-filtered terminal panes laid out side by side.
  - Add a pane or close one at any time (minimum one pane), so the operator can watch, say, "board-a CAN events" next to "sim debug" next to "everything".
  - Each pane owns its filter controls (port selector, channel chips, the DATA chip, client-side regex match) and its autoscroll state.
    - A pane set to one port also shows the daemon's own rows (port `""`), as a `port=` read returns them (3.4), so the pane and its export hold the same lines.
    - Each channel chip's tooltip gives its full name and what the channel holds.
    - DATA shows the plot and CAN data lines (3.4 `data`), which are part of the event channel.
      It is off in a new layout, and in one stored before the chip existed: the charts and the CAN table show those lines decoded, and at a sensor's rate they push the text off the screen.
      The footer counts the ones the pane leaves out of the lines the page has loaded (`N data lines hidden`), and a pane left empty by that says so.
      Turning DATA on turns EVT on, and turning EVT off turns DATA off.
    - The regex box takes the free space of its toolbar row, up to 480 px.
    - The regex is JavaScript's, with `.` matching any character and `\s` read as the daemon's ASCII set `[\t\n\v\f\r ]` (3.4), and its export and history pages send it to the daemon's `regex`.
      One difference stays: `.` takes a character outside the BMP (an emoji) as two in JavaScript and one in `regex`.
    - It matches a line as captured or with its colour codes removed, as the daemon does (3.4).
    - A construct the two read differently is refused in the box with the reason, so the pane and its export select the same lines: `\A`, `\Z`, `\p{..}` and every letter escape but `\b \B \d \D \s \S \w \W \f \n \r \t \v \xhh \uhhhh`, backreferences, a POSIX `[:..:]` class, `{,n}`, and a set opening with `]`.
    - A pattern too slow for the page is dropped, with the reason in the box, and the pane shows its lines unfiltered.
      JavaScript cannot stop a match under way, so one that hangs the page leaves a note in localStorage: the next page load brings those patterns back in their boxes but switched off, until they are edited.
  - A single shared toolbar control selects the time base for all panes at once: host receive time, MCU tick, relative from a common zero anchor (see 9.2), or delta to the previous displayed line.
    - It drives the plot x axis too, alongside pause-all and clear-all.
    - Under delta the charts stay on host time, which the delta button's title and the Plots head (`x: host (delta is terminal only)`) both say.
    - A pane's timestamp column is right-aligned at the widest stamp that pane has drawn in the current time base, so rows stay aligned as a stamp gains a digit; it never narrows while scrolling.
  - All panes are fed from a single shared client-side line buffer: on load the page backfills the last 200 lines from `GET /lines` and then appends live from one `/ws` subscription (all ports).
    Each pane renders the subset of that buffer matching its filter, keeping at most 5000 lines in view (drop oldest).
    A live pane with a filter (DATA off is one) that finds fewer than 200 lines there asks `GET /lines` for one page of its own, on load, on a filter change and on resume.
    On load the lines show as soon as they are in, before the plot and CAN history.
    A paused pane resumes when the user scrolls it to the bottom; one that reaches the bottom by growing stays paused.
    Resuming, a reconnect and the end of a flood add the lines that arrived to the ones the pane has; they do not cut it down to the shared buffer.
  - Lines the page never received show as a divider in every pane: `gap: N lines shed by the live stream` for a `{"gap": n}` notice (3.4) or for live rows the page dropped while its first backfill ran, `gap: N lines not loaded` where a reconnect's backfill stopped short.
    A reconnect whose backfill failed leaves that divider too, at the next page of lines the page gets.
    N counts at most the ids missing between the rows on either side, and a divider is not one of a pane's `N lines` nor of its `N new`.
    The divider's tooltip says the lines are kept in the capture unless retention or a purge has removed them since, and that an export includes them; a `not loaded` divider also says that scrolling to the top, or `search older`, loads them while it is the pane's oldest row.
    The charts and lanes break there too (9.2).
    Scrolling to the top of a pane whose oldest row is a divider (or `search older`, where it cannot scroll) loads the lines below its oldest line, which is what fills the hole the divider names.
    Once a page reaches the bottom of that hole, or the walk ends, the divider goes; a partly filled hole keeps its divider ahead of the page, counting only the lines still missing.
  - A pane with no lines says why in one line.
    The reasons: no ports attached, waiting for the first line, cleared, no channels ticked, only data lines loaded (`N data lines hidden: tick data above to show them`, or with a regex `No match; N data lines not searched: tick data above`), no loaded line on the ticked channels or port, or `None of the N loaded lines match` the regex.
    N counts the loaded lines the other filters let through, never the capture, which may hold a match further back.
    Any longer explanation (the attach and `--sim` routes, that clearing keeps the capture) is the line's tooltip, as for every empty state (CAN, plots).
  - The pane footer says that double-click copies a line; on a paused pane it says instead whether scrolling to the top will load older lines from the capture.
    - One top hit reads at most 5 pages of 200 lines for rows the pane's filter matches.
      A walk that found none says `no match in the last N lines` and offers `search older`, which reads the next 5 pages: the view is already at the top, where no scroll can ask again.
    - A paused pane whose lines do not overflow it, that its filter leaves empty, or whose view is already at its top cannot be scrolled there.
      While the capture may hold older lines, its footer says `older lines not loaded` and offers the same `search older`.
    - So does a live pane that shows no line; there the click pauses the pane first, as a scroll up does.
    - A pane takes at most about 5000 lines from the capture.
      A walk that stops there says `view limit reached (5000 lines); older lines are in the capture`; `no older lines to load` means the capture holds none for that filter above the pane's clear point.
  - **Jumps** show the capture around one line, however old, in place of a pane's own lines.
    - `show around`, a button on the line under the pointer, is offered in a pane whose regex or channel filter leaves lines out.
      It takes those two filters off and shows the line among its neighbours. The port and DATA filters stay.
    - The toolbar's `go to` box takes every pane to one moment, each under its own filters; one that `show around` took off comes back.
      It reads a host time as `mcu lines --from` does (`14:05`, `14:05:30.250`, or with a date, `2026-01-31 14:05`), or `#1234` for a line id, in every time base.
      A time with no date is the latest one that is not in the future. The box is left holding the date and time landed on, and is marked when its text is neither form.
    - A jump lands on the line asked for, or on the first one after it that the pane's filters let through (the last one, where none follows), highlights it and puts it mid-pane.
    - It pauses the pane and reads the capture up to the line the pane is frozen at. A jump to something newer first moves the freeze to the newest line.
    - Scrolling to the top loads older lines as above, and to the bottom newer ones: 200 lines a page, at most about 5000 each way.
      A walk down whose filter matches nothing stops after 5 pages with `no match in the next N lines` and offers `search newer`, as does a view too short to scroll. Reaching the bottom does not resume the pane.
    - A jump shows lines from before the pane's clear point too, since it names them.
    - Data lines left out of a jump are named in the footer (`data lines hidden`) without a count.
    - A filter changed during a jump asks the capture again around the same line.
    - The footer's `back` returns to the view the jump replaced: its lines, scroll offset and filters, live again if it was live and nothing has paused it since. A jump that fails goes back the same way.
      Resuming, by the pill or the jump-to-latest control, ends the jump too; the filters `show around` took off come back, less any the user has set since.
      So do clearing the pane and a CAN id click, which both leave it paused. The page stores the pane's own filters, never the ones a jump took off.
  - Lines are color-coded by channel (debug, cmd, resp, event, marker, sys) with `HH:MM:SS.mmm` timestamps.
    - When a pane's port filter is "all" and more than one port is attached, or its lines come from more than one, each line is prefixed with a small colored port tag.
    - The firmware's own colours are shown: SGR foreground codes 30 to 37 and 90 to 97 (and the first 16 of `38;5;n`) in the theme's palette, a reset or 39 ending them.
      Every other SGR code is read past and never shown, and any other control byte stays as it came.
    - A debug line with no colour of its own is tinted as an error or a warning when it names one.
      Error: the whole words `ERROR ERR FAIL FAILED FAILURE ASSERT FAULT PANIC FATAL` in capitals, `[E]`, `<err>`, or a leading `E (<digits>)`.
      Warning: `WARNING WARN WRN`, `[W]`, `<wrn>`, or a leading `W (<digits>)`.
      The list is fixed. It is a reading aid only: it filters nothing and no verdict uses it.
    - Copying a selection across lines gives each selected line whole, as `mcu lines` prints it (host time, `[port]` while the tag shows, channel, text), without colour codes.
      A drag that scrolls the list, or a scroll before the copy, keeps the whole selection; where its first lines have since been trimmed from the pane, the copy says so in their place.
      A selection inside one cell of a line (its text, a marker's label, a timestamp) copies those characters, one that reaches lines of another pane is left to the browser, and a double-click copies the line's text without colour codes.
    - Under MCU tick a line with no tick of its own shows `~` and an estimate.
      - The estimate is the tick of the nearest earlier line from the same port that carries one, plus the host-time gap in ms.
      - With no such line loaded it shows `~-`.
      - A paused pane whose filters leave lines out looks ticks up in the capture for the lines it holds, within 500 lines of each stretch of 5 s and of the line after a `sys` row, so a pane without its data lines has estimates too. After 40 stretches in a row with none, the port is taken to send no ticks.
      - A paused pane's estimates read the anchors as they stood at the pause, plus those its history pages bring, so a long pause does not turn them into `~-`; a hover on such a line puts the chart cursor at the same estimate.
      - A line drawn before the first ticked line after clear-all set the tick zero is redrawn against it.
    - A marker from the host (`mcu mark`, the web UI's Marker, dir `-`) shows its text as typed and carries no tick, even when the text reads `!m @N`: only the target's lines are parsed as `!m` (2.5).
  - Autoscroll is on by default and pauses automatically when the user scrolls up.
    While paused the pane is frozen and its scrollbar stays put; new matching lines are only counted on a "jump to latest" control.
    A pane freezes at the newest line it drew: lines that had arrived but were not yet drawn count as new.
  - Resuming (that control, the pause pill, or, outside a jump, scrolling back to the bottom) folds the buffered lines in and snaps to the newest.
  - "Clear view" clears that pane's screen only, never the database; a clear (a pane, clear-all, or the CAN table's) clicked while the page's backfill is still loading also covers the rows that backfill delivers and the live rows that reached the page while it loaded; live rows arriving after the click still show, unless that backfill also delivered them. Pane layouts persist in localStorage.
- **Pause-all is one state over every freezable surface** (panes, charts, the digital panel, the CAN table), not a fan-out to independent flags:
  - It governs surfaces created *after* it too: a pane added, or a chart built for a stream that first appears, while the UI is frozen comes up frozen.
  - Its label follows the surfaces, so it cannot read "resume all" while anything is live; resuming one surface on its own is enough to change it back.
  - Clear-all empties the views without resuming them. Pause is intent, and clearing is not a request to start moving again.
    A chart paused by its own button comes back paused when its stream next speaks, unless everything was resumed meanwhile.
    A pane added after clear-all starts at its point too, holding none of the lines it cleared (a pane's own clear stays its own).
    It also re-zeros the shared relative-time and tick anchor at that instant.
    The only other thing that moves that zero is a change of capture identity (3.4): the ids and history the old zero was read against are gone, so the UI re-anchors as part of the same reset.
  - A frozen surface keeps showing what it froze for as long as it stays frozen, whatever the client-side buffers do underneath it.
  - Every surface records the highest line id it had ingested when it froze, and each export from it passes that as `id_to` (3.4), so a CSV from a paused chart is the frozen window and not the live edge.
    A surface that can freeze without one is a defect.
  - The high-rate guard below is deliberately **not** part of this state.
    It is automatic rather than intent, and folding it in would let a burst relabel the button "resume all" when the user had paused nothing.
- **Busy stream**: when a pane has 200 lines/s or more to handle, the panes repaint 4 times a second instead of ~30; below that, a new line shows at once.
  - The rate, here and in the guard below, is that of the busiest pane: the lines its port, channels and DATA let through, for a live pane or one with a pattern.
    Lines they all hide (data lines by default) do not count, so a quiet pane stays immediate on a busy board.
    A pattern does not lower the count, since each line must be matched.
  - Each repaint at that rate replaces a whole screenful, so the repaint rate sets the browser's CPU cost.
- **High-rate guard**: the status bar shows a live lines/s readout of all lines received, and once a pane has 2000 lines/s to handle the panes stop being fed row by row.
  - A live pane takes in the second's new lines at once instead, keeping those it had; a paused pane stays frozen.
    When more arrived than the shared buffer holds, the pane is rebuilt from that buffer, so it shows the newest lines with no hole.
  - The rate is measured over the larger of the window's wall time and the capture-time span of its rows, so a backlog delivered after a stalled page does not read as a flood.
  - Hysteresis at 800, and the panes catch up from the shared buffer when the flood subsides.
  - The terminal is the only unbounded consumer: CAN and plots are bounded aggregations and keep updating throughout.
  - The rate window is driven by a timer rather than by arrivals, so the guard cannot latch on when the flood stops.
  - Status-bar readouts that come and go must not move the things beside them.
    - The lines/s figure sits in a reserved, fixed-width box (tabular figures), and the high-rate notice is a separate badge downstream of the port chips.
    Both used to shove the chips sideways every time the traffic changed.
- **Update notice**: when `GET /status` reports `update.available`, the status bar shows a badge naming the new version, linking to the project page, with the upgrade command in its tooltip (see 3.6).
  - Dismissing hides that version and nothing else; a newer release shows the badge again, so one dismissal can never silence the next.
  - The state is the dismissed version string, per browser (localStorage), since it is a reading preference rather than daemon configuration.
- **Capture size**: the daemon chip's hover shows the capture content (`db_content_bytes`, the figure the cap is enforced against), with the cap when one is set and the file size on disk; once the cap has trimmed lines, content against the cap shows in the bar as a warning.
  - A size cap is therefore set against a real number rather than a guess.
  - Once the cap has trimmed lines the size shows in the bar itself as a warning.
  - `rx_dropped` surfaces as a warning on the port chip, since a capture with holes otherwise looks clean.
  - `write_errors` surfaces as a second badge, for lines received and then lost before storage, which is the worse of the two; its hover gives `write_error_detail`.
- **Capture fault**: a badge in the critical colour, `capture stopped: <capture_error>`, `capture unreadable: <db_read_error>` or `capture blocked: locked by another program` (`db_locked_since`), while `/status` reports one.
  - Last of them, in the warning colour, `disk filling up: full in about <time>` (`disk_full_in_s`), with the free space in its hover.
  - The first of those that holds is the text; the hover lists each with what it means.
  - A lock is not listed beside `capture_error`: a stopped capture has no lines waiting.
  - A `db_content_bytes` of 0 beside `capture_error` or `db_read_error` is not a reading, so no size shows.
  - A null `session` beside `db_read_error` is not one either: the session button keeps the run last seen, or the one it has started since.
- **Session button**: a stop names its run (`id`), so a button that is behind cannot end a run another client started.
- **Command box**: single input with a cmd/raw mode toggle.
  - cmd mode posts to `POST /cmd` (timeout field, default 1000 ms) and renders the response inline (ok/err/timeout distinct); raw mode posts to `POST /send`.
    cmd mode trims the typed text; raw mode sends the line exactly as typed, an empty line included.
    The mode is remembered per port alias in the browser; a port never picked for defaults to cmd once it has answered `OK monitor` (`target` in `/status` non-null) and to raw otherwise, so a plain console does not get a seq and a timeout on every line.
  - Up/down arrow history, persisted in localStorage.
  - The picked port persists per browser.
    It is taken up from the first list of attached ports the page sees, and only when it is in that list; otherwise the bar starts on `auto` and a later attach does not move it.
  - The port select's `auto` entry is labelled with the port it resolves to in brackets (`(sim)`), or `(auto)` when it resolves to none, or `(offline)` while `/status` is failing.
    - It resolves to the sole attached port, and to none while several are attached.
      With several attached, a command or raw line under `auto` is refused in the bar until a port is picked, as a write without a port is at the daemon (section 4).
    - A picked port that detaches stays picked, so the next command is refused at the daemon rather than sent to the port that remains.
    - Its value stays `auto`, and the other entries are bare aliases.
  - With no port attached the command input and the marker button are disabled and say to attach one; the marker text box stays editable, so a label can be typed ahead.
  - The timeout box keeps its space in raw mode, so switching mode does not reflow the bar.
- **CAN panel**: live table keyed by (port, bus, CAN id, standard/extended), built client-side from `!can` and `!can<n>` events on the WebSocket.
  - Columns: id (hex, ext/rtr flags), dlc, latest data, `period` (EWMA of inter-arrival, from the frames' ticks where they agree with the host times, since frames read in one batch share a host time; where they do not, from the host times, except that frames more than 0.5 s apart which a stall held up and then delivered together keep the gaps of their ticks, and that a gap neither can give, after a hole in the stream, is not measured), `age` since last seen; every header has a title saying what it holds.
    Period and age share units (`ms` below a second, then `s`, then `m`); the message count since the table was filled or last cleared is in the row's hover.
    The columns fit the default 360 px sidebar. Data wraps only before the fifth or seventh byte: an 8-byte payload reads as one line when the column has room, else 6 + 2, else 4 + 4.
  - On a page load, and after a capture reset, the table is filled from `GET /can/ids` over the 5 minutes before the page's first lines, so an id sent every 40 s is listed at once.
    Such a row shows the daemon's period and counts its frames in those minutes; its age takes a colour only once the page has measured 3 gaps itself.
  - Lines the page never got (a shed notice, a reconnect with more lines missing than it loads) are made up for the same way: within about a second the table asks `GET /can/ids` for the ids among them, and takes the frame of each id it holds no newer one of.
    Where the daemon refuses to count so many frames, the last 5 minutes of them are asked for instead; an answer that fails is asked for again with the next such hole or reconnect.
    The time across such a hole is not counted into a period. The message count in the hover stays the frames the page received.
  - The table repaints 5 times a second while frames arrive; on a quiet bus the ages alone move, once a second.
    A byte is highlighted for a second from the repaint after it changed in any frame of that id, so a byte that changed and changed back still lights.
    A payload length change or a remote frame lights nothing; a data frame after a remote frame is diffed against the last data frame.
    A paused table keeps the highlight it froze with, and resuming lights nothing that moved while frozen.
  - `age` counts from the daemon's clock (`now` in `/status`), or from the newest row seen when the daemon sends none.
  - `age` is plain text while fresh; only a periodic id takes a colour.
    - Periodic: at least 3 gaps measured, with a mean deviation (EWMA) of at most half the period.
    - A periodic id is `--warn` past 5 missed periods and `--crit` past 10, with 250 ms and 500 ms floors for delivery jitter.
    - An irregular id, or one with fewer than 3 gaps, is never coloured: silence from an event-driven or one-off id is not a fault.
  - This gives the classic CAN-tool "latest state per id" view.
  - A filter box in the head shows only ids whose displayed hex contains the typed text (case and a `0x` prefix ignored), or lies in a typed range (`200-2FF`, inclusive); it applies to a paused table's snapshot and survives `clear`.
  - A strip between the head and the table has one line per (port, bus): a bitrate choice, the bus load, and a `check` button for the controller's state.
    - The load is the share of the last 5 whole seconds that the received frames held the bus at the chosen bitrate, stuff bits and the gap between frames counted; `load -` without a bitrate, since the monitor reports none, and while the page's stream is down or still fetching the lines it missed, and while the last status poll (every 5 s) had the port not connected or the capture locked by another program. For the 5 s after such an interruption it is a lower bound, `≥`.
      It is an estimate from below: frames the board sent, filtered out or could not print are not in it, and it reads `≥` while lines the page never got fall in those seconds.
    - The bitrate is kept per (port, bus) in `localStorage` (`canBitrates`).
    - `check` sends `can stat` (`can<n> stat`) to that port and shows the state and `err`, `--warn` when passive and `--crit` when bus off, with the whole answer and its time in the tooltip. The page never sends it unasked: each one is a command in the capture.
    - A paused table's loads are those of the moment it froze.
    - A window narrow or short enough to stack the panels hides the strip in the Both view, where the table needs the room.
  - Clicking an id filters the last terminal pane to that id's raw frames (the pane's regex, in `!can` grammar: either id case, `!can1` for bus 1, runs of spaces, and standard told from extended).
    The click also sets that pane's port to the row's port and turns DATA on, and its event channel with it, since the frames are data lines of that port.
    - `unfilter` in the panel head restores the pattern, port, event channel and DATA state the first click replaced, on each pane still showing the clicked pattern, including a pane added as a copy of one, and after a reload.
      It goes once no open pane holds a clicked pattern.
    - It leaves a pane whose pattern was edited since alone, and a port picked since.
  - The table is a pause-all surface like the panes, the charts and the digital panel.
    - Its own pause button freezes the rendered rows and their ages at a snapshot.
    - Its export then carries that freeze as `id_to` and offers the shown-window mode over the span the frozen table covers.
  - As with plot channel names (9.2), an id is unique only within a port and bus, so two boards both sending `0x100` get two rows, and so do two buses of one board.
  - Rows are grouped by (port, bus) under a divider row (`<port> CAN<n>`, the port in its colour) once more than one group has rows; a single group shows the plain table with no divider.
    Rows of a bus other than 1 carry a per-bus background tint from the port palette, so a group stays identifiable when scrolled past its divider; bus 1 is untinted, matching its unmarked wire form.
    Clicking a divider collapses its group to the divider plus its id count; the collapsed set persists in `localStorage` keyed by the divider text.
  - `clear` empties the table (view only).
  - `export` opens the shared dialog below, whose table-snapshot choice downloads exactly what is on screen, built client-side.
    - Collapsed groups are included, and ids the filter hides are left out.
    - Its `bus` column is always present, as in `/can/frames`.
  - An empty table says in one line that the board prints `!can` lines; its tooltip gives the grammar with an example and names `firmware/monitor/INTEGRATION.md` and section 2.5.
  - In the Both view the section fits its rows up to a cap, 45 percent of the sidebar by default, and scrolls past it; dragging the divider sets the cap and double-click restores 45 percent.
    While the table is empty the section folds to its head, which then reads `no frames yet` (the grammar and doc pointers in its tooltip) and hides the id filter and `clear`.
    Pause and its paused tag stay, so a paused, cleared table can resume, and `export` stays, since frame history outlives a view-only clear.
    The CAN view shows the one-line empty state in the body instead.
- **Export dialog**: one dialog for every panel, opened by that panel's `export` button.
  - The range sits on top and the panel's own options below it.
  - Its heading names what is exported (terminal lines, plot data, CAN frames).
    From a filtered pane a line below the range says which of its port, channel, DATA and regex filters apply.
  - The range is one of three:
    - A recorded session, from `GET /sessions?limit=200`, the open run preselected and marked.
      A remembered session that is no longer in the list says so before falling back to the newest.
      A list not answered within 2 s offers the whole capture, with the reason.
    - A clock span: two local-time fields becoming `since_ts` / `until_ts`.
    - The panel's shown window, offered only while that panel is paused and only when it draws a sample. While a drag zoom stands (9.2) that is the zoom range.
      A chart sends `since_id` one below the first drawn sample's id and `id_to` the last one's, under every time base: the samples of one serial burst share one timestamp.
      The lanes send the same for the exported port's samples inside the window, and a port with none exports nothing. One id range spans the port's lane streams, so an edge inside a burst can add rows of another stream from within that burst, never drop a drawn one.
      Where the lanes' id index no longer reaches the window's lower edge, that side is `since_ts` at the edge's host time, exact to one burst.
      The CAN table sends `since_id` one below its oldest shown row's last frame; its freeze watermark is the upper bound.
      A terminal pane sends its host-time edges and `since_id` one below its first row's id.
  - The chosen range is remembered across panels and page loads, saved on Export and not on Cancel.
    - The open run is remembered as "the open session", not by its id, so the choice moves on with it.
    - It is kept in localStorage, validated on read so a hand-edited value cannot export a span nobody picked.
    - Ending a named run from the status bar points it at that run, and starting one points it back at the open session, so Export never lands on the automatic session that follows a run.
      A run started by any other client counts too, once a status poll shows it.
      The page alone holds this, until a reload or an Export of another choice; exporting that run stores the open session as the remembered range.
      A remembered clock range that no Export has replaced since comes back when it ends.
      A capture reset drops it, and a remembered session with it, since its id then names another run.
    - A `reset range` control returns it to the default, which preselects the open session.
  - A paused panel's freeze watermark rides along as `id_to` in **every** mode, not just the shown window: the daemon intersects every bound it is given, so no range can export past what a frozen surface shows.
  - Clock bounds the wrong way round are refused inline, not sent.
  - Closing the dialog ends an Export still waiting on the session list or its download.
  - After a capture reset (3.4) the open dialog's Export is refused inline (`the capture was reset while this dialog was open; close it and export again`): its watermark, window and session list name the old capture.
  - With no access token an export is first fetched until its headers arrive.
    A refusal is shown in the dialog, which stays open, and so is no headers within 150 s (`no reply from daemon`): the daemon searches the range before it answers, for seconds on a capture of millions of lines and at most 30 s of its own scanning for a regex, which takes turns with up to three other searches. The button reads `Preparing...` meanwhile.
    An ok answer's body is aborted and the download goes out as a navigation, so the browser streams it to disk.
  - Per panel:
    - Terminal pane: `/lines/export`, carrying that pane's own port, channel, DATA and regex filters as `port`, `chan`, `data` and `match`, in text, jsonl or csv.
    - Plot chart: `/plot/export`, `wide` from a stream chart and `long` from the ad-hoc one, with `decode` (on by default), `changes`, and a `deadband` field that `changes` enables.
    - Digital panel: the same, `long` only, since its lanes may span streams.
    - CAN panel: a `Source` select.
      `frame history (CSV)` and `frame history (candump log)` are `/can/frames?format=csv` and `format=candump` over the ids shown in the table, prefilled but editable (empty means every id).
      They are one port's, as the ids and the candump format are: a `Port` choice appears when the shown rows and the attached ports name more than one.
      The ids prefilled are the chosen port's, and follow the `Port` choice until the field is edited.
      `table snapshot (CSV)` is the client-side table, since latest-per-id is a view the daemon has no equivalent of.
      The ids field is disabled while the snapshot is picked, since the snapshot ignores it.
      Paused, the shown-window mode covers the span the rows the frozen table shows under its id filter came from.
    - The sessions list in Settings keeps its own `.db` export, which is a whole capture database rather than a range, and a bundle (zip) of the same run.
      After a capture reset (3.4) its `export`, `bundle` and `delete` send nothing for a row listed before it: they say so and read the list again, since ids restart.
- **Marker**: text field plus button posting to `POST /marker`, acknowledged in the command result strip; markers render as distinct divider lines in the terminal view.
  Firmware markers (`!m`, section 2.5) render identically, with their `!m [@<tick>] ` wire prefix stripped for display and their tick feeding the shared time base like any other event's.
- **Session control**: a `session` button in the status bar starts and stops a named session.
  Starting opens a dialog for the name (default `run-<local time>`) and an optional note, as `mcu session start --note` takes.
  The daemon's automatic session does not read as "running" here: it was not started by anyone, it covers the whole daemon run, and treating it as running would leave the button permanently offering "stop" with no way to name a run.
  - The running session's name on the button is clipped to one row.
  - Ending a named run from the button shows `<name> ended, N lines` on a line of its own, with a `download bundle` button for the run's zip.
  - While the start dialog is open, a status poll that shows a named run puts a warning in it that Start ends that run.
    A start that ended one (`closed`, 3.4) shows the same line for it; Export stays on the run just started.
    It stays until dismissed or downloaded, another run starts, or the capture is reset.
  - Session names and notes, and device strings and descriptions, are shown with every default-ignorable code point and bidi control written out as `<U+XXXX>` (an emoji presentation selector right after a non-ASCII emoji excepted), and bidi-isolated.
  - Marker texts and sys rows are shown in a pane and on the charts with those written out too, without the isolation.
    This covers the button, the port chips and their hovers, tooltips, the device lists, the export dialog and the settings list, so a direction override can neither disguise the text nor reorder what is around it.
- **Settings page**: edits the saved config via the 3.3.1 endpoints, so a fresh install is fully configurable from the browser.
  - Sections:
    - Server (bind host, port).
    - Storage (db path, retention days, size cap, session floor, automatic sessions).
    - Updates (the 3.6 opt-out, applied live, noting in a tooltip that `MCUSCOPE_UPDATE_CHECK=0` or `=1` overrides it).
    - PlotJuggler (3.7): enabled checkbox and destination, applied to the running stream immediately, with a separate "save as default" writing the config.
    - Recorded sessions, an access token field, and the saved ports list.
  - Ports rows add/edit/remove alias, device, serial number, baud, line ending (`eol`), auto-attach and identify.
    - Device dropdown fed by `GET /devices`, or a serial_number field.
    - A device with a by-id path is listed twice, plain and "bound to this device".
  - The storage section puts one short hint under each field; the cap's hint carries the current capture content, so a cap is chosen against a real number.
  - A cap that is not a whole MiB is shown rounded and saved back unchanged unless its field is edited.
  - Each section with a Save marks unsaved edits (`Save *`, primary), cleared when the fields match what was last loaded or saved.
    Escape or the close button asks before discarding them, naming the sections.
    PlotJuggler applies as it changes and Sessions has no fields, so neither is marked.
  - A save whose follow-up read of the config fails keeps the fields as typed and says `saved; could not re-read the config`; the save's own `restart_required` still raises the badge.
  - Every save sends the `revision` the dialog opened with, then the one its previous save answered (never one from a follow-up read, which other sections were not rendered from).
    A 409 shows the daemon's error as it is written (it already says to reload), and the fields keep what was typed.
  - `config_warnings` from `/status` are listed under the path, one per line, and nothing shows when there are none.
  - The dialog opens from the click, reading "loading..." with every daemon-side Save and the fields it writes disabled until `/config` answers; a close before then leaves it closed and unfilled.
    Held rather than editable, because the answer renders the file's values over anything typed meanwhile and marks the section clean.
  - Against an unreachable daemon, or one that has not answered within 2 s, the dialog stays read-only, saying so: every daemon-side Save and field stays disabled and only the access token (browser-side) can be entered and saved.
  - A line under the path says that theme, colours, layout, hidden channels, chart windows, command port and export range are kept per browser, not in the config file.
  - The sessions section lists recent runs with their line counts and offers per-run **export** and **delete**.
    - Export downloads a standalone capture database.
      With no token it is not preflighted by a GET of the copy (the daemon builds the whole copy before answering): it asks `GET /sessions/{ref}/export?check=1&wait=1` (3.4) and shows the refusal the download would get (`no such session: <id>`, or a full queue) instead of navigating.
    - Delete removes that run's lines, after a confirmation naming the run and the count.
  - Also shows the config file path, an "auth: token set / not set" indicator (read-only), and a persistent "restart daemon to apply" badge while `restart_required` is true.
  - The attach dialog opens from the click, listing "loading devices..." with Attach held until `/devices` answers; against a stalled daemon the list is filled after 2 s with the simulator and custom entries and the reason.
  - The attach dialog gains a `Reconnect automatically when MCUscope starts` checkbox that updates the saved ports list alongside the runtime attach, sending the `revision` of the config it read just before.

### 9.2 Phase 7: realtime plotting

- Charting library: **uPlot**, vendored into `webui/vendor/` (single minified JS plus one CSS file, MIT licensed, no dependencies).
  It comfortably handles realtime strip charts with 100k+ points; do not substitute a heavier library.
- Daemon ingest: decode both plot formats (grammar in 2.5) on arrival, same pattern as `can_frames`.
  - Ad-hoc `!p` pairs decode directly; `!ps` decodes against the latest cached `!pd` for its sid (types, big-endian fixed-width hex, scale applied before storage; stored `value` is the scaled float64).
  - On startup the daemon primes the definition cache by scanning recent stored lines for the newest `!pd` per sid, so a restart mid-stream recovers without waiting for the rebroadcast.

```sql
CREATE TABLE plot_points(
  line_id INTEGER NOT NULL REFERENCES lines(id) ON DELETE CASCADE,
  tick_ms INTEGER,
  sid     TEXT,                -- NULL for ad-hoc !p points
  name    TEXT NOT NULL,
  value   REAL NOT NULL
);
CREATE INDEX idx_plot_name_line ON plot_points(name, line_id);
CREATE INDEX idx_plot_line ON plot_points(line_id);   -- the cascade's side of the FK
```

- New endpoints:
  - `GET /plot/channels`: distinct names with sid, unit, scale, type where known from the definition cache, last value, point count, and the `port` the newest sample came from.
    The definition fields always come from that `port`'s own definitions: its decoder while it is attached, else (detached, or mid-reconnect) its own stored `!pd` rows within the priming lookback.
    A name with no definition found there has null definition fields (`kind` `analog`); another port's definition of the name is never used.
    The response also carries `ports`: every port holding stored plot points, whatever `port=` selected.
    A digital or enum channel also carries the `kind`, `labels`, `group` and `bit` its definition declared (2.5).
    Every channel carries the `last_tick` / `last_ts` of that newest sample, which is what lets a panel place it on the shared time axis.
  - `GET /plot/series?name=&port=&last_ms=&since_id=&id_to=&limit=10000&decimate=N`: history.
    `decimate` > 1 reduces a long window by **min/max** decimation: buckets of N points, each contributing its lowest and highest sample, so a transient still shows as a spike instead of aliasing away between kept samples.
    A bucket yields up to 2 points, so the reduction is about N/2.
  - `GET /plot/history?names=a,b&port=&from_ts=&since_id=&id_to=&bucket_ms=0`: a long window of one port's channels, for a chart to draw.
    - Unlike `/plot/series` it returns whole samples, `[line_id, ts, tick_ms, [value or null per name]]` in line order, so the channels share one x array and an enum or bit lane keeps its edges.
    - Every channel names its first, last, lowest and highest sample of each `bucket_ms` of time, and every line named by any of them is returned with all its values. 0 returns every sample.
    - Newest first, in pages: `more` says the read stopped before the window's start, `from_id` is the lowest line id it covers, and the next page is `id_to = from_id - 1`.
      A page ends after about 0.4 s of reading or 20000 samples, so one request never holds a reader for a whole session.
    - `from_ts` is inclusive and approximate: a page may hold samples up to the 10 s window slack (3.4) older. A value that is not finite is a 400.
    - `names` takes 1 to 64 names, none twice (else 400), and `port` is required, since names are unique only within one. A name nothing stored carries has null values.
  - Live data comes from the existing WebSocket; no new streaming path.
  - `limit` clamps to 0..100000 and `decimate` floors at 1, as on every list endpoint (3.4); `limit=0` returns no rows and is a deliberate "follow only, no backfill" request, not an error.
- **Channel names are unique only within a port.** `plot_points` stores no port of its own; each row is attributed through the line it came from.
  - With two boards attached, both declaring `temp`, an unfiltered `/plot/series?name=temp` therefore returns both boards' samples interleaved.
    - The ticks are non-monotonic, under whichever unit and scale the later `!pd` declared.
  - Pass `port=` on `/plot/channels`, `/plot/series` and `/plot/export` to scope to one board (`mcu -p PORT plot export`).
  - The web UI keys charts by (port, stream) and lanes by (port, name), so two boards never share a trace, and every export from a chart or the lanes passes that port.
    The daemon's endpoints still merge by name unless `port=` is given, and an unfiltered `/plot/channels` names only the port of each name's newest sample.
    So with more than one port in `ports` the page seed lists channels per port (`/plot/channels?port=`) and restores each board's history under its own definitions, a detached board's included.
- CSV export (required, not optional): `GET /plot/export?names=&last_ms=&since_id=&since_ts=&until_ts=&id_to=&format=long|wide&port=&decode=&changes=&deadband=` streaming CSV.
  - A name listed twice in `names` is a 400 (`names lists <name> twice`).
  - Without `names` it exports every channel with a sample in the window. An empty `names=` is a 400.
  - `long` is `time,ts,tick_ms,sid,name,value,port,unit` one point per row; `wide` requires all requested names to share one sid (else a 400 that lists each stream's channels) and emits `time,ts,tick_ms,<name>,...,port` one sample line per row.
    - `port` is the board the row came from, so without `port=` two boards that share a channel name stay apart.
    - `unit` is the one the port's `!pd` in force at that row declares, empty for an ad-hoc channel; it does not depend on `decode`. Two streams that share a channel name each keep their own.
  - There is no row cap: every matching row is streamed, because a cap can only truncate a response whose headers have already gone out, which is byte-indistinguishable from a complete CSV.
  - `decode=1` renders each value through its own port's and stream's `!pd` definition in force at that row, so two streams that share a channel name each keep their own labels, and a `wide` file is headed by its own stream's.
    - That definition is primed from before the window's first row and relearned at every `!pd` inside it.
    - An enum emits its label, or its raw integer when none matches, and a bits lane emits 0 or 1 under `<channel>.<lane>`.
    - Analog values are scaled at ingest and unchanged.
    - Definitions are kept per port, so without `port=` two boards declaring one sid each render from their own definition.
    - A `wide` header is fixed for the file: where two boards name a lane's group differently, the port with the newest definition before the window labels the column.
  - `changes=1` requires `decode=1` (else 400) and emits a row only where a rendered value moved.
    - In `long`, per (port, sid, field).
    - In `wide`, when any column of the sample moved against that port's previous sample.
    - The first row of each stream on each port always emits.
  - `deadband=<name>=<value>,...` requires `changes=1` (else 400).
    - It treats a numeric field's move of at most `<value>` from its last **emitted** value as unchanged.
    - A 400 names the fault:
      - An element without `=`.
      - A name outside the selection.
      - A value outside the SPEC 2.5 value grammar or not finite (`inf`, `nan`, other scripts' digits, `+5`, `1_0`, padding, `.5`).
      - A name given twice (`deadband names <name> twice`).
      - A negative value (`deadband for <name> must be >= 0`); `-0` is zero.
      - A channel that renders as a **label** rather than a number, judged over every definition of it including those inside the window: an enum or a decoded bit lane, where a band has no meaning and would otherwise be accepted and do nothing.
  - Exposed as a per-panel export button (current window, checked channels) and CLI `mcu plot export --names a,b --last-ms N [--wide] -o file.csv`.
  - The button sends `wide` from a stream chart, whose channels share one sid, and `long` from the ad-hoc chart and the digital panel, whose lanes may span streams so `wide` is not valid for them.
  - The button is disabled, saying so, while the panel shows no channel or lane: there is nothing to export, and a control that is enabled and inert says nothing at all.
  - A capture written by a pre-0.2.1 daemon may hold duplicate `plot_points` rows for one (line, name), and the two forms disagree about such a legacy capture.
    - `long` emits every stored row while `wide` collapses them to one value per line (the last in scan order).
    Ingest now rejects the duplicate at the wire, so no new capture can contain it.
- CLI also gains `mcu plot channels` (list) for discoverability.
- UI plot panel: **one chart per stream** (sid) per port, plus one chart per port for ad-hoc `!p` channels, stacked vertically with a shared, synchronized x axis (linked cursor).
  - Once more than one port has contributed a chart or lane, each chart head and lane gutter names its port in the port's colour (packed group headers add `on <port>`).
  - A chart's title defaults to `stream <sid>` or `ad-hoc (!p)`, since 2.5 declares no stream name.
    - Clicking it renames the chart for this browser (keyed by port and stream, at most 32 characters; empty restores the default).
  - The visible range is set by the window selector; the charts are otherwise right-anchored on live data.
    - A drag on any chart's x axis zooms **every** chart and the digital lanes to that range and pauses them all, so the panels keep the one shared x axis under the linked cursor.
    - While the zoom stands, every surface frozen on it shows a chip in its head with the zoomed span (`1.20 s ×`), and its window selector lights no button.
      Neither a pause nor a zoom changes the height of a head, so the plot under it stays where it is and a second click lands on it.
      A chart born live under a standing zoom (after one surface was resumed by hand) follows its own tail, and its selector lights its own span.
    - A double-click on any chart or on the lanes restores the window selector's range and resumes every surface.
    - The chip's x, resuming a chart or the lanes on its own, a time base change, or picking a window button drops the zoom without resuming anything else, so the window can be changed while everything stays frozen.
    - The range is held in the units of the time base it was dragged in.
  - Streams may have very different sample rates, and every point carries its own timestamp, so per-stream charts are the default organization, not a correctness requirement.
  - Live charts and lanes are drawn up to five times a second.
    In a window so wide that new samples take longer than that to move the picture by a pixel, they are drawn when they do, at least once a second; the chips' and the lanes' readouts stay current, and a change the user makes is drawn at once.
    A chart scrolled out of sight is drawn when it comes back.
  - Open charts share the height the plots column leaves empty: 150 px each at least, 420 px at most. Past that the column scrolls.
  - Within each chart: channel chips (auto-discovered from incoming events and `/plot/channels`) showing the name, the value and the unit, selectable time window (5 s, 30 s, 5 min, 1 h, the session).
    - A chip's value is the one under the chart's cursor while it has one, else the newest in the window; uPlot's own legend is off.
    - A stream restored by the history seed lists its chips and lanes in its `!pd` field order, taken from the newest `!pd` among the rows the page loads with, or else from the stored one before them.
    - The cursor line carries the time under it, formatted as the lane cursor's.
    - A collapsed chart's head lists its shown channel names.
    - Alt-click (and Shift+Enter) on a channel name shows only that channel, and shows them all again when it is already the only one; the digital lane gutter does the same.
    - Hidden channels and lanes persist per browser, keyed by port, stream and name (a lane by port and name), the newest 1000 of each; they stay hidden across a reload, a clear-all and a capture reset.
    - Shift-click on a window button sets that span for every chart and the digital lanes, and a chart created later (a new stream, after clear-all or a capture reset) comes up with it; a plain click sets its own panel only.
      Both persist per browser: a panel comes up with its own last plain click (keyed by port and stream), else the group's span, and a shift-click replaces every panel's own.
      The history seed covers the widest span remembered.
    - `session` runs from the start of the newest recording session that began before the chart's newest sample to that sample; with none known it is an hour.
    - A window reaching further back than the samples the page holds is filled from the store (`/plot/history`), after a reload as well as after a longer window is picked.
      - A long window is a reduction: about 1000 buckets across it (fewer with many channels), each keeping every channel's first, last, lowest and highest sample. The chips and the cursor read those real samples.
      - A zoom into a reduced stretch loads it again in the detail its width can show.
      - The markers over that stretch load with it, the newest 1000.
      - What clear-all removed is never loaded back.
      - The chart's head says `loading history` while a read takes longer than 0.4 s, and `history not loaded` when one failed; it is asked for again after 5 s, then at growing intervals up to a minute.
      - Exporting the shown window sends the line ids of the kept samples either side of an edge over stored samples, so it can run one bucket past the edge. The CSV holds every stored sample, not the reduction.
      - Where the channels a chart holds start at different samples (an ad-hoc chart after a reload), the store fills up to the latest start.
    - Also pause/resume.
    A per-channel swatch recolours the trace, persisted per browser, keyed by name and shared with the digital lanes.
    Palette slots are handed out per name on first sight, so a chart's first channel and the first lane do not share a colour.
  - Client keeps a ring buffer per channel (cap around 100k points) and shows at most 64 analog channels and 64 digital lanes, saying so in the panel count when a cap is hit.
    - A device emitting rotating channel names would otherwise grow the DOM forever.
  - Channels with very different ranges get independent y scales (the y axis is left undrawn; values are read from the chips), and traces are stepped (hold-last), not linearly interpolated.
    With exactly one channel shown its y axis is drawn, as wide as its widest number, and labelled with the channel's unit, when it has one, cut to 22 characters.
    The axis ticks at any magnitude; a tick past the double limit read back is left unlabelled.
    - An ad-hoc channel absent from a `!p` line holds its last value there, since channels printed on separate lines share the chart; a stream channel missing from a sample is a gap.
    - A break (a tick reset, rows the page never received) ends every trace until its channel's next value.
    - A series whose values reach past a quarter of the double limit is drawn at a quarter scale, so its padded y range stays finite; the chips and the axis still read the samples.
  - A chart hands the renderer at most about 4 samples per pixel: past that each pixel column keeps its first, last, lowest and highest sample and any break.
    Every kept point is a real sample, so the chips and the cursor read true values; exports read the store.
  - The chart x axis and the lane ruler tick on the same clock-friendly steps (whole seconds, 10 s, 1 min and so on, or 1-2-5 below a second), aligned to the displayed zero.
    Labels too wide for that spacing (a long MCU tick) take fewer ticks, and a label that would overlap its neighbour or run off the edge is left out.
  - The Plots head carries a short gesture hint while any chart or lane exists.
    - The hint: drag zooms, click finds the moment in the log, with the way out of a zoom and terminal-line hover in its title.
    - The head also carries a `↓ N below` control naming and scrolling to widgets under the visible part of the section.
  - With no chart or lane the section says in one line that the board prints `!p` or `!pd` / `!ps` lines.
    - Its tooltip gives both grammars with examples and names `firmware/monitor/INTEGRATION.md` and section 2.5.
- **Seeding from stored history**: on load (and again after a capture-identity change) the page seeds the charts and digital lanes from the store.
  - A reload therefore does not open on empty charts, and a stream that has stopped emitting still appears.
  - `/plot/channels` supplies the channels, most recently active first, at most 32, one `/plot/series` request each asking for the newest 2000 points at most one hour back, or the session's length where a panel shows a longer session.
  - Every request passes the same `id_to` anchor - the newest row the terminal backfill fetched - so all channels measure their window back from one line and one clock, the daemon's.
  - An idle channel's own silence is added to its `last_ms` window, or a stopped channel would come back empty.
  - Seeding does not pass `decimate`.
    - Min/max decimation returns each channel on a different set of rows, which a chart holding one shared x array renders as gaps, and it is wrong outright for enum and 0/1 lanes.
  - A seed failure is non-fatal; live traffic redraws what it would have shown.
  - A seed answering after a clear-all is dropped, not plotted on the emptied charts, including a clear-all clicked while the backfill ahead of the seed was loading.
- Time base: a single control shared with the terminal selects **host receive time**, **MCU tick**, or **relative** (relative time and tick both zero at a common reset point).
  It drives both the pane timestamp column and the plot x axis at once, so the two views always read the same clock.
  - Under the tick base a tick stepping back more than 100 ms (an MCU reset, a 2^32 wrap) continues the axis by the host-time gap.
    - That port's later ticks are offset so the first sample after the jump lands at the previous sample's x plus the host time elapsed.
    - Charts and lanes break their line there, in every time base (the reset is a real discontinuity whatever the x axis); a chart or lane born later, and a hovered terminal line, take the same offset; clear-all drops it.
    - A smaller step back is a repeated tick, nudged just past the one before.
  - Ticks from two boards are not comparable: the lanes share one right edge (the largest drawn tick across ports), so under the tick base the waveforms of a board with less uptime fall off screen and each of its lanes shows only its newest level held across the width, as a quiet stream's does. Use the host base to compare boards.
  - A host wall clock stepping back (an NTP step, a manual change) by more than 10 s is a restart of the host axis, keyed by line id: charts and lanes break there and continue from the pre-step edge by each sample's own gap, and a hovered terminal line maps through the same step.
    - After the step the host-base labels read the pre-step clock's continuation, until clear-all, or a reload whose seed (above) no longer holds rows from before the step; a reload whose seed still does continues the same way.
    - A board's line is held against the newest one from its own port, whose lines are stored in the order they came. The host's own markers are held against the newest row of any port.
      So a step while only a new port sends, or one quiet since before the step, is not seen until a port heard shortly before it sends again or the host writes a marker; those samples draw at their stamps until then.
      Another port's line proves no step: after a stall (the computer suspended, the capture locked by another program) a later id can carry an earlier `ts` by the whole stall.
    - A smaller step is read as a reordered burst: later samples are nudged just past the previous one. 10 s is the daemon's stamp-order slack (3.4).
    - The CAN table continues the same way: a row more than 10 s behind the newest one the same rule holds it against (`sys` rows excepted), or a `/status` `now` more than 10 s behind its clock, moves every row it holds back by the step, so ages, periods and the least-recently-seen eviction carry across it.
  The plot cursor is linked across all charts (shared x) and can also be driven by hovering a line in the terminal, which places every chart's cursor at the sample nearest that line's time.
  A line from before a chart's first sample, or past its last, draws no cursor there.
  A click on a chart or a lane (a press that moves less than 3 px; more is a zoom) works the other way: every **paused** pane scrolls to its line nearest that time, under its own filters, and highlights it.
  Where the pane's loaded lines do not reach that time it jumps there (9.1). A live pane keeps following its tail.
  A pointer over a chart or the lanes keeps its place at such a time, and the chips read `--`.
- **Digital / enum panel**: enum and packed-bit channels (2.5) do not belong on an auto-ranged y axis.
  - They render as logic-analyser lanes below the charts, in the same scroller and on the same time base.
  - Bits draw as square waves, enums as a bus envelope with X-crossings and the label centred in each segment; packed lanes are grouped under their parent channel name.
  - A window reaching behind the page's own samples fills from the store as a chart's does.
  - One vertex per value change, not per sample.
    Changes closer together than about 1.5 px draw as one filled block.
  - An enum value listed twice takes its last label, as the CLI and the exports read it.
  - A lane starts at its first sample, as a chart trace does: nothing is drawn before it, so after clear-all a level is not shown as held across the window.
  - Its header mirrors a chart's (collapse, lane count, time window, pause, `export`) and is hidden until the first lane arrives.
  - The panel is a freeze surface like any other, with the same cursor linkage to the charts and the terminal.
    Paused before its first lane (or cleared while paused), it stays empty until resumed and keeps its pause-time watermark, as a chart born paused does.
  - A ruler row under the lanes labels the shared window's time axis and names the time base, with matching faint gridlines through the lanes.
  - Its export offers a `Port` choice when the shown lanes come from more than one port, and exports that port's shown lanes.
  - The live right edge is the newest sample seen, not the newest transition: a held level stores no vertex, so the lanes scroll while the signal is constant.
  - The cursor line carries the time under it, formatted as the analog legend formats its x readout.
    It sits at exactly the time pointed at, never snapped to a transition, and each lane's readout is the value held at that time.
  - Per-lane show/hide and colour, both keyboard-operable.
- Overlaying channels from different streams on one chart is nice-to-have: implement only if trivial, otherwise leave as **[P2]**.
- **Markers on the charts**: every `marker` row draws as a vertical line on every chart and digital lane, on the shared x axis.
  - Placement follows the time base.
    - Host and relative time place a marker by its receive time.
    - Under **MCU tick** a firmware marker (`!m`, section 2.5) that carries a tick sits at that tick on its own port's charts and lanes, as a solid line, with the offset of the clock it was printed under when the board reset nearby.
    - Any other marker (`mcu mark`, a session boundary, an `!m` with no tick, another board's marker, since two boards' ticks are not comparable) is **estimated** and draws dashed.
      The estimate interpolates its receive time between that port's samples either side of it, so it stays between the same two samples under every time base.
      It is closer than the terminal's `~` estimate (9.1), which runs on from the last earlier tick, so the two can differ slightly.
    - A marker before a surface's first sample is not drawn there, and one newer than its last sample appears with the next one.
  - Hovering a line shows its text, `~` in front when estimated. Markers within about 3 px share a line, solid and at the exact one's place if any of them is exact, whose text lists three and counts the rest.
  - Markers never create a chart, move the right edge or change an export. Pause freezes them with the surface, zoom applies, and clear-all drops them.
  - The page holds the newest 2000 or so; older ones stay in the terminal's history and the capture.
  - On load the newest 1000 over the seeded window come from `/lines?chan=marker`; there is no marker endpoint.

## 10. Later phases (design intent, do not build in v1)

- **[P2] MCP wrapper** (section 6).
- **[P2] DBC decoding**: optional `dbc` path per port; frames decoded **at query time**, not stored.
  - Returned by `GET /can/frames?decode=1` and `mcu can dump --decode`; `cantools` behind an optional `mcuscope[dbc]` extra.
  - Storing decoded text alongside frames was the earlier intent and is rejected.
    - The only shape that would make it searchable through `/lines`, `/wait` and `/assert` needs a seventh `chan` value, which the CHECK constraint in 3.5 cannot take by migration.
  - Design note, including the interactions that must be priced first: `docs/DBC_DECODING.md`.
  - Register-map decoding shared this bullet and shares none of its machinery; it is unscoped.
- **[P2] pytest plugin**: fixtures wrapping the REST API for hardware-in-the-loop regression tests.
- **[P2] CAN FD**: extend flags token and payload lengths; schema already stores dlc and blob so only protocol and firmware change.
- **[P2] RTT transport** as an alternative byte source behind the same port abstraction.
- **[P2] Binary high-rate plot streaming** if the text `!p` format ever becomes the bottleneck (only relevant well above 115200 baud or a few hundred points/s).
- **[P2] OS-level autostart**: `systemctl --user enable` helper on Linux, Task Scheduler or startup-shortcut helper on Windows.
