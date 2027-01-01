# Integrating the monitor into a bare-metal STM32 project

This guide wires the portable monitor into an existing LL (or register-level) superloop project: no RTOS, no HAL dependency in the monitor itself, one UART for the debug link.
For FreeRTOS, ESP-IDF, Zephyr or Arduino, read [Under an RTOS](#8-under-an-rtos) as well.
It assumes you already have a working `main()` with a `while (1)` loop and a millisecond tick (SysTick).

The monitor is deliberately dumb about hardware.
It handles the line protocol (parse, dispatch, response and event formatting, typed plot streams) and calls out to a handful of shims you implement against your own drivers.
Buses you do not wire up answer `ERR 7 nosup` automatically.

Not sure you need the module at all?
[What your firmware needs to send](https://github.com/dwatman/mcuscope/blob/main/docs/FIRMWARE.md) covers what works without it.

The wire protocol is specified in [SPEC.md](https://github.com/dwatman/mcuscope/blob/main/docs/SPEC.md); the "SPEC 2.1" style references below point at its sections.

Contents:

1. [Files to add](#1-files-to-add)
2. [The three port callbacks](#2-the-three-port-callbacks)
3. [Init and poll](#3-init-and-poll)
4. [Bus shims](#4-bus-shims)
5. [Optional: custom commands and plot streams](#5-optional-custom-commands-and-plot-streams)
6. [Manual smoke checklist](#6-manual-smoke-checklist-against-real-hardware)
7. [Footprint](#7-footprint)
8. [Under an RTOS](#8-under-an-rtos)

## 1. Files to add

Copy into your project (or add the directory to your include and source paths):

| File | What to do with it |
|---|---|
| `monitor.h` | The contract. Include it where you integrate. |
| `monitor.c` | The core. Compile it. Do not edit. |
| `monitor_cmds.c` | Built-in commands and weak default shims. Compile it. Do not edit. |
| `monitor_port.c` | **Yours.** Copy `port_template/monitor_port.c.txt` to this name, beside `monitor.h` or among your own sources. |

The template ends in `.txt` so that an IDE which compiles every `.c` file under a directory skips it.
If `monitor_port.c` is not beside `monitor.h`, the monitor's directory must be on the include path.

Add `monitor.c` and `monitor_cmds.c` to your build with the same C99 flags as the rest of your firmware.
They pull in only `<stdint.h>`, `<stddef.h>`, `<stdbool.h>`, `<stdarg.h>`, `<stdio.h>` (for `vsnprintf` in `monitor_eventf`) and `<string.h>`.
No HAL, no LL, no CMSIS.

`monitor.h` can be included from C++: compile the two monitor files as C, and write your port file in either language.

`MONITOR_VERSION` in `monitor.h` is the MCUscope release your copy came from.
`mcu cmd info` reports it as `mon=<version>`, so you can tell which monitor a board is running.

### Build flags

All optional (in CMake, `target_compile_definitions(... MON_CAN_BUSES=2)`):

- `-DMON_CAN_BUSES=2` for a target with more than one CAN controller (1 to 9, default 1).
- `-DMON_NO_CAN`, `-DMON_NO_I2C`, `-DMON_NO_SPI`, `-DMON_NO_GPIO`, `-DMON_NO_ADC` drop a command family your board does not have.
  - Every command of that family then answers `ERR 7 nosup`, exactly as an unimplemented shim does, without linking its handlers.
  - `MON_NO_CAN` also drops the CAN RX drain and software filter.

Prefer the flags over editing `monitor.h`, so the copied files stay identical to upstream and a later re-copy is a plain overwrite.

The module costs about 4.8 KB of flash and 1 KB of RAM at minimum: see [Footprint](#7-footprint).

## 2. The three port callbacks

Fill these in in your `monitor_port.c`.
`uart_read` and `uart_write` are required.
`tick_ms` may be left NULL, at a cost described under its heading; wire it up unless you truly have no tick.

They sit on top of a **DMA + IRQ circular-buffer UART driver** (the recommended setup) or any non-blocking ring-buffer UART.

### Hardware assumptions in the examples

The examples in this guide use the peripherals most STM32 parts have, since that is what most ports will meet.
Some families renamed or redesigned those peripherals.
None of this changes the monitor contract; only the driver code behind the shims differs.

| The examples assume | Some families instead have | Seen on |
|---|---|---|
| Classic DMA: bytes remaining in `CNDTR`, circular is a mode bit | GPDMA / LPDMA: bytes remaining in `CBR1.BNDT`, circular is a linked-list node whose `CLLR` points back at itself | U5, H5, C5 |
| bxCAN: `CANx_RX0_IRQHandler`, read the FIFO0 mailbox | FDCAN: `FDCANx_IT0_IRQHandler`, or the HAL `HAL_FDCAN_RxFifo0Callback()` | G0, G4, L5, H7, U5, H5, C5 |
| USART without FIFO: interrupt on `RXNE` | USART with a FIFO: interrupt on `RXFNE`, and drain in a `while` loop rather than reading one byte | most parts released since roughly 2018 |

If your part is in the middle column the shim bodies differ, but their signatures and contracts do not.
Check the reference manual rather than assuming, since the naming is not a reliable guide to which generation you have.

### `size_t uart_read(uint8_t *buf, size_t max)`

Copy up to `max` bytes out of your RX ring and return how many you copied (0 when empty).
Must not block.

With DMA RX into a circular buffer, this is the gap between your "bytes consumed" index and the DMA's current write position.
That position comes from the channel's bytes-remaining register (`CNDTR` on classic DMA, `CBR1.BNDT` on GPDMA/LPDMA).

Interrupt-driven RX into a ring is equally valid and is often the simpler choice.

- The monitor never needs a per-byte interrupt: `monitor_poll()` reads whatever has accumulated, so RX only has to end up in a ring by the time you poll.
- Prefer plain RX-interrupt when the link carries mostly commands rather than bulk input, or when the part's DMA makes a circular receive awkward to set up.

Clear the USART error flags (`ORE`, `FE`, `NE`, `PE`) in the same ISR, unconditionally.

- An uncleared `ORE` latches `RXNE` off on most STM32 parts.
- One overrun (or a BREAK, which also sets `FE`) then makes the monitor permanently deaf, while `monitor_poll` keeps running and TX keeps working.
- On a part with an `ICR` register, use `LL_USART_ClearFlag_ORE(USART1)` and friends, or write `ICR`.
- On a part without one (F1, F2, F4, L1) those flags clear by reading `SR` and then `DR`, which is also how a byte is received, and `LL_USART_ClearFlag_ORE` does that read.
  - Read `SR`, then `DR` once, and keep the byte if `RXNE` was set; a separate clear before the read loses it.

```c
static size_t port_uart_read(uint8_t *buf, size_t max) {
    return uart_rx_ring_read(buf, max);   // your driver
}
```

### `bool uart_write(const uint8_t *buf, size_t len)`

Enqueue `len` bytes (one complete line, including the trailing `\n`) into your TX ring **atomically**: either the whole line goes in or none of it does.
Return `false` if it does not fit right now; the monitor drops that line and counts it.
A command's reply is the exception: it is held for up to 250 ms and tried again at every poll.
No other command is read meanwhile, and after 50 ms the monitor refuses its own plot and event lines (counted) until the reply is out.
Once there is room again it sends `!e txdrop <n>`, the number of lines lost since the last such notice.
Notices are at least 1 s apart, and up to 16 s while lines keep being lost.
The notice needs up to 21 bytes of the ring itself, so leave at least that much room beyond what one loop pass sends; without it, each notice can cost another line.
`mcu cmd info` reports the total as `txdrop=<n>` once it is non-zero, and `monitor_tx_dropped()` returns it in the firmware.
Only the monitor's own lines are counted: if your `printf` drops text, the monitor cannot know.
A TX ring smaller than the longest line (256 bytes with the `\n`) can never take that line, however idle the link is.
Kick off TX (DMA or TXE IRQ) if idle.

```c
static bool port_uart_write(const uint8_t *buf, size_t len) {
    uint32_t primask = __get_PRIMASK();
    __disable_irq();           // the space check and the copy are one step
    bool fits = uart_tx_ring_space() >= len;
    if (fits) {                // do not partially enqueue
        uart_tx_ring_write(buf, len);
        uart_tx_start_if_idle();
    }
    __set_PRIMASK(primask);
    return fits;
}
```

**The return value must be right.**
`true` means the whole line was queued, `false` that nothing of it was.
The monitor tries a refused reply, notice or plot definition again, so a port that sends the line and returns `false`, or queues a part of it, fills the link with repeats.
`return HAL_UART_Transmit(...);` is that mistake: `HAL_OK` is 0, which reads as `false`. Write `== HAL_OK`.

**Line atomicity is a hard requirement.**
The monitor emits each response and event as one `uart_write`.
If your application also prints debug text over the same UART, that printf must likewise enqueue whole lines atomically, or a response can end up interleaved mid-line and the daemon will misparse it.

The simplest safe rule: **all writers to the debug UART push complete `\n`-terminated lines through the same ring buffer, guarding the enqueue with a short critical section** around both the space check and the copy, as above.
Disabling only the TX IRQ is enough when every writer runs in the main loop; a `printf` from an ISR or another task needs the full guard.

Application debug lines must not begin with `<` or `!` (those first characters are reserved for responses and events).

### `uint32_t tick_ms(void)`

Return a free-running millisecond counter.
It wraps at 2^32; the monitor's timers use unsigned subtraction so the wrap is handled.

`tick_ms` is the one callback you may leave NULL, at a cost in these places:

- `monitor_mark()` emits no `@tick`. The host stamps arrival time instead, and marker text starting with a tick sigil is refused.
- The 5 s `!pd` rebroadcast falls back to re-emitting every 10000 calls to `monitor_poll()`, which is a poll count and not a period.
- The least time between two `!e txdrop` notices, and the quiet time that ends an episode of cut events, are 2000 calls to `monitor_poll()` instead of 1 s.
- A refused reply is held for 500 calls to `monitor_poll()` instead of 250 ms, and no command is read meanwhile: at one poll every 10 ms that is 5 s.
- `info` reports `up=0`.

Wire up a tick unless you truly have none, and then set `.tick_ms = NULL`.
A callback that returns a constant is worse: the monitor takes it for a clock that never advances, so the definition is never repeated, no second `!e txdrop` goes out, and a reply that never fits the TX ring blocks every later command.

```c
volatile uint32_t g_systick_ms;   // incremented by SysTick_Handler (declare it `extern` there if that lives in another file)

static uint32_t port_tick_ms(void) {
    return g_systick_ms;
}
```

The `volatile` is not optional.
The counter is written by an ISR and read from the main loop, so without it the compiler may hoist the load out of a `while (tick_ms() - t0 < n)` loop and spin forever at `-O2` - a port that passes every smoke test and then hangs.

The same applies to your RX ring's head/tail indices behind `uart_read`: mark them `volatile`, and if an index is wider than the core's atomic word, guard it with a critical section.

## 3. Init and poll

In `monitor_port.c`, the template already has the port structure and an init function around it.
Set `.name` and keep the rest:

```c
#include "monitor.h"

static const monitor_port_t g_port = {
    .uart_read  = port_uart_read,
    .uart_write = port_uart_write,
    .tick_ms    = port_tick_ms,
    .name       = "myboard",   // shown by `ping`
};

void monitor_port_init(void);
void monitor_port_init(void) {
    monitor_init(&g_port);
}
```

In your main file, call it once, then poll:

```c
#include "monitor.h"

void monitor_port_init(void);  // in monitor_port.c

int main(void) {
    clocks_init();
    uart_init();
    // ... your init ...
    monitor_port_init();

    while (1) {
        monitor_poll();        // cheap when idle; dispatches at most one command/pass
        application_step();    // your work
    }
}
```

If `main` is C++ and `monitor_port.c` is C, declare it as `extern "C" void monitor_port_init(void);`.

`monitor_poll()` does five things per call:

- announces lines dropped since the last notice (`!e txdrop <n>`), once that fits;
- retries a command's reply that `uart_write` refused;
- drains some RX and dispatches at most one command;
- drains the CAN RX queue into `!can` events (up to 64 frames per poll);
- rebroadcasts any active plot definitions when 5 s have elapsed.

Keep calling it every loop pass; there is no interrupt or callback into the monitor.

`monitor_init()` resets line assembly, the plot-stream registry, the `monitor_tx_dropped()` counter, and the once-only `!e` notices.
It does **not** clear the application command registry (`monitor_register`) or the software CAN filter; both persist across a re-init, so re-initializing is not a way to clear them.

Handlers may block briefly (a few milliseconds of bus timeout) inside the superloop; that is supported.
Keep it short so `application_step()` still runs often enough.

A handler that waits longer may call `monitor_poll()` in its wait loop.
That nested call still drains CAN, rebroadcasts plot definitions and announces dropped lines, but reads no RX, since `argv` points into the line buffer the next command would overwrite.
The next command is read once the handler returns.

### Parser behavior worth knowing

- A command line is at most 255 bytes of content plus the LF (SPEC 2.1).
  - An over-length line is discarded whole; if its seq was still parseable the monitor answers `ERR 8 overflow`, otherwise it stays silent.
- A line containing an embedded NUL or a non-ASCII byte is rejected whole with `ERR 2 badarg` (again only if a seq was parseable).
- A command may carry at most 12 tokens total (seq + command + arguments). More is `ERR 2 badarg`, never a silently truncated argv.
- Lines not starting with `>` are ignored, so other host-side traffic passes through harmlessly.

## 4. Bus shims

Implement only the buses your board has.

- Each shim has a weak default in `monitor_cmds.c` (`mon_can_rx_pop`: `monitor.c`) returning `MONITOR_ERR_NOSUP`, so an unimplemented bus answers `ERR 7 nosup` with no work from you.
- A `-DMON_NO_<FAMILY>` flag (section 1) gives the same answer and also leaves the family's handlers out of the build.

Map your driver's errors onto the shared codes:

| Code | Use it for |
|---|---|
| `nack` (5) | I2C no-ACK |
| `buserr` (4) | a bus fault, a failed CAN TX |
| `timeout` (3) | a stuck bus |
| `busy` (6) | asking the caller to retry |
| `badarg` (2) | an unknown name or channel |

### Weak-symbol portability

The defaults in `monitor_cmds.c` are declared `MON_WEAK`, a macro in `monitor.h` that picks the right spelling for your toolchain: `__attribute__((weak))` on GCC/Clang, `__weak` on IAR (`__ICCARM__`) and Keil ARMCC5 (`__CC_ARM`).

On any other toolchain `MON_WEAK` expands to nothing, which makes the defaults ordinary strong symbols.
Providing your own `mon_can_tx` (or any other shim with a default) alongside them would then fail to link as a duplicate symbol.

If you are on such a toolchain, use the `#ifdef`-selected stub alternative that SPEC 5.3 already allows instead of relying on `MON_WEAK`:

- Guard the specific default definitions you need to override behind a `#ifndef MON_HAVE_<BUS>` you control in your build of `monitor_cmds.c` (`monitor.c` for `mon_can_rx_pop`).
- Provide only your real implementation in `monitor_port.c`.

Do this only for toolchains that cannot express weak symbols at all.
Leave a comment at the edit site, so a future update of the shared file does not silently clobber it.

### A shim that is ignored

If a bus you implemented still answers `ERR 7 nosup`, the linker kept the weak default.
This happens without a warning when the shim is alone in a source file that goes into a static library (an ESP-IDF component, a CMake `STATIC` library, an Arduino library with `dot_a_linkage=true`).
The linker takes a file out of a library only to resolve a missing symbol, and the weak default means none is missing.

- Keep the shims in the same file as `monitor_port_init()`: your application calls that, so the file is always linked.
- Or compile the shim file straight into the executable instead of into a library.
- To check, run `nm` on the linked image: `T mon_spi_xfer` is your function, `W mon_spi_xfer` is the weak default.

### I2C (`mon_i2c_xfer`)

One combined write-then-read entry point covers scan, write, read, and register-read:

- `wr_len == 0 && rd_len == 0` -> **address probe** (this is how `i2c scan` works): return `0` if the address ACKs, `MONITOR_ERR_NACK` if it does not.
  - Return any other code (`MONITOR_ERR_BUSERR`, `MONITOR_ERR_TIMEOUT`) when the bus cannot be probed.
  - The scan then ends with that error instead of answering `OK` with an empty or partial list.
- `wr_len > 0, rd_len == 0` -> plain write.
- `wr_len == 0, rd_len > 0` -> plain read.
- `wr_len > 0, rd_len > 0`  -> write, **repeated start**, read.

Reads are capped at 64 bytes by the command layer; write payloads are bounded by the 255-byte command line (roughly 119 bytes of hex data in practice).

LL sketch (blocking, polled, STM32 I2Cv2 peripheral).
Your `i2c_*` drivers return 0 or a `MONITOR_ERR_*` code, so a stuck bus is not reported as a missing device:

```c
int mon_i2c_xfer(uint8_t addr7, const uint8_t *wr, size_t wr_len,
                 uint8_t *rd, size_t rd_len) {
    uint8_t a = (uint8_t)(addr7 << 1);
    if (wr_len == 0 && rd_len == 0) {
        // Probe: START + address, check for ACK, STOP. NACK only for a real NACK.
        return i2c_probe(a);
    }
    if (wr_len) {
        int rc = i2c_write(a, wr, wr_len, /*stop=*/rd_len == 0);
        if (rc != 0) return rc;
    }
    if (rd_len) {
        return i2c_read(a, rd, rd_len);
    }
    return 0;
}
```

### SPI (`mon_spi_xfer`)

Full-duplex transfer of `len` bytes with a named chip-select asserted around the whole transfer.

- Resolve `cs_name` against your own table; reject an unknown one with `MONITOR_ERR_BADARG`.
- Fill `rx` with `len` MISO bytes: returning 0 having filled fewer publishes the rest as if it were bus data.
- The monitor zeroes `rx` (and I2C's `rd`) before the call, so a short fill cannot leak residue.
  - Zeros are not a short-read signal, so report the failure rather than relying on them.

```c
int mon_spi_xfer(const char *cs_name, const uint8_t *tx, uint8_t *rx, size_t len) {
    const cs_pin_t *cs = cs_lookup(cs_name);
    if (!cs) return MONITOR_ERR_BADARG;
    cs_assert(cs);
    for (size_t i = 0; i < len; i++) {
        LL_SPI_TransmitData8(SPI1, tx[i]);
        uint32_t t0 = port_tick_ms();
        while (!LL_SPI_IsActiveFlag_RXNE(SPI1)) {
            if (port_tick_ms() - t0 > 2) {   // never hang the superloop
                cs_deassert(cs);
                return MONITOR_ERR_TIMEOUT;
            }
        }
        rx[i] = LL_SPI_ReceiveData8(SPI1);
    }
    cs_deassert(cs);
    return 0;
}
```

On a part whose SPI has a FIFO (F0, F3, F7, G0, G4, L4), set `FRXTH` for 8-bit frames, or `RXNE` waits for a second byte.

### GPIO (`mon_gpio_set` / `mon_gpio_get`) and ADC (`mon_adc_read`)

Look the name up in your own pin/channel table; unknown name -> `MONITOR_ERR_BADARG`.
For ADC, set `*raw` to the converted count and `*mv` to millivolts if you can compute it, otherwise leave `*mv = INT32_MIN` and the monitor reports `raw` only.

### Info extras (`mon_info_extra`)

Optional: append space-separated tokens to the `info` response (`rst=por fw=1.2.3`), return 0.

- Write at most `max` bytes **including a NUL terminator** (`snprintf(buf, max, ...)` is the safe form; a `memcpy` of `max` bytes is not).
- The monitor passes one byte less than its own buffer and terminates the last byte itself, so a shim that fills everything it is offered cannot walk it off the end.

### CAN (`mon_can_tx`, `mon_can_rx_pop`, `mon_can_stat`)

CAN is the one bus where **interrupt context and main-loop context meet**, so it needs a small queue.
The rule (SPEC 2.5) is that events are only ever emitted from the main loop: the RX IRQ pushes frames into a ring, and the monitor drains that ring during `monitor_poll()` via `mon_can_rx_pop`.

```c
// A tiny lock-free-ish SPSC ring: IRQ is the sole producer, main loop the sole consumer.
#define CAN_RX_DEPTH 16
static volatile mon_can_frame_t can_rx[CAN_RX_DEPTH];
static volatile uint8_t can_rx_head, can_rx_tail;
static volatile uint32_t can_rx_lost;   // frames that found the ring full
// g_systick_ms is the SysTick counter from section 2, defined once in monitor_port.c.

// --- IRQ context: bxCAN FIFO0 message-pending handler ---
void CAN1_RX0_IRQHandler(void) {
    mon_can_frame_t f = {0};       // the pop copies the whole struct: no stack residue
    bxcan_read_fifo0(&f);          // fill id/dlc/data/ext/rtr from the mailbox
    f.tick_ms = g_systick_ms;      // stamp reception time
    uint8_t next = (uint8_t)((can_rx_head + 1) % CAN_RX_DEPTH);
    if (next != can_rx_tail) {     // drop on full rather than overwrite
        can_rx[can_rx_head] = f;
        can_rx_head = next;
    } else {
        can_rx_lost++;
    }
    bxcan_release_fifo0();
}

// --- main-loop context: called by the monitor during poll ---
bool mon_can_rx_pop(mon_can_frame_t *f) {
    if (can_rx_tail == can_rx_head) {
        return false;
    }
    *f = can_rx[can_rx_tail];
    can_rx_tail = (uint8_t)((can_rx_tail + 1) % CAN_RX_DEPTH);
    return true;
}
```

- The monitor cannot see a frame lost in your ring. Report the count from `mon_info_extra` (`canlost=<n>`), so a gap is not silent.
- A ring of depth 16 holds 15 frames: size it for the longest gap between two `monitor_poll()` calls, a slow command handler included.
- The example is C. In a C++ file `g++` refuses to copy a `volatile` struct, and an ISR needs `extern "C"` or the vector table never reaches it.

#### The ring on multi-core and cached parts

`volatile` carries this ring on a single core only: it stops the compiler reordering the payload store past the index publish, and ISR entry synchronises the rest.
The example uses no `__DMB()` because it assumes a single-core Cortex-M.

- On a dual-core part (an M7+M4 H7, an M33+M0 pairing) where the producer runs on the other core, add two `DMB`s.
  - One goes between writing `can_rx[head]` and writing `can_rx_head`, the other between reading the index and reading the entry.
- A ring shared across cores, or with a bus master that bypasses the data cache (an M7 with D-cache enabled), has a second requirement.
  - Put the ring in a non-cacheable region, or clean before the publish and invalidate before the read.

#### What the frame must carry

`mon_can_rx_pop` need only set the fields the mailbox gives it.
The monitor zeroes the frame before every call, so an untouched `tick_ms`, `ext` or `rtr` reads as 0 rather than as leftovers, and an untouched `bus` as bus 1.

A pop that copies a whole struct out of the ring, as above, overwrites that zeroing with whatever the ISR left in its frame, so the ISR must start from `mon_can_frame_t f = {0};`.

- Stack residue in `bus` makes the monitor drop the frame, announced only by one `!e can bus <n> dropped` per `monitor_init()`.
- Stack residue in `ext` or `rtr` is a `bool` holding neither 0 nor 1.

The monitor emits the id and an RTR DLC as the shim hands them over, so the shim owns their validity.

- A frame whose id is wider than its flags (11 bits, or 29 with `ext`), or an RTR DLC past 8, reaches the host as a generic event with a `!can decode failure` sys row.
  - A shim that forgets `ext` therefore shows up instead of becoming another message.
- A data frame's DLC of 9 to 15 emits its 8 data bytes.

#### FDCAN

The handler above is bxCAN.
On an FDCAN part the producer half becomes `FDCANx_IT0_IRQHandler` with the RX FIFO0 new-message interrupt enabled, or the HAL `HAL_FDCAN_RxFifo0Callback()` if you let the vendor generate the handler.

One interrupt can stand for several frames: clear the flag, then read until the FIFO fill level is 0.
A handler or callback that reads one frame leaves the rest until the next one arrives.

Configure FDCAN for classic frame format: the shim carries no BRS or FD-length field, and `mon_can_tx` is defined as one classic frame.
Everything from the ring downwards is identical either way.

#### TX, filter and status

- `mon_can_tx` queues one classic frame on controller `f->bus`.
  - Map a full-mailbox condition to `MONITOR_ERR_BUSY` and a TX error to `MONITOR_ERR_BUSERR`.
- `can filter` is the monitor's own software filter per bus, applied on drain.
  - It matches `(id & mask) == (filter_id & mask)` and the frame kind: `can filter 100 7FF x` passes only extended frames, `can filter 100 7FF` only standard ones.
  - A shim must not program a CAN hardware filter for the monitor: the monitor observes, and never changes configuration the firmware relies on.
- `mon_can_stat` reports `rx/tx/err` counters and the controller state string (`"active"`, `"passive"`, or `"busoff"`) for `bus`.
  - The counters are cumulative since init and free-running: wrap is fine, resetting on read is not.
  - The state is the controller's current state, not a worst-seen latch.
  - SPEC 2.4 pins both.
- `bus` is always 1..`MON_CAN_BUSES` when a shim sees it.
  - The monitor has already refused anything else with `ERR 2 badarg`, so a single-bus shim can ignore the argument.

#### Pacing

`mon_can_tx` is also the right place for any bus-specific pacing your target needs.

- Some devices specify a minimum period between requests, and `can tx` is defined as returning once the frame is *queued*.
- A port may therefore enqueue into its own paced ring and release to the peripheral on a timer without violating the contract.
- Enforcing it here rather than host-side means it holds no matter what drives the bus.
- Map a full paced queue to `MONITOR_ERR_BUSY` exactly as for a full mailbox.

### Two controllers

Build with `-DMON_CAN_BUSES=2` (section 1) and the host addresses them as `can tx` / `can2 tx`, `!can` / `!can2` (SPEC 2.4).
The ring above stays a single ring: each ISR tags the frame with its bus, and everything downstream routes on `f->bus`.

**Give both CAN interrupts the same preemption priority.**
The ring allows one producer at a time: if one ISR interrupts the other between writing the slot and moving `can_rx_head`, a frame is lost.

bxCAN on an F4 (CAN1 plus CAN2):

```c
static volatile uint32_t can_rx_count[2];
static uint32_t can_tx_count[2], can_err_count[2];   // index bus-1; count errors from your error IRQ or ESR

// One ring for both controllers; the frame carries the bus it arrived on.
static void can_rx_push(uint8_t bus, CAN_TypeDef *can) {
    mon_can_frame_t f = {0};
    bxcan_read_fifo0(can, &f);     // fill id/dlc/data/ext/rtr from the mailbox
    f.tick_ms = g_systick_ms;
    f.bus = bus;
    uint8_t next = (uint8_t)((can_rx_head + 1) % CAN_RX_DEPTH);
    if (next != can_rx_tail) {
        can_rx[can_rx_head] = f;
        can_rx_head = next;
    } else {
        can_rx_lost++;
    }
    can_rx_count[bus - 1]++;
    bxcan_release_fifo0(can);
}
void CAN1_RX0_IRQHandler(void) { can_rx_push(1, CAN1); }
void CAN2_RX0_IRQHandler(void) { can_rx_push(2, CAN2); }

static CAN_TypeDef *can_of(uint8_t bus) { return bus == 2 ? CAN2 : CAN1; }

int mon_can_tx(const mon_can_frame_t *f) {
    int rc = bxcan_send(can_of(f->bus), f);   // ERR_BUSY on no free mailbox, ERR_BUSERR on fault
    if (rc == 0) can_tx_count[f->bus - 1]++;
    return rc;
}
int mon_can_stat(uint8_t bus, uint32_t *rx, uint32_t *tx, uint32_t *err, const char **state) {
    *rx = can_rx_count[bus - 1]; *tx = can_tx_count[bus - 1]; *err = can_err_count[bus - 1];
    *state = bxcan_state_string(can_of(bus));   // "active" / "passive" / "busoff"
    return 0;
}
```

Two bxCAN traps read as "CAN2 is dead":

- CAN2 is the slave controller and uses CAN1's SRAM, so CAN1's clock must be enabled (and CAN1 initialised first) even if CAN1 is otherwise unused.
- CAN2 accepts nothing until a filter in one of its own banks is active, and those are set through CAN1's registers.
  - CAN1 owns banks 0 to `CAN2SB`-1, CAN2 the rest. The reset value is 14.
  - HAL writes the split from `SlaveStartFilterBank` on every `HAL_CAN_ConfigFilter` call: left at 0 it gives every bank to CAN2, and CAN1 goes deaf.

On an FDCAN part with two instances the shape is the same with `FDCAN1_IT0_IRQHandler` and `FDCAN2_IT0_IRQHandler` as the two producers, or `HAL_FDCAN_RxFifo0Callback(hfdcan, ...)` with `hfdcan->Instance` deciding the bus.

- On a G0 both arrive on one vector, `TIM16_FDCAN_IT0_IRQHandler`: check both instances in it.
- On an H7 the instances share one message RAM: give each its own range with `Init.MessageRAMOffset`. On a G0 or G4 each has its own, with nothing to split.

A target with one controller changes nothing: leave `MON_CAN_BUSES` at 1, never set `f->bus`, and ignore the `bus` argument.

## 5. Optional: custom commands and plot streams

Add project-specific commands (matched on the first token) from application code:

```c
static int cmd_calibrate(int argc, char **argv, char *resp, size_t resp_max) {
    (void)argc; (void)argv;
    run_calibration();
    snprintf(resp, resp_max, "done");   // becomes "<seq OK done"
    return 0;
}
monitor_register("calibrate", cmd_calibrate);   // up to 8 extra commands
```

`resp_max` is the size of the buffer, not the size of a sendable payload.

- The response goes out as `<SEQ OK <payload>\n`, and that prefix costs up to 10 bytes.
- A handler that fills `resp_max` therefore produces a line the emitter can only answer with `ERR 8 overflow`.
  - It will never truncate a payload, because that could cut a hex pair in half.
- If your payload is variable length, check it against `MON_OK_PAYLOAD_MAX` and answer `MONITOR_ERR_OVERFLOW` when it does not fit.
- On a board with no printf of its own, the `snprintf` above links libc printf (about 2.5 KB with newlib-nano); a fixed payload needs only a copy.

`monitor_register`:

- returns `false` on a duplicate name or a full table;
- matches built-in commands first, so a custom command cannot shadow `ping` or `can tx`;
- stores the name string by pointer, not by copy: pass a string literal or other permanent storage.

### Change variables while running

To tune a gain or a limit while you watch the plot, one table and one command serve every variable, and take one of the 8 slots:

```c
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { const char *name; volatile int32_t *val; int32_t min, max; } var_t;
static const var_t vars[] = {
    {"kp",  &kp_milli,  0, 10000},   // your own int32_t variables
    {"lim", &limit_ma, -500, 5000},
};

// `var` lists all, `var <name>` reads one, `var <name> <value>` sets it.
static int cmd_var(int argc, char **argv, char *resp, size_t resp_max) {
    size_t n = 0;
    if (argc > 3) return MONITOR_ERR_BADARG;
    for (size_t i = 0; i < sizeof vars / sizeof vars[0]; i++) {
        const var_t *v = &vars[i];
        if (argc > 1 && strcmp(argv[1], v->name) != 0) continue;
        if (argc == 3) {
            char *end;
            long x = strtol(argv[2], &end, 10);
            if (*end != '\0' || x < v->min || x > v->max) return MONITOR_ERR_BADARG;
            *v->val = (int32_t)x;
        }
        n += (size_t)snprintf(resp + n, resp_max - n, "%s%s=%ld", n ? " " : "", v->name, (long)*v->val);
        if (n > MON_OK_PAYLOAD_MAX) return MONITOR_ERR_OVERFLOW;   // too many to list on one line
    }
    return n ? 0 : MONITOR_ERR_BADARG;   // no such name
}
```

Register it with `monitor_register("var", cmd_var)`, then:

```bash
mcu cmd var                   # kp=1250 lim=1200
mcu cmd 'var kp 3000'         # kp=3000
mcu cmd 'var kp 99999'        # ERR 2 badarg: outside the range in the table
```

- The capture records each change beside the plot, so you can see which value gave which response.
- Keep the values as scaled integers (`kp_milli` is the gain in thousandths).
  - A `float` table needs `strtof` and `%f`, which add float `printf` and software floating point to the flash on most parts.
- An aligned 32-bit store is a single write on a 32-bit core, so an ISR reading the variable never sees half of it.
  - Two variables that must change together need a critical section.
- With `max` at `INT32_MAX`, a larger number is set to `INT32_MAX` instead of being refused, so give a real limit.

### Typed plot streams

Stream signals without float printf using typed plot streams.
Define the layout once and feed a packed little-endian struct; the monitor emits big-endian hex and rebroadcasts the definition every 5 s:

```c
static const mon_plot_def_t imu = {
    .sid = '0',
    .body = "ax:s2*0.00098:g ay:s2*0.00098:g az:s2*0.00098:g",
};
struct __attribute__((packed)) { int16_t ax, ay, az; } s = { ax, ay, az };
monitor_plot(&imu, app_tick_ms(), &s, sizeof s);   // app_tick_ms(): your own millisecond tick
```

Registration happens implicitly on the first `monitor_plot` call for a sid, and is subject to these rules:

- At most **4 concurrent streams**, each with at most **16 fields**; the body (plus the `!pd X ` prefix) must fit the 255-byte line limit.
- A bad body, a full table, or a `len` that does not match the summed field sizes returns `MONITOR_ERR_BADARG`.
  - A failed first call leaves no registration behind.
  - The first rejection of a sid also emits `!e plot <sid> badarg def|body|len|full` once (`full`: all 4 slots taken).
  - A NULL body or a sid outside `'0'..'9'` gives `!e plot ? badarg sid`.
  - A stream that never appears on the host therefore says why (`mcu lines --match "^!e"`); check the return value anyway.
- Channel names and bit-lane names share one namespace per stream: `vbat:u2 io:u1:/vbat,relay` is rejected (`def`).
  - Keep names different across streams and `!p` lines too: nothing rejects a repeat there, and the host merges the two into one channel.
- The `!pd` definition line is emitted together with the first valid sample, then re-emitted every 5 s while the stream stays registered.
  - A daemon that connects late can then still decode the stream.
  - A definition the TX ring refuses is retried at every poll and sample until it fits.
- `def->body` is cached **by pointer, not copied**.
  - It must stay valid for the life of the stream: a string literal or other static storage, never a stack buffer.
- Re-registering a sid with a **different** body is `MONITOR_ERR_BADARG`; calling again with the same body is the normal streaming case.
  - `monitor_init()` clears the registry if you truly need to redefine a stream.

The hot path (after the first call per stream) is a length check, a nibble-lookup hex encode into a static buffer, and one `uart_write`: no printf, no division, no allocation.

Note: the `!ps` contract is a **packed little-endian struct**.
Passing a native struct like the example above is only correct on little-endian targets (Cortex-M in its usual configuration, x86 hosts).
On a big-endian target, serialize each field into a byte buffer little-endian first and pass that buffer instead.

### Enum and packed-bits channels

The `<unit>` slot after the second `:` may instead carry a `<kind>` sigil (SPEC 2.5).
No firmware code change is needed to use either kind, but the body is not passed through blind.

- The monitor validates the whole field, tail included: scale, unit charset, enum items, bit lanes, and name uniqueness across channels and lanes.
- `monitor_plot` returns `MONITOR_ERR_BADARG` for anything the host's definition parser would refuse, except a scale too large for a float (`*1e999`).
- A mistyped label, a 17-character name, a `*scale` on an enum channel, or a 9th lane on a `u1` therefore fails at the first call.

**Enum/state**: `=<v>=<label>,<v>=<label>,...` maps each raw decoded integer to a label for display, e.g. a one-byte state field.
Integer types only, not `f4`.

```c
static const mon_plot_def_t st = { .sid = '4', .body = "state:u1:=0=IDLE,1=ARMED,4=RUN" };
uint8_t state = 1;
monitor_plot(&st, app_tick_ms(), &state, sizeof state);
```

**Packed bits**: `/<lane>,<lane>,...` expands the raw integer into one 0/1 channel per lane, LSB-first.
Unsigned integer types only, not `f4` or signed types.

```c
static const mon_plot_def_t gp = { .sid = '5', .body = "gpio:u1:/led,irq,pwm_en" };
uint8_t gpio = 0x05;
monitor_plot(&gp, app_tick_ms(), &gpio, sizeof gpio);
```

Both forms count against the same 255-byte line limit as any other `!pd` (SPEC 2.1): the whole line, including every field's name, type, and any enum labels or bit lane names, must fit.
A long list of enum labels or bit lanes on a stream with several fields can push the line over the limit; keep labels short if you are close to it.

### Ad-hoc plot lines with `monitor_eventf`

For throwaway "watch one variable" debugging, `monitor_eventf("p %lu v=%ld", (unsigned long)tick, (long)v)` emits an ad-hoc `!p` line.

Cast every fixed-width integer to the type its conversion names: `uint32_t` is `unsigned int` on some targets and `unsigned long` on others, and GCC and Clang now check the call.

A line over 255 bytes is cut back to its last space, so a trailing `name=value` pair is dropped whole rather than stored with a cut number.

- The first cut is followed by `!e event p overflow`, and later cut `!p` lines are only counted.
- `!e event p overflow cut=<n>` follows once a `!p` fits again, another type is cut, or 1 s passes with no cut (SPEC 2.3).
- A `!p` whose first pair does not fit still goes out as `!p <tick>`; the host stores that line as a generic event row, not a plot sample.
- Only a line with nothing left past its type, or a marker with no text past its `@tick`, is not sent at all; it still counts in the episode.

Split a wide sample across two lines, or use a typed stream, rather than rely on that.

### Markers

`monitor_mark("calibration start")` annotates the timeline: the host draws it as a full-width divider in the terminal, next to `mcu mark` and the session boundaries.

```c
monitor_mark("calibration start");      // -> "!m @<tick> calibration start"
```

- The MCU tick comes from your port's `tick_ms()` automatically, so the call takes text and nothing else.
- Text is free-form and may be built at runtime. It is sanitized on the way out like every other line, so an embedded newline cannot forge a second protocol line.
- It returns 0, or `MONITOR_ERR_BADARG` for text that emits nothing:
  - NULL, empty, or only spaces (U+0020; a tab is text, sent as `.` like any control byte);
  - on a port with no `tick_ms` only, text whose first word is an `@<digits>` tick sigil, which the host would read back as a tick nobody set.

## 6. Manual smoke checklist (against real hardware)

1. Flash the firmware, connect the debug UART to the host (USB-serial or ST-Link VCP).
2. `mcu daemon start --config config.toml`, with a `[[ports]]` table pointing at your device.
   - For example `device = "COM7"` or `"/dev/ttyACM0"`, `baud = 115200`; see [Configuration](https://github.com/dwatman/mcuscope/blob/main/docs/CONFIGURATION.md#reattach-a-board-at-every-start).
   - Or run `mcu daemon start`, then `mcu attach <device> --baud 115200 --alias board`.
3. `mcu status` -> the port shows `connected`, `rx` climbing if you print anything.
4. `mcu cmd ping` -> `monitor 1 myboard`.
   - `mcu lines` then shows one reply to it. The same reply again and again, or a steady run of `!e txdrop`, means `uart_write` returns `false` for lines it sent.
5. `mcu cmd info` -> `up=<ms> can=<n> mon=<version> ...`.
   - A `txdrop=<n>` here, or `!e txdrop <n>` in the log, means that many lines did not fit your TX ring: send less, raise the baud rate, or enlarge the ring.
6. `mcu cmd 'i2c scan'` -> the addresses that actually ACK on your bus.
7. Exercise one command per implemented bus (`i2c rd`, `spi xfer`, `gpio set/get`, `adc read`, `can tx`).
8. If CAN is wired: send a frame from another node -> `mcu can dump` shows the decoded `!can` event with the right id and payload; check `mcu cmd 'can stat'`.
   - Silence here is more often the board than the firmware.
     - Most CAN transceivers have an STBY or EN pin: confirm the GPIO driving it actually puts the part in normal mode.
     - A transceiver left asleep gives you a controller that looks perfectly healthy and a bus that never moves.
     - Then confirm termination is 120 Ω at both ends.
   - Internal loopback mode is worth one run first. It exercises `can tx` all the way to the `!can` event without the transceiver or the bus, so a failure there is unambiguously firmware.
9. If you emit plot data: `mcu log export` shows `!pd`/`!ps` (or `!p`) lines flowing, and a fresh daemon start sees a `!pd` within ~5 s.
10. Unplug and replug the UART: the daemon reconnects and capture resumes with no restart.

## 7. Footprint

Measured for release 0.6.0 with arm-none-eabi-gcc 13.2 and newlib-nano, `-ffunction-sections -fdata-sections` and `-Wl,--gc-sections`, as what the monitor adds to an otherwise empty program:

| Calls used | M0+ -Os | M4F -Os | M0+ -O2 |
|---|---|---|---|
| `monitor_init`, `monitor_poll` | 4.8 KB | 4.8 KB | 6.6 KB |
| plus `monitor_plot` | 6.7 KB | 6.7 KB | 9.6 KB |
| plus `monitor_mark` | 7.6 KB | 7.6 KB | 11.2 KB |

From the C library the monitor's own code needs only `memset`.

RAM:

- 996 bytes, 1128 once `monitor_plot` is called and 1152 with `monitor_mark` too, plus 12 per extra CAN bus. Your CAN RX ring is on top.
- The plot registry links only into a build that calls `monitor_plot`, and the over-long-event notice only into one that calls `monitor_mark` or `monitor_eventf`.

printf and libc:

- The monitor calls no printf, so these figures hold whether or not your firmware links one.
- `monitor_eventf` is the one call that uses `vsnprintf`. On a board with no printf elsewhere it adds about 3.9 KB of flash and 0.4 KB of stdio RAM.
- Link with newlib-nano (`--specs=nano.specs`), which CubeIDE selects and a hand-written Makefile or CMake project may not.
  - Against standard newlib, `vsnprintf` brings in float printf, soft-double and malloc.
  - A build that calls `monitor_eventf` then takes 22 to 29 KB more flash and 1.7 KB more RAM than on newlib-nano.
  - Against a build without the call, that is 24 to 31 KB and 2.1 KB more.

Optimisation and stack:

- Build the two monitor files at `-Os` if the rest of the firmware uses `-O2`: nothing in them is speed-critical, and it saves 1.9 to 3.6 KB.
- The plot hot path (`monitor_plot` after its first call per stream) uses no printf and no division.
- Stack: budget about 0.35 KB below `monitor_poll` (M0+ -Os), plus the deepest of your shims and registered handlers, plus exception frames.
  - `monitor_eventf` needs about 0.45 KB below its caller, more if a handler calls it mid-dispatch.
  - Check the total against your `_Min_Stack_Size` (0x400 by CubeMX default).

Each `-DMON_NO_<FAMILY>` switch saves this much on a one-bus build with `monitor_init` and `monitor_poll` only:

| Switch | M0+ -Os | M0+ -O2 |
|---|---|---|
| `MON_NO_CAN` | 1188 B flash, 20 B RAM | 1664 B, 20 B |
| `MON_NO_I2C` | 428 B | 568 B |
| `MON_NO_GPIO` | 144 B | 160 B |
| `MON_NO_ADC` | 144 B | 176 B |
| `MON_NO_SPI` | 104 B | 120 B |
| all five | 2276 B, 20 B | 3104 B, 20 B |

## 8. Under an RTOS

The monitor has no lock of its own, and every line is built in one shared buffer.
Two tasks that call it at the same time mix their lines, and the host has no way to repair them.

- Create one **recursive** mutex and hold it around every monitor call: `monitor_poll`, `monitor_plot`, `monitor_mark`, `monitor_eventf` and `monitor_init`.
  - Recursive, because `monitor_poll` runs your command handlers with the mutex held, and a handler may emit a plot line or a marker itself.
- Give `monitor_poll` its own task. Other tasks call the emit functions directly, through wrappers like the one below.
- Never call the monitor from an ISR, with or without the mutex. Hand the event to a task, as the CAN ring in section 4 does.
- Register commands before the tasks start.
- The bus shims run in the monitor's task, and this mutex does not cover your drivers. If another task uses the same bus, take the driver's own lock in the shim, and return `MONITOR_ERR_BUSY` when it is not free.
- Text your application prints on the same UART does not go through the mutex, so it must still enter the TX ring as whole lines (section 2).

With FreeRTOS (`configUSE_RECURSIVE_MUTEXES` set to 1):

```c
static SemaphoreHandle_t mon_mutex;

static void monitor_task(void *arg) {
    (void)arg;
    for (;;) {
        xSemaphoreTakeRecursive(mon_mutex, portMAX_DELAY);
        monitor_poll();
        xSemaphoreGiveRecursive(mon_mutex);
        vTaskDelay(1);         // one tick, never pdMS_TO_TICKS(1): that is 0 at a 100 Hz tick
    }
}

// Other tasks plot through this, and through similar wrappers for marks and events.
int app_plot(const mon_plot_def_t *def, const void *data, size_t len) {
    xSemaphoreTakeRecursive(mon_mutex, portMAX_DELAY);
    int rc = monitor_plot(def, app_tick_ms(), data, len);
    xSemaphoreGiveRecursive(mon_mutex);
    return rc;
}

void app_start(void) {
    mon_mutex = xSemaphoreCreateRecursiveMutex();
    monitor_port_init();
    xTaskCreate(monitor_task, "monitor", MONITOR_TASK_STACK, NULL, tskIDLE_PRIORITY + 1, NULL);
}
```

- Size `MONITOR_TASK_STACK` from the stack figures in [Footprint](#7-footprint), plus your deepest shim or handler. FreeRTOS counts it in words, ESP-IDF in bytes.
- Make the RX ring at least 256 bytes, so that it holds a whole command line.
  - A poll reads at most 64 bytes. At a 100 Hz tick and 115200 baud about 115 bytes arrive between two polls, so a long command waits in the ring while it is read.
- Size the CAN RX ring for the time between polls too: at a 100 Hz tick that is 10 ms, about 80 eight-byte frames on a full 1 Mbit/s bus, or 200 with no data.
- A command handler holds the mutex until it returns, so a slow one also delays every task that emits. It must not wait for a task that is itself waiting to emit.

What to expect in each environment:

| Environment | State | What to do |
|---|---|---|
| STM32 superloop, LL or registers | the target of this guide | sections 1 to 6 |
| STM32 superloop, HAL | same | write the RX and TX rings yourself: HAL has none |
| FreeRTOS | not tested on hardware | the mutex and the task above |
| ESP-IDF | not tested | as FreeRTOS; keep the shims [in the port file](#a-shim-that-is-ignored); `uart_write_bytes` waits for space, so return `false` first if `uart_get_tx_buffer_free_size` reports too little |
| Zephyr | not tested | the same structure with a `k_mutex`, which is recursive |
| Arduino | not tested | name the port file `monitor_port.cpp`; `uart_write` returns `false` unless `Serial.availableForWrite() >= len` |

On Arduino the core's TX buffer is often 64 bytes, which refuses every longer line.
Enlarge it if your core allows, or put a ring of your own in front of it.
