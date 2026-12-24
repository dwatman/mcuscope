# Checking MCUscope on real hardware

The test suite and CI use simulated boards.
`tools/hw_check.py` covers what they cannot: a real serial port, a real board, and a Windows desktop.
It says what to do (press reset, pull the cable), watches for it, and judges the result.

## Run it

From a source checkout with the [development setup](DEVELOPMENT.md):

```bash
cd host
uv run python ../tools/hw_check.py                      # asks what to test
uv run python ../tools/hw_check.py --rehearse adapter   # the same steps with a simulated board
```

A board takes about 10 minutes, a computer (`--pc`) about 10.
On Linux run it as a normal user, because root gets past the port lock.

- **What the board sees:** `ping` and `info` only, never a command that drives a pin or a bus. Opening the port can still reset a board, and you are asked to cut its power, so disconnect loads that must not switch.
- **Your own setup:** untouched. The script starts its own daemon with its own port number, config and capture. If your daemon uses the board's port, the script tells you what to run so that it lets go.
- **Flash first:** the board should run the monitor files of this checkout. A board with no monitor gets the checks that need only text.
- **Stopping:** Ctrl-C asks whether to skip the check, repeat it or quit. `--resume` goes on with the newest unfinished run, and `--resume --only lock,reset` repeats those checks in the newest run that has them. A check you skipped counts as done, so repeat it that way too.
- **Results:** `~/mcuscope-hw-check/<date>-<what>/report.md`. The folder also has the capture and the daemon's logs, to look into a failure. It is outside the repository because it holds your board's output.

## A full round

`--list` shows which of these are done on this computer:

1. A board behind a USB adapter or debug probe, on Linux.
2. The same on Windows.
3. A board whose own USB is the serial port, on either.
4. The checks of a Windows computer: `--pc`.

## The checks

| Name | What it shows |
|---|---|
| `connect` | Lines arrive, the monitor answers, and it is this checkout's version |
| `traffic` | A minute of pings and lines with nothing lost |
| `lock` | Another program cannot open the port until `mcu release`, and a second alias for it is refused |
| `restart` | `mcu daemon restart` brings the port back, and leaves a released one released |
| `kill` | A killed daemon leaves the port free, and a saved port is opened at the next start |
| `locked-stop` | The daemon stops while another program blocks the capture database |
| `txdrop` | Lines the board had no room for are all announced by `!e txdrop` |
| `reset`, `power` | Adapter only: a reset shows in the ticks, and the first boot line is captured |
| `native-reset` | Own USB only: `mcu assert --expect-reset` accepts the one disconnect of a reset |
| `unplug` | The cable out and in, twice |
| `socket` | A port attached by USB serial number is found in another USB socket |
| `pc-tests`, `pc-second` | The capture lock's tests, and a second daemon refused |
| `pc-export` | A redirected export has the same bytes as one written with `-o` |
| `pc-stalled` | A browser that stops reading makes the daemon drop and count, not grow |
| `pc-names`, `pc-toolbar`, `pc-scaling` | Fonts and layout in the web UI, which only a person can judge |

`txdrop` asks for `info` about twice as fast as the line can carry the replies, for 1.5 s.
It is skipped when nothing was lost: the board sends few plot or CAN lines, or its USB is faster than the burst.
