# CLAUDE_SNIPPET.md

Paste the block below into `~/.claude/CLAUDE.md` (or a project `CLAUDE.md`) so Claude Code knows the hardware debug bridge is available and how to drive it.

The examples quote with double quotes on purpose: an agent may run them through `cmd.exe` on Windows, where single quotes are not quoting characters and would reach `mcu` as part of the argument.

```markdown
## Hardware debug bridge (MCUscope)

A local serial-to-hardware bridge is available via the `mcu` CLI (daemon `mcuscoped` on 127.0.0.1:8558).
Use it to talk to the attached MCU.

- Check it first: `mcu status` (exit 3 means the daemon is not running).
- Before the first use run `mcu ai-guide`: one page with the rules and the list of topics. Then read the topic for the job, such as `mcu ai-guide flash` (did new firmware boot and stay up), `crash`, `console` (a shell or bootloader), `can`, `plot` or `assert`.
- Typical loop:
  - `mcu cmd "<command>"` to send and get the response;
  - `mcu wait --match <regex>` to block until an async line arrives (`--send "<command>"` sends first);
  - `mcu lines`/`mcu tail` to query the capture (`--no-data` leaves out plot and CAN data lines, which bury the text of a busy board).
- Wrap a test run in `mcu session start <name>` / `mcu session stop`, then query just that run with `mcu lines --session <name>` instead of guessing at time windows.
- Decide pass/fail on an exit code rather than by reading the log:
  - `mcu assert --session <name> --expect "CALIB DONE" --forbid "ERR|retry"` judges a stored run (exit 0 pass, 1 fail);
  - `mcu assert --timeout MS --expect ...` (no `--session`) judges a live window instead.
- Pass `--json` when you parse or branch on the answer (`status`, `ports`, `cmd`, `wait`, `assert`); read log lines (`lines`, `tail`, `log export`) as text, which is about a third of the size.
- Exit codes: 0 ok/match, 1 error (including a daemon that stopped answering), 2 a timeout the board or the wait reported, 3 daemon unreachable.
- Pitfalls:
  - With more than one port attached, every write (`cmd`, `send`, `wait`/`assert --send`, bus commands) needs `-p <alias>`; reads without `-p` span every port.
  - `wait` and `assert` judge only lines the board sent: their own command, markers and sys notices never match or count, so match the board's reply, not the command text.
  - A `--send` the monitor refuses or never answers ends `wait` at once with `send_failed`, exit 1.
  - A verdict over a window that held no lines is `empty`, exit 1 (a `--forbid` over nothing proves nothing); `--allow-empty` accepts it. One whose window has lines missing is `incomplete`, exit 1: retry it when `dropped` is non-zero; `gaps` names lines the capture itself lost, or a port that was disconnected. For a planned reset of a board whose own USB is the serial port, add `--expect-reset`.
  - When the board repeats the expected line anyway, add `--fresh-ms N` (N longer than its period) to `wait` or a live `assert`: `stale`, exit 1, means it was already there before the window.
  - `-p <alias>` reads also show the daemon's own rows (markers made without `-p`, session boundaries); `wait`/`assert` do not, so mark with `mcu -p <alias> mark ...`.
  - With `--json`, an error carries `kind` (`no_such_port`, `port_disconnected`, `usage`, ...) to act on instead of the text.
  - `mcu lines --since-id N --limit M` pages forward: the next M rows above id N, not the newest; while it reports `truncated`, call again from the newest id returned.
```
