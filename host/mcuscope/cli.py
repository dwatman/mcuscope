"""The `mcu` command-line client: a thin HTTP client of mcuscoped (SPEC 4).

Exit-code contract (for AI use): 0 success/match, 1 error (bus ERR, HTTP error, bad
usage), 2 timeout, 3 daemon unreachable. With --json, each command prints exactly one
JSON object (streaming commands print one object per line).
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import io
import json
import math
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import typer

from . import __version__, _stdio, cli_argv, cli_daemonctl
from . import protocol as p
from .cli_client import (
    DEFAULT_URL,
    Client,
    Settings,
    bypasses_proxy,
    check_daemon_version,
    die_bad_url,
    error_text,
    resolve_url,
    start_hint,
)
from .cli_daemonctl import (
    DAEMON_START_TIMEOUT_S,
    PortRestore,
    _abandon_daemon,
    _host_port,
    _index_build,
    _open_append,
    _pid_file,
    _reap_losing_start,
    _record_own_daemon,
    _remove_pid_record,
    _request_shutdown,  # noqa: F401  (re-exported for the tests)
    _start_timeout_default,  # noqa: F401  (re-exported for the tests)
    _status_body,
    _status_or_refusal,
    _status_pid,
    _stderr_log_path,
    _stderr_tail,
    _stop_running_daemon,
    _write_pid_record,
    daemon_elsewhere,
    port_restore_line,
    require_bindable,
)
from .cli_group import McuGroup
from .cli_output import (
    ABORT_EXCEPTIONS,
    EXIT_EXCEPTIONS,
    USAGE_ERRORS,
    AtomicOut,
    BadFieldError,
    LineDecoder,
    _field,
    _fmt_value,
    _list_field,
    _silence_stderr,
    _silence_stdout,
    _stdout_unwritable,
    cmd_err_text,
    confirm_or_exit,
    daemon_error_kind,
    decided,
    decided_code,
    decimal_float,
    die,
    die_daemon,
    emit_cmd_result,
    emit_stream,
    err,
    error_object,
    finite_option,
    fmt_age,
    fmt_can_id,
    fmt_datetime,
    fmt_frame,
    fmt_line,
    fmt_num,
    fmt_size,
    fmt_ts,
    guard_stdout,
    hex_bytes,
    json_mode,
    note_truncated,
    number_field,
    out_json,
    output_failed,
    parse_clock,
    positive_option,
    quiet_text,
    reset_output_state,
    set_json_mode,
    silence_text,
)
from .render import is_data_row, one_line, same_day, without_sgr

# `asyncio`, `websockets`, `platformdirs` and `httpx` are imported where they are used
# (the follow loop, the pid-file helper, the client), not here. They cost about 100 ms of
# the CLI's startup, and `--help`, `--version` and `ai-guide` would pay it for nothing -
# which matters when an agent runs `mcu` dozens of times in a session.

def settings_of(ctx: typer.Context) -> Settings:
    if ctx.meta.pop(_PORT_CHECK_DUE, False):
        _check_port(ctx.obj)
    return ctx.obj


# -- option helpers -------------------------------------------------------------------

def refuse_empty(value: Any) -> Any:
    """Click callback: an option given an empty text, or a list holding one, is bad usage.

    It is an unset shell variable (`--session "$RUN"`). Read as "not given" it widened a
    verdict to the whole capture; as a pattern it matches every line.
    """
    if value == "" or (isinstance(value, (list, tuple)) and "" in value):
        raise typer.BadParameter("the value is empty (an unset variable?)")
    return value


def session_option(help_text: str = "Scope to a session name/id.") -> Any:
    return typer.Option(None, "--session", help=help_text, callback=refuse_empty)


# -- app + global options -------------------------------------------------------------

app = typer.Typer(
    cls=McuGroup, add_completion=True, no_args_is_help=True,
    help="mcu: hardware debug bridge CLI.\n\nStart with 'mcu daemon start', find your board "
         "with 'mcu devices', then 'mcu attach DEVICE' and 'mcu tail -f'.",
)


def _version_callback(value: bool) -> None:
    if value:
        # is_eager, so this runs before the group callback sets the output mode; the mode
        # is read from the argv split in _dispatch instead, which is why --json reaches
        # this at all. Two prose lines here used to escape the SPEC 4 promise.
        if json_mode():
            out_json({"version": __version__, "python": _stdio.python_line()})
        else:
            print(f"mcuscope {__version__}")
            print(_stdio.python_line())
        raise typer.Exit()


@app.callback()
def _global(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="Machine-readable JSON output."),
    port: str | None = typer.Option(
        None, "--port", "-p",
        help="Port alias from 'mcu ports'. Commands that write to a board need it whenever "
             "more than one port is attached; reads without it span every port.",
    ),
    url: str | None = typer.Option(None, "--url", help="Daemon base URL (or env MCUSCOPE_URL)."),
    token: str | None = typer.Option(
        None, "--token", help="Access token for a remote daemon (or env MCUSCOPE_TOKEN)."
    ),
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True,
        help="Show the mcu client version and exit.",
    ),
) -> None:
    resolved_token = token or os.environ.get("MCUSCOPE_TOKEN") or None
    set_json_mode(json_out)
    if resolved_token is not None and not (
        resolved_token.isascii() and resolved_token.isprintable()
        and resolved_token == resolved_token.strip()
    ):
        # An HTTP header value is ASCII (SPEC 3.4's token is), and httpx refuses anything
        # else with a UnicodeEncodeError from deep inside its header encoding - a traceback
        # and a crash log where the user's mistake is right here on the command line. A
        # control character (the CR of a CRLF env file) failed in the transport instead,
        # which read as "daemon unreachable".
        die("token must be ASCII with no line ending, control character or outer space "
            "(--token, or MCUSCOPE_TOKEN)", 1)
    if port == "":
        # The daemon reads port "" as its own rows (SPEC 3.5), so reads that drop an empty
        # value and bodies that forward it would disagree; refuse it here for every command.
        die("-p/--port is empty: name a port alias, or leave -p out to span every port", 1)
    local = ctx.invoked_subcommand in _LOCAL_COMMANDS
    resolved, url_from, bind_host = (url or DEFAULT_URL, "flag", None) if local \
        else resolve_url(url)
    ctx.obj = Settings(
        url=resolved.rstrip("/"), json_out=json_out, port=port, token=resolved_token,
        url_from=url_from, bind_host=bind_host,
    )
    if port is not None and ctx.invoked_subcommand in _PORT_UNUSED:
        # Checked when the command body starts, so `-p X <cmd> --help` asks no daemon.
        ctx.meta[_PORT_CHECK_DUE] = True


# Commands that talk to no daemon: the config is not read for an address they never use.
_LOCAL_COMMANDS = {"ai-guide", "config"}
# Daemon commands that read nothing from -p: an unknown one is refused here, since nothing
# downstream would (SPEC 4). Every other command sends -p and the daemon refuses it.
_PORT_UNUSED = {"status", "ports", "devices", "plotjuggler", "pj", "attach", "detach",
                "release", "reconnect", "session"}
_PORT_CHECK_DUE = "mcu.port_check_due"


def _check_port(s: Settings) -> None:
    """Exit 1 unless `s.port` is attached or has stored rows (a detached board's history)."""
    body = Client(s).get("/ports")
    ports = _list_field(body, "ports")
    stored = body.get("stored") if isinstance(body.get("stored"), list) else []
    if s.port not in {pt.get("alias") for pt in ports} | set(stored):
        die(f"error: no such port: {s.port}", 1, "no_such_port")


# -- status / ports -------------------------------------------------------------------


# The store's capture_error names a WAL the restart would replay; the store's tests import
# this to pin that its message still carries it.
MOVE_ASIDE = "aside before restarting"


@app.command()
def status(ctx: typer.Context) -> None:
    """Daemon and port health."""
    s = settings_of(ctx)
    body = Client(s).get("/status")
    if s.json_out:
        out_json(body)
        return
    # Same treatment: a capture at its size cap is silently deleting the oldest half of
    # the run about to be queried, and this was the one /status counter never shown.
    trimmed = body.get("lines_trimmed", 0)
    trim = f"  trimmed={trimmed}" if trimmed else ""
    expired = body.get("lines_expired", 0)
    trim += f"  expired={expired}" if expired else ""   # deleted for age (retention_days)
    print(
        f"mcuscoped {one_line(body['version'])}  up {fmt_num(body['uptime_s'])}s  "
        f"db {one_line(body['db_path'])}{_capture_size(body)}{trim}"
    )
    print(f"  web UI: {_ui_url(s)}")
    # The store's writer task is what turns received lines into rows; with it dead the
    # daemon still answers, still reads the port and still counts rx, so every other line
    # of this output looks healthy while nothing is being captured (review class 12).
    if body.get("capture_error"):
        cause = str(body["capture_error"])
        then = "then restart" if MOVE_ASIDE in cause else "restart"
        print(f"  CAPTURE STOPPED: {one_line(cause)}; {then} the daemon (mcu daemon restart)")
    elif body.get("writer_alive", True) is False:
        print("  CAPTURE STOPPED: the store writer is not running; no lines are being saved")
    if body.get("db_read_error"):
        # db_content_bytes is 0 and session null then, which reads like an empty capture.
        print(f"  CAPTURE UNREADABLE: {one_line(str(body['db_read_error']))}")
    if body.get("write_errors"):
        # A count over the daemon's life, so it does not claim the failure is still on.
        why = body.get("write_error_detail")
        print(f"  LINES NOT SAVED: write_errors={body['write_errors']} since the daemon started; "
              + (f"the last: {one_line(str(why))}" if why else "check for a full disk"))
    if isinstance(body.get("db_locked_since"), (int, float)):
        print(f"  CAPTURE BLOCKED: another process has held a write lock on the capture "
              f"since {fmt_datetime(body['db_locked_since'])}; close it")
    if isinstance(body.get("disk_full_in_s"), (int, float)):
        free = body.get("disk_free_bytes")
        room = f" ({fmt_size(free)} free)" if isinstance(free, int) else ""
        print(f"  DISK FILLING UP: full in about {fmt_age(body['disk_full_in_s'])} at the rate the "
              f"capture is growing{room}; free some space, delete old lines (mcu purge) or set "
              f"storage.max_db_bytes")
    # The daemon runs on with a default in place of what it refused, so a rejected size cap
    # is no cap at all.
    warnings = body.get("config_warnings")
    for warning in warnings if isinstance(warnings, list) else []:
        print(f"  config warning: {one_line(str(warning).removeprefix('config: '))}")
    # The release check (SPEC 3.6) had only one delivery, the web UI badge, which reaches
    # nobody driving the CLI - and an agent or a headless bench is the normal way to use
    # this. The block is null when the check is switched off.
    upd = _field(body, "update", optional=True)
    if upd and upd.get("available"):
        # The two installers README.md documents, in the same order. Not `pip install -U`:
        # plain pip is not an install path this project recommends (no isolation, and a
        # Debian/Ubuntu system python refuses it under PEP 668), so it must not be the
        # command the tool itself hands people.
        print(
            f"  update available: mcuscope {one_line(upd['latest'])}  "
            f"(uv tool upgrade mcuscope, or pipx upgrade mcuscope)"
        )
    sess = _field(body, "session", optional=True)
    if sess:
        # With the start time: a named session outlives daemon runs, so one left open for
        # a week is worth noticing here (it also holds the retention floor there).
        print(f"  session: {one_line(sess['name'])} (id {sess['id']}, running since "
              f"{fmt_datetime(number_field(sess, 'started_ts'))})")
    # Quiet when off, like drops and write errors: only an active stream is news.
    pj = _field(body, "plotjuggler", optional=True)
    if pj and pj.get("enabled"):
        print(f"  plotjuggler: streaming to {one_line(pj['dest'])}")
    ports = _list_field(body, "ports")
    if not ports:
        print("  no ports attached (see 'mcu devices', then 'mcu attach DEV')")
    for pt in ports:
        state = _port_state(pt)
        print(
            f"  {one_line(pt['alias']):<10} {_port_name(pt)}  @{pt['baud']}  {state}"
            f"{_port_target(pt)}  rx={pt['lines_rx']} tx={pt['lines_tx']}"
            f"{_port_losses(pt)}{quiet_text(pt)}"
        )


def _capture_size(body: dict) -> str:
    """` (SIZE)` for the capture on disk, with the cap and what is measured against it."""
    size, cap, used = (body.get(k) for k in ("db_size_bytes", "db_max_bytes", "db_content_bytes"))
    if not isinstance(size, int):
        return ""
    # The cap applies to the content, not to the file, which keeps its freed pages.
    capped = f"; {fmt_size(used)} of the {fmt_size(cap)} cap used" \
        if cap and isinstance(cap, int) and isinstance(used, int) else ""
    return f" ({fmt_size(size)}{capped})"


# A port's counters of what went wrong, shown only when non-zero: (label, /ports field).
_LOSS_FIELDS = (
    ("dropped", "rx_dropped"),             # rx lines shed before storage
    ("rx_replaced", "rx_replaced"),        # rx lines with a byte above 0x7F, stored as U+FFFD
    ("plot_name_refused", "plot_name_refused"),   # !p/!ps lines past the plot name cap
    ("plot_undecodable", "plot_undecodable"),     # plot lines the daemon could not read
    ("can_undecodable", "can_undecodable"),       # !can lines that did not decode
    ("resets", "resets"),                  # times the board's tick went back
)


def _port_losses(pt: dict) -> str:
    return "".join(f" {label}={pt[field]}" for label, field in _LOSS_FIELDS if pt.get(field))


def _port_name(pt: dict) -> str:
    """The port it landed on, with pyserial's description; the requested string is in --json."""
    name = pt.get("resolved_device") or pt["device"]
    desc = pt.get("description")
    return one_line(f"{name} ({desc})" if desc else name)


def _port_state(pt: dict) -> str:
    if pt.get("held"):
        return "held (disconnected on request)"
    if not pt["connected"]:
        reason = pt.get("disconnect_reason")
        if reason == "open_failed" and pt.get("disconnect_detail"):
            reason += f": {one_line(str(pt['disconnect_detail']))}"
        return f"disconnected ({one_line(reason)})" if reason else "disconnected"
    if pt.get("write_failures"):
        # RX still flowing while every write times out is not "connected" in any useful
        # sense (a V3PWR VCP did this after a target power cycle); say so with the streak.
        since = fmt_ts(number_field(pt, "write_failing_since")) \
            if pt.get("write_failing_since") else "?"
        return f"DEGRADED: {pt['write_failures']} write failures since {since}"
    return "connected"


def _port_target(pt: dict) -> str:
    """` target=<name>` from the connect-time ping, or nothing when the board did not answer."""
    return f" target={one_line(pt['target'])}" if pt.get("target") else ""


@app.command()
def ports(ctx: typer.Context) -> None:
    """List attached ports."""
    s = settings_of(ctx)
    body = Client(s).get("/ports")
    if s.json_out:
        out_json(body)
        return
    ports = _list_field(body, "ports")
    if not ports:
        print("no ports attached (see 'mcu devices', then 'mcu attach DEV')")
        return
    for pt in ports:
        state = _port_state(pt)
        print(f"{one_line(pt['alias']):<10} {_port_name(pt)}  @{pt['baud']}  {state}"
              f"{_port_target(pt)}{_port_losses(pt)}{quiet_text(pt)}")


@app.command(name="plotjuggler")
@app.command(name="pj", hidden=True)
def plotjuggler(
    ctx: typer.Context,
    state: str | None = typer.Argument(
        None, metavar="[on|off]", help="Enable or disable; omit to show the current state."
    ),
    dest: str | None = typer.Argument(
        None, metavar="[HOST:PORT]", help="UDP destination; omit to keep the current one."
    ),
    save: bool = typer.Option(
        False, "--save", help="Also write the result to the config file as the default."
    ),
) -> None:
    """Show or set UDP plot streaming to PlotJuggler. Alias: mcu pj."""
    s = settings_of(ctx)
    client = Client(s)
    if state is None:
        if save:
            die("--save needs on or off: there is no state change to save", 1)
        body = client.get("/plotjuggler")
    else:
        if state not in ("on", "off"):
            die(f"expected 'on' or 'off', got {state!r}", 1)
        body = client.put("/plotjuggler", {"enabled": state == "on", "dest": dest})
        if save:
            client.put(
                "/config/plotjuggler",
                {"enabled": body["enabled"], "dest": body["dest"]},
            )
    if s.json_out:
        out_json(body)
        return
    word = "on" if body["enabled"] else "off"
    saved = "  (saved to config)" if save and state is not None else ""
    print(f"plotjuggler: {word}  dest {one_line(body['dest'])}{saved}")


@app.command()
def devices(ctx: typer.Context) -> None:
    """List host serial devices (find /dev/ttyACM0, COMx before `mcu attach`)."""
    s = settings_of(ctx)
    body = Client(s).get("/devices")
    if s.json_out:
        out_json(body)
        return
    devs = _list_field(body, "devices")
    if not devs:
        print("no serial devices found")
        return
    # After the empty check, not before it: "no serial devices found" under a header row
    # reads as a table that failed to load. The widths match the rows below.
    print(f"{'device':<16} {'description':<28} {'vid:pid':<10} {'serial':<16}")
    for d in devs:
        vid_pid = d.get("vid_pid") or "-"
        serial = d.get("serial_number") or "-"
        by_id = d.get("by_id")
        line = f"{d['device']:<16} {d['description'] or '-':<28} {vid_pid:<10} {serial:<16}"
        if by_id:
            line += f" {by_id}"
        print(one_line(line))   # the names come from the device's own USB descriptors


def _derive_alias(device: str) -> str:
    if "://" in device:
        return "board"
    # Normalize Windows separators so \\.\COM7 and C:\...\dev yield the last component
    # on any host platform (os.path.basename only splits on the native separator).
    dev = device.replace("\\", "/")
    base = os.path.basename(dev.rstrip("/")) or "board"
    # A serial number is arbitrary USB text; keep the derived alias inside ALIAS_RE so the
    # refusal, if any, names an option the user typed.
    return re.sub(r"[^A-Za-z0-9_.-]", "-", base)[:32].lstrip("_.-") or "board"


# The line endings an outgoing line may carry (SPEC 2.1), taken from protocol.EOL_BYTES
# rather than copied: a fourth spelling added there would otherwise be refused here.
# Validated in the client so a typo is bad usage (exit 1) with a message naming the
# option, not a 422 from a request that should never have been sent.
EOL_CHOICES = tuple(p.EOL_BYTES)


def eol_option(value: str | None) -> str | None:
    if value is not None and value not in EOL_CHOICES:
        raise typer.BadParameter(
            f"expected one of {', '.join(EOL_CHOICES)}, got {value!r}", param_hint="--eol"
        )
    return value


EOL_OPTION = typer.Option(
    None, "--eol", callback=eol_option, metavar="none|lf|crlf",
    help="Line ending for this send (default: the port's own setting). "
         "`--eol none` appends nothing, which is how a bare control character is sent.",
)


@app.command()
def attach(
    ctx: typer.Context,
    device: str | None = typer.Argument(
        None, help="Device: /dev/ttyACM0, COM7, socket://host:port (or use --serial)"
    ),
    serial: str | None = typer.Option(
        None, "--serial", metavar="SN",
        help="Attach the USB device with this serial number (the 4th column of "
             "`mcu devices`), whatever name it enumerates under; survives a replug.",
    ),
    baud: int = typer.Option(115200, "--baud", help="Baud rate."),
    alias: str | None = typer.Option(
        None, "--alias",
        help="Name for this port (default: the device's basename, or 'board' for a URL).",
        callback=refuse_empty,
    ),
    eol: str = typer.Option(
        "lf", "--eol", callback=eol_option, metavar="none|lf|crlf",
        help="Line ending this port appends to everything sent to it.",
    ),
    identify: bool = typer.Option(
        True, "--identify/--no-identify",
        help="Send one `ping` on every connect to learn the board's name; turn it off for "
             "firmware that is not the monitor.",
    ),
    save: bool = typer.Option(
        False, "--save",
        help="Also save the port to the config file, so every daemon start attaches it.",
    ),
) -> None:
    """Attach a serial port, by device name or by USB serial number."""
    s = settings_of(ctx)
    if serial is not None:
        serial = serial.strip()
        if not serial:
            # A blank serial attaches a port that can never connect.
            die("error: --serial is blank; give the serial number from 'mcu devices'", 1)
    # Named refusals: the daemon resolves a serial number to a device on every open, so
    # a body carrying both would leave which one wins up to the endpoint.
    if device and serial:
        die("error: give a device or --serial, not both", 1)
    if not device and not serial:
        die("error: give a device, or --serial SN (see 'mcu devices')", 1)
    target = device or serial or ""
    body: dict[str, Any] = {"alias": alias or _derive_alias(target), "baud": baud, "eol": eol,
                            "identify": identify}
    if device:
        body["device"] = device
    else:
        body["serial_number"] = serial
    client = Client(s)
    listed = client.probe("GET", "/ports")
    ports = listed.get("ports") if isinstance(listed, dict) else None
    before = next((pt for pt in ports if isinstance(pt, dict) and pt.get("alias") == body["alias"]),
                  None) if isinstance(ports, list) else None
    unsaved = "" if save else _unsaved_note(client, body)
    res = client.post("/ports", body)
    if before is not None:
        # The daemon retargets an existing alias; say so, or a typo'd --alias silently moves
        # another board's name. A serial-bound port reports its resolved device (or, until
        # it connects, the serial) as `device`, so the binding is read from `serial_number`.
        was_sn = before.get("serial_number")
        was = f"serial {was_sn}" if was_sn else before.get("device")
        now = f"serial {serial}" if serial else target
        if was != now:
            err(one_line(f"note: {body['alias']} was attached to {was}; it now names {now}"))
    if save:
        for other in _save_port(client, body):
            err(f"note: {other} is saved for the same device; the daemon no longer attaches it "
                "at start")
    port = _await_open(client, _field(res, "port"))
    if s.json_out:
        out_json({**res, "port": port, "saved": save})
        return
    _print_opened("attached", port, device if device else f"serial {serial}")
    if save:
        print("saved: the daemon attaches it at every start")
    elif unsaved:
        err(unsaved)


# How long `attach` and `reconnect` wait for the first open attempt, to report its result.
OPEN_WAIT_S = 1.0


def _await_open(client: Client, port: dict[str, Any]) -> dict[str, Any]:
    """`port` as /ports shows it once its first open attempt has resolved, or after OPEN_WAIT_S.

    POST /ports answers before the attempt, so a typo in a device path and a healthy board
    read alike in it.
    """
    deadline = time.monotonic() + OPEN_WAIT_S
    while port.get("disconnect_reason") == "connecting" and time.monotonic() < deadline:
        time.sleep(0.05)
        listed = client.probe("GET", "/ports")
        ports = listed.get("ports") if isinstance(listed, dict) else None
        port = next((pt for pt in ports if isinstance(pt, dict)
                     and pt.get("alias") == port.get("alias")), port) \
            if isinstance(ports, list) else port
    return port


def _print_opened(verb: str, port: dict[str, Any], shown: str) -> None:
    """What became of an open. Never a failure: attaching a board that has no power yet is
    supported, and the daemon keeps retrying."""
    head = one_line(f"{verb} {port['alias']} -> {shown}")
    if port.get("connected"):
        print(f"{head} (connected)")
    elif port.get("disconnect_reason", "connecting") == "connecting":
        print(f"{head} (still opening; see 'mcu status')")
    else:
        detail = one_line(str(port.get("disconnect_detail") or port["disconnect_reason"]))
        print(f"{head}, not open: {detail}; MCUscope keeps retrying")
        hint = _open_hint(detail)
        if hint:
            print(f"  {hint}")


def _open_hint(detail: str) -> str:
    """What usually causes an open error. Told apart by how pyserial prints it on each OS, not
    by this machine's OS or by the message, which Windows translates."""
    if "this MCUscope" in detail:
        return "'mcu ports' shows the other alias; detach one of the two"
    if "PermissionError(13" in detail or "[Errno 16]" in detail:
        return "another program has the port open; close it there"
    if "[Errno 13]" in detail:
        return ("no permission: add your user to the group that owns the device (usually "
                "dialout: sudo usermod -aG dialout $USER), then log in again")
    return ""


# What GET /config lists per port and PUT /config/ports takes back.
_PORT_KEYS = ("alias", "device", "serial_number", "baud", "eol", "autoconnect", "identify")


def _saved_ports(config: Any) -> list[dict[str, Any]]:
    ports = config.get("ports") if isinstance(config, dict) else None
    return [{k: pt.get(k) for k in _PORT_KEYS} for pt in ports if isinstance(pt, dict)] \
        if isinstance(ports, list) else []


def _saved_form(body: dict[str, Any]) -> dict[str, Any]:
    """The saved entry that attaches the port an attach `body` describes at every start."""
    return {**dict.fromkeys(_PORT_KEYS), **body, "autoconnect": True}


def _unsaved_note(client: Client, body: dict[str, Any]) -> str:
    """What the next daemon start does with a port attached without --save, "" when it comes
    back as it is because the config already has it."""
    entry = next((pt for pt in _saved_ports(client.probe("GET", "/config"))
                  if pt["alias"] == body["alias"]), None)
    if entry == _saved_form(body):
        return ""
    if entry is None or not entry["autoconnect"]:
        return "not saved: gone when the daemon stops (--save keeps it)"
    was = f"serial {entry['serial_number']}" if entry["serial_number"] else entry["device"]
    return one_line(
        f"not saved: the config still has {entry['alias']} as {was} @{entry['baud']}, "
        "which the next daemon start attaches (--save replaces it)")


def _device_key(entry: dict[str, Any], devices: list[Any]) -> str | None:
    """The device a saved `entry` names, by-id link and serial number looked up in /devices."""
    sn, dev = entry.get("serial_number"), entry.get("device")
    if dev and re.fullmatch(r"(\\\\\.\\)?com\d+", dev, re.IGNORECASE):
        dev = dev.upper().removeprefix("\\\\.\\")    # as the daemon compares them
    for d in devices:
        if isinstance(d, dict) and d.get("device") and (
                d.get("serial_number") == sn if sn
                else dev is not None and dev in (d["device"], d.get("by_id"))):
            return d["device"]
    return f"serial {sn}" if sn else dev


def _on_this_machine(client: Client) -> bool:
    """Whether the daemon runs here, so its device paths can be looked up: a loopback url alone
    can be a tunnel to another machine."""
    from .pidfile import pid_running

    status = client.probe("GET", "/status")
    pid = _status_pid(status, "pid") if isinstance(status, dict) else None
    return pid is not None and pid_running(pid) and bypasses_proxy(client.s.url)


def _save_port(client: Client, body: dict[str, Any]) -> list[str]:
    """Write an attached port into the saved list, in its place when the alias is there.

    Another saved alias of the same device is set not to attach at start, where the daemon takes
    the first and refuses the rest; those aliases are returned.
    """
    entry = _saved_form(body)
    listed = client.probe("GET", "/devices")
    devices = listed.get("devices") if isinstance(listed, dict) else None
    devices = devices if isinstance(devices, list) else []
    key = _device_key(entry, devices)
    from .config import device_names  # imports tomlkit: not for every command

    # /devices lists one link of a device; the others (by-path, a udev name) only the disk has.
    names = device_names(key) if _on_this_machine(client) else set()

    def same_device(pt: dict[str, Any]) -> bool:
        other = _device_key(pt, devices)
        return other == key or not names.isdisjoint(device_names(other))

    twins: list[str] = []
    status, answer = 0, None
    for _attempt in range(3):
        status, config, _ = client.probe_status("GET", "/config")
        answer = config
        if status != 200 or not isinstance(config, dict):
            break
        ports = _saved_ports(config)
        at = next((i for i, pt in enumerate(ports) if pt["alias"] == entry["alias"]), len(ports))
        ports[at:at + 1] = [entry]
        # Two connections to one URL are allowed.
        twins = [] if "://" in (key or "") else [
            pt["alias"] for pt in ports if pt is not entry and pt["autoconnect"]
            and same_device(pt)]
        ports = [{**pt, "autoconnect": False} if pt["alias"] in twins else pt for pt in ports]
        status, answer, _ = client.probe_status(
            "PUT", "/config/ports", timeout=10.0,
            body={"revision": config.get("revision"), "ports": ports})
        if status != 409:       # 409: the file changed since the read, so read it again
            break
    if status != 200:
        why = answer.get("error") if isinstance(answer, dict) else None
        die_daemon(f"attached {entry['alias']}, but not saved to the config: "
                   f"{why or 'the daemon gave no usable answer'}")
    return twins


@app.command()
def release(
    ctx: typer.Context,
    alias: str = typer.Argument(..., help="Port alias from 'mcu ports'."),
) -> None:
    """Close a port so another program (a flasher) can use it, until `mcu reconnect`."""
    s = settings_of(ctx)
    res = Client(s).post(f"/ports/{_alias_path(alias)}/disconnect", {})
    if s.json_out:
        out_json(res)
    else:
        print(f"released {alias} ({_port_name(_field(res, 'port'))} is free); "
              f"'mcu reconnect {alias}' takes it back")
        if also := res.get("also_released"):
            print(f"also released, as another name of the same device: {', '.join(also)}")


@app.command()
def reconnect(
    ctx: typer.Context,
    alias: str = typer.Argument(..., help="Port alias from 'mcu ports'."),
) -> None:
    """Open a released port again, or retry one that is down without waiting."""
    s = settings_of(ctx)
    client = Client(s)
    res = client.post(f"/ports/{_alias_path(alias)}/reconnect", {})
    port = _await_open(client, _field(res, "port"))
    if s.json_out:
        out_json({**res, "port": port})
    else:
        _print_opened("reconnected" if port.get("connected") else "reconnecting", port,
                      _port_name(port))


def _alias_path(alias: str) -> str:
    """`alias` as one segment of a /ports/... path."""
    if "/" in alias:
        # The daemon decodes %2F back to a path separator, so no route could receive it.
        die(f"invalid alias {alias!r}: an alias cannot contain '/'", 1)
    if alias in ("", ".", ".."):
        # Not a segment: the url then names another route.
        die(f"invalid alias {alias!r}: name a port alias from 'mcu ports'", 1)
    # Quoted: `board?x` or `board#1` otherwise named `board`.
    return urllib.parse.quote(alias, safe="")


@app.command()
def detach(
    ctx: typer.Context,
    alias: str = typer.Argument(..., help="Port alias from 'mcu ports'."),
) -> None:
    """Detach a serial port."""
    s = settings_of(ctx)
    res = Client(s).delete(f"/ports/{_alias_path(alias)}")
    if s.json_out:
        out_json(res)
    else:
        print(f"detached {alias}")


# -- cmd / send / mark ----------------------------------------------------------------

# Widest millisecond timeout a command may ask for, mirroring server.MAX_TIMEOUT_MS. The
# value is duplicated rather than imported so the CLI does not pull the daemon's stack in.
MAX_TIMEOUT_MS = 300_000


def timeout_ms_option(value: int | None, lo: int = 1) -> int | None:
    """Click callback bounding a millisecond timeout, refusing it as bad usage.

    Unbounded, the value went into `timeout / 1000 + 5` and reached httpx as an
    OverflowError traceback with no exit code - `finite_option` guards the two float
    timeouts for the same reason and these three were left open.

    lo is 1 for /cmd and /wait, which the daemon declares gt=0; only `assert` takes 0,
    where it means "judge what is already captured". Click gets the two one-argument
    wrappers below, not this: a second parameter makes it pass (ctx, param, value).
    """
    if value is not None and not lo <= value <= MAX_TIMEOUT_MS:
        raise typer.BadParameter(f"expected {lo} to {MAX_TIMEOUT_MS} ms, got {value}")
    return value


def live_timeout_option(value: int | None) -> int | None:
    """`cmd`/`wait --timeout`: the daemon declares it gt=0."""
    return timeout_ms_option(value, lo=1)


def retrospective_timeout_option(value: int | None) -> int | None:
    """`assert --timeout`: 0 is legal and means a retrospective judgement."""
    return timeout_ms_option(value, lo=0)


RETRY_OPTION = typer.Option(
    0, "--retry-ms", min=0,
    help="Keep retrying an `ERR 6 busy` answer until this much time has passed "
         "(each attempt still waits for its own response).",
)


@app.command()
def cmd(
    ctx: typer.Context,
    text: str = typer.Argument(..., help='Command without ">" and seq, e.g. "i2c rd 48 2"'),
    timeout: int = typer.Option(
        1000, "--timeout", help="Response timeout in ms.", callback=live_timeout_option
    ),
    retry_ms: int = RETRY_OPTION,
    eol: str | None = EOL_OPTION,
) -> None:
    """Send a monitor command and print its response."""
    _run_cmd(ctx, text, timeout, retry_ms, eol)


# A line or marker may start with '-' (`mcu mark "-pwm duty 50"`): unknown options reach the
# command as its text rather than as a usage error.
_TEXT_ARG = {"ignore_unknown_options": True}


@app.command(context_settings=_TEXT_ARG)
def send(
    ctx: typer.Context,
    text: str = typer.Argument(..., help="The line to write, without its line ending."),
    eol: str | None = EOL_OPTION,
) -> None:
    """Write one raw line (no response wait). A monitor ignores it: use `cmd` for those."""
    if text == "-":
        die("error: send does not read stdin; give the line itself", 1)
    s = settings_of(ctx)
    client = Client(s)
    res = client.post("/send", {"port": s.port, "line": text, "eol": eol})
    _warn_unrecorded(res)
    if s.json_out:
        out_json(res)
    else:
        print("ok")


def _warn_unrecorded(res: dict[str, Any]) -> None:
    """Say that a line went out though the capture has no row of it (SPEC 3.4 `not_recorded`).
    Always to stderr, so --json stdout stays one document."""
    if isinstance(res.get("not_recorded"), str):
        err(f"warning: sent to the board, but not recorded: {one_line(res['not_recorded'])}")


# A break is bounded by the daemon at 1..2000 ms; bounded here too, so an out-of-range
# value is bad usage rather than a 422 from a request that need not have been sent.
BREAK_MS_OPTION = typer.Option(
    250, "--ms", min=1, max=2000, help="How long to hold the line in break, in ms."
)


@app.command(name="break")
def break_(ctx: typer.Context, ms: int = BREAK_MS_OPTION) -> None:
    """Send a serial break: hold the TX line low, the way a terminal's Ctrl-Break does."""
    s = settings_of(ctx)
    res = Client(s).post("/break", {"port": s.port, "ms": ms})
    if s.json_out:
        out_json(res)
    else:
        print(f"break {ms} ms")


@app.command()
def sysrq(
    ctx: typer.Context,
    char: str = typer.Argument(..., help="One SysRq key: b reboot, t tasks, w blocked tasks."),
    ms: int = BREAK_MS_OPTION,
) -> None:
    """Linux magic SysRq over a serial console: a break, then one character.

    The target's kernel must have SysRq enabled (`kernel.sysrq`) and its console on this
    UART; without both, the break and the character are simply ignored.
    """
    if len(char) != 1:
        # One character, because the break is the SysRq *modifier*: a second character
        # would arrive as ordinary console input, so "reboot" would type "eboot".
        die(f"sysrq takes exactly one character, got {char!r}", 1)
    if not (char.isascii() and char.isprintable()):
        # One byte, unterminated, is the whole point of SysRq; anything the wire cannot
        # carry as a single visible character is a usage error, refused before the break
        # (a break alone arms SysRq on the target).
        die(f"sysrq takes a printable ASCII character, got {char!r}", 1)
    s = settings_of(ctx)
    client = Client(s)
    client.post("/break", {"port": s.port, "ms": ms})
    _warn_unrecorded(client.post("/send", {"port": s.port, "line": char, "eol": "none"}))
    if s.json_out:
        out_json({"ok": True, "char": char, "ms": ms})
    else:
        print(f"sysrq {char} (break {ms} ms)")


@app.command(context_settings=_TEXT_ARG)
def mark(
    ctx: typer.Context, text: str = typer.Argument(..., help="The annotation."),
) -> None:
    """Insert a marker annotation."""
    s = settings_of(ctx)
    res = Client(s).post("/marker", {"port": s.port, "text": text})
    if s.json_out:
        out_json(res)
    else:
        print(f"marker {res['line_id']}")


# -- lines / tail / wait / log --------------------------------------------------------


LINES_PAGE = 1000   # the /lines cap (SPEC 3.4); the CLI pages past it
DEF_LOOKBACK = 20000   # rows before a window's end searched for its !pd definitions


def _lines_params(
    s: Settings, chan: str | list[str] | None, match: str | None, limit: int, since_id: int | None,
    session: str | None = None, since_ts: float | None = None, id_to: int | None = None,
    until_ts: float | None = None, data: bool = True,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if not data:
        params["data"] = "0"
    if s.port:
        params["port"] = s.port
    # A list goes out as one chan= per entry; an empty one (an unset shell variable) is none.
    chans = [c for c in ([chan] if isinstance(chan, str) else chan or []) if c]
    if chans:
        params["chan"] = chans
    if match:
        params["match"] = match
    if since_id is not None:
        params["since_id"] = since_id
    if session is not None:
        params["session"] = session
    if since_ts is not None:
        params["since_ts"] = since_ts
    if until_ts is not None:
        params["until_ts"] = until_ts
    if id_to is not None:
        params["id_to"] = id_to
    return params


# The daemon's per-query regex budget (store.MATCH_BUDGET_S), duplicated like MAX_TIMEOUT_MS.
# A request carrying `match` waits past it, so the daemon's own answer (the rows, or its
# budget refusal) arrives instead of a client timeout that reads as something else.
MATCH_BUDGET_S = 30.0
READ_TIMEOUT_S = 30.0


def _get_rows(s: Settings, path: str, params: dict[str, Any]) -> Any:
    """GET a row endpoint, allowing a `match` scan the daemon's whole budget."""
    extra = MATCH_BUDGET_S if params.get("match") else 0.0
    return Client(s).get(path, params=params, timeout=READ_TIMEOUT_S + extra)


def _fetch_lines(s: Settings, params: dict[str, Any], limit: int) -> dict[str, Any]:
    """GET /lines for the newest `limit` rows, paging past the endpoint's 1000-row cap."""
    return _fetch_newest(s, "/lines", "lines", "id", params, limit)


def _fetch_after(s: Settings, params: dict[str, Any], limit: int) -> dict[str, Any]:
    """The `limit` rows just above `params["since_id"]`, walked upwards (`--since-id`).

    Returned newest first like _fetch_lines. `truncated` means more rows follow the newest
    one returned: call again from its id, and nothing between two calls is skipped.
    """
    rows: list[dict[str, Any]] = []
    params = _pin_ceiling(s, {**params, "order": "asc"})
    truncated = False
    while True:
        params["limit"] = min(LINES_PAGE, limit - len(rows))
        body = _get_rows(s, "/lines", params)
        page = _list_field(body, "lines")
        rows.extend(page)
        truncated = bool(body.get("truncated"))
        last = _highest_id(page)
        if not truncated or len(rows) >= limit or last is None:
            break
        params["since_id"] = last
    return {"lines": rows[::-1], "truncated": truncated}


def _fetch_context(s: Settings, params: dict[str, Any], limit: int) -> dict[str, Any]:
    """The `limit` newest matches (the next ones above `since_id`) with the rows around them,
    newest first: one page, since a second would not know the first one's groups."""
    asc = "since_id" in params
    body = _get_rows(s, "/lines", {**params, "limit": limit, "order": "asc" if asc else "desc"})
    rows = _list_field(body, "lines")
    return {"lines": rows[::-1] if asc else rows, "truncated": bool(body.get("truncated"))}


def _highest_id(page: list[dict[str, Any]]) -> int | None:
    """The highest integer `id` on an ascending page, None when no row carries one.

    Not the last row's: one malformed row there ended a walk as if the window were
    complete (as api.js `oldestId` reads it).
    """
    ids = [r["id"] for r in page
           if isinstance(r.get("id"), int) and not isinstance(r["id"], bool)]
    return max(ids) if ids else None


def _newest_id(page: list[Any], id_key: str) -> int:
    """The id of a newest-first page's first row, or 0 when it has none."""
    head = page[0] if page else None
    value = head.get(id_key) if isinstance(head, dict) else None
    return value if isinstance(value, int) else 0


def _fetch_newest(
    s: Settings, path: str, key: str, id_key: str, params: dict[str, Any], limit: int,
) -> dict[str, Any]:
    """The newest `limit` rows of `path` (/lines or /can/frames), past its 1000-row cap.

    Pages walk `id_to` downwards, so every filter applies unchanged to each page. The
    result has the endpoint's shape (`key` newest first, `truncated`), with `truncated`
    meaning rows exist beyond the `limit` asked for, not beyond one page. `next_since_id` is
    the first page's (None from /lines, which has none): what a follow resumes from.
    """
    rows: list[dict[str, Any]] = []
    params = dict(params)
    mark: Any = None
    while True:
        # Always at least one request: `limit=0` is the "no backfill" probe, and its
        # `truncated` flag is the whole answer (SPEC 4).
        params["limit"] = min(LINES_PAGE, limit - len(rows))
        body = _get_rows(s, path, params)
        page = _list_field(body, key)
        mark = body.get("next_since_id") if mark is None else mark
        truncated = bool(body.get("truncated"))
        if "id_to" in params and _newest_id(page, id_key) > params["id_to"]:
            break   # a daemon ignoring `id_to` answers the same page again, for ever
        rows.extend(page)
        if not truncated or not page or len(rows) >= limit:
            break
        oldest = page[-1].get(id_key) if isinstance(page[-1], dict) else None
        if not isinstance(oldest, int) or oldest <= 1:
            break
        params["id_to"] = oldest - 1
    return {key: rows, "truncated": truncated, "next_since_id": mark}


def _pin_ceiling(s: Settings, params: dict[str, Any]) -> dict[str, Any]:
    """`params` with `id_to` pinned at the daemon's id ceiling for `until_ts`, if one is set.

    The ceiling is the newest row at or below `until_ts`, asked once with no other filter;
    `until_ts` still rides on every page, and the daemon then skips its ceiling walk, the
    length of the window, on each page of an ascending walk.
    """
    if params.get("until_ts") is None:
        return params
    top = _list_field(Client(s).get("/lines", params={
        "until_ts": params["until_ts"], "order": "desc", "limit": 1,
    }), "lines")
    ceiling = top[0].get("id") if top and isinstance(top[0], dict) else None
    if not isinstance(ceiling, int):
        # Nothing at or below until_ts. 0 still sends the page, so the daemon's own
        # refusals (an unknown session, a bad match) are answered.
        ceiling = 0
    return {**params, "id_to": min(params.get("id_to", ceiling), ceiling)}


def _window_ends(s: Settings, params: dict[str, Any]) -> list[Any]:
    """The first and last line of the window of `params`, whatever its filters keep: what the
    daemon judges the date on a text export by (server._spans_days)."""
    window = {k: v for k, v in params.items() if k not in ("match", "chan", "data")}
    ends: list[Any] = []
    for order in ("asc", "desc"):
        ends += _list_field(
            _get_rows(s, "/lines", {**window, "order": order, "limit": 1}), "lines")
    return ends


def _spans_days(rows: list[Any]) -> bool:
    """Whether the first and last of `rows` fall on different local dates."""
    stamps = [r.get("ts") for r in rows if isinstance(r, dict)]
    stamps = [ts for ts in stamps if isinstance(ts, (int, float))]
    return len(stamps) > 1 and not same_day(stamps[0], stamps[-1])


def _iter_pages_asc(s: Settings, params: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
    """Pages of matching rows, oldest first, until the window is exhausted (exports)."""
    params = _pin_ceiling(s, {**params, "order": "asc", "limit": LINES_PAGE})
    while True:
        body = _get_rows(s, "/lines", params)
        page = _list_field(body, "lines")
        yield page
        if not body.get("truncated"):
            return
        last = _highest_id(page)
        if last is None:
            die_daemon(f"unexpected response from daemon: a truncated page after id "
                       f"{params.get('since_id', 0)} carries no row id to continue from")
        params["since_id"] = last


def _daemon_now(client: Client) -> float:
    """Now on the daemon's clock, which stamps the rows (SPEC 3.4): this machine's can differ."""
    status = client.get("/status")
    now = status.get("now") if isinstance(status, dict) else None
    if not isinstance(now, (int, float)) or isinstance(now, bool):
        die_daemon("unexpected response from daemon: /status 'now' is not a number")
    return now


def _absolute_window(
    s: Settings, since_ts: float | None, until_ts: float | None, last_ms: int | None,
    session: str | None,
) -> tuple[float | None, float | None]:
    """`--last-ms` as a fixed `since_ts` floor and `until_ts` ceiling, taken once before paging.

    The daemon evaluates `last_ms` against its clock per request, so a paged query would
    slide its old edge forward by however long the earlier pages took, and drop rows
    there while reporting the export complete.

    Counted back from where the daemon anchors `last_ms` (SPEC 3.4): the newest line of an
    ended `--session`, else now on the daemon's clock (`/status` `now`), which stamps the
    rows. A session this lookup cannot find counts from now, and the query itself then
    answers for it. The ceiling is the daemon's: the anchor plus WINDOW_TS_SLACK_S, so rows
    stamped ahead of it (a clock stepped back since) stay out as they do for `mcu assert`.
    """
    if last_ms is None:
        return since_ts, until_ts
    anchor = None
    if session:
        client = Client(s)
        row = next(iter(
            _list_field(client.get("/sessions", params={"name": session}), "sessions")
        ), None)
        if row is not None and isinstance(row.get("end_id"), int):
            newest = _list_field(
                client.get("/lines", params={"id_to": row["end_id"], "limit": 1}), "lines"
            )
            if newest and isinstance(newest[0], dict):
                anchor = newest[0].get("ts")
    if not isinstance(anchor, (int, float)) or isinstance(anchor, bool):
        anchor = _daemon_now(Client(s))
    cut = anchor - last_ms / 1000
    # One float below: `since_ts` is strict and the daemon's `last_ms` floor inclusive, so
    # `--last-ms 0` keeps the anchor row as the daemon does.
    cut = math.nextafter(cut, -math.inf)
    ceil = anchor + WINDOW_TS_SLACK_S
    lo = cut if since_ts is None else max(since_ts, cut)
    hi = ceil if until_ts is None else min(until_ts, ceil)
    # A --from past the ceiling (or a --to before the floor) is an empty intersection, not
    # an inverted window: `since_ts` is strict, so hi == lo selects nothing.
    return lo, max(hi, lo)

# The daemon's `last_ms` ceiling slack (store.WINDOW_TS_SLACK_S), duplicated like MAX_TIMEOUT_MS.
WINDOW_TS_SLACK_S = 10.0
# Widest `--last-ms`, mirroring server.MAX_MS; duplicated like MAX_TIMEOUT_MS. Bounded here
# because `--last-ms` becomes a `since_ts` before the daemon's own bound can see it.
MAX_WINDOW_MS = 10**15
LAST_MS_OPTION = typer.Option(
    None, "--last-ms", min=0, max=MAX_WINDOW_MS, help="Only the last N ms of the capture."
)


def _clock_bounds(
    from_: str | None, to: str | None,
) -> tuple[float | None, float | None]:
    """--from as `since_ts` and --to as `until_ts`, both applied by the daemon itself."""
    since_ts = parse_clock(from_) if from_ is not None else None
    until_ts = parse_clock(to) if to is not None else None
    if to is not None and re.search(r"\.[0-9]{3}$", to):
        # Rows print their time cut to the millisecond, so a time copied from one means the
        # whole of that millisecond: as an exact bound it left out the very row it names.
        until_ts = math.nextafter(until_ts + 0.001, -math.inf)
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        # Refused here as well as in the daemon: silent emptiness reads as "nothing
        # happened", and backwards bounds are a mistake (an overnight window needs the
        # date form, since bare clocks are today's).
        raise typer.BadParameter(f"--from {from_} is after --to {to}", param_hint="--to")
    return since_ts, until_ts


def _make_decoder(
    s: Settings, decode: bool, changes: bool, names: str | None, id_to: int,
    bands: dict[str, float] | None = None,
) -> LineDecoder | None:
    """A primed LineDecoder for --decode, or None when decoding is off.

    Primed with the newest definition per port and sid as of `id_to` (the window's first
    row), so a run recorded before a reflash decodes against the firmware that produced it,
    and a window shorter than the 5 s !pd rebroadcast still decodes at all. Anything
    redeclared inside the window is learned as it streams past, which is why rows must be fed
    oldest first. No session bound: a definition declared just before a session started
    describes its samples, as on /plot/export (SPEC 9.2).
    """
    if not (decode or changes or names):
        return None
    wanted = [n for n in names.split(",") if n] if names else None
    dec = LineDecoder(names=wanted, changes=changes, bands=bands)
    _prime(s, dec, id_to)
    return dec


def _newest_line_id(s: Settings) -> int:
    newest = _list_field(Client(s).get("/lines", params={"limit": 1}), "lines")
    return _newest_id(newest, "id")


def _prime(s: Settings, dec: LineDecoder, id_to: int) -> None:
    """Teach `dec` the newest definition per port and sid as of `id_to`."""
    # Bounded the way the daemon bounds its own priming (serial_link.PLOT_DEF_LOOKBACK):
    # an unbounded `match` walks every event row back to id 1 on a capture with no plot
    # streams, against the store's regex budget. Every !pd in that lookback, not a newest-N:
    # with many boards one board's rebroadcasts crowded another's definition out of the cap.
    since_id = max(0, id_to - DEF_LOOKBACK)
    params = _lines_params(s, "event", "^!pd ", LINES_PAGE, since_id, id_to=id_to)
    rows = [r for page in _iter_pages_asc(s, params) for r in page if isinstance(r, dict)]
    for r in reversed(rows):   # newest first: prime keeps the first seen per port and sid
        dec.prime([r["raw"]], r.get("port"))


def _decode_pages(
    s: Settings, pages: Iterable[list[dict[str, Any]]], decode: bool, changes: bool,
    names: str | None, session: str | None, filtered: bool = False,
    baseline: LineDecoder | None = None, warn_names: bool = True,
    bands: dict[str, float] | None = None, data: bool = True,
) -> Iterator[dict[str, Any]]:
    """Rows from chronological `pages`, decoded (or as they are when decoding is off).

    Definitions are primed as of the window's *first* row and every `!pd` inside the
    window is learned as it streams past, so a stream redefined mid-window (same wire
    width, new names) decodes each half with its own definition. `filtered` means a
    `--match`/`--chan` kept those `!pd` rows out of the pages, so each page's id range
    is asked for them separately. `baseline` shares its --changes state with this decoder.
    Once the pages are exhausted, a --names entry no sample carried is warned about on
    stderr (`warn_names`; not before a live follow, whose rows are still to come), and so
    is a --deadband name no numeric field answered to. `data` False drops the plot and CAN
    lines no decoded text stands for (--no-data).
    """
    dec: LineDecoder | None = None
    primed = False
    seen_to: int | None = None   # the last row id of the pages before this one
    for page in pages:
        rows = [r for r in page if isinstance(r, dict)]
        ids = [r["id"] for r in rows if isinstance(r.get("id"), int)]
        if not primed and ids:
            dec = _make_decoder(s, decode, changes, names, id_to=ids[0], bands=bands)
            if dec is not None and baseline is not None:
                dec.share_changes(baseline)
            primed = True
        if dec is None:
            yield from (r for r in rows if data or not is_data_row(r))
            continue
        defs: list[dict[str, Any]] = []
        if filtered and ids:
            # From the page before, not from this page's first row: a definition between the
            # two is on neither page.
            since_id = ids[0] - 1 if seen_to is None else seen_to
            params = _lines_params(
                s, "event", "^!pd ", LINES_PAGE, since_id, session, id_to=ids[-1]
            )
            defs = [d for pg in _iter_pages_asc(s, params) for d in pg]
        seen_to = ids[-1] if ids else seen_to
        di = 0
        for row in rows:
            rid = row.get("id")
            while di < len(defs) and isinstance(rid, int) and defs[di]["id"] < rid:
                dec.decode(defs[di]["raw"], defs[di].get("port"))   # learn only, not a row
                di += 1
            out = _decoded_row(dec, row, data)
            if out is not None:
                yield out
    if not warn_names:
        return
    unused = dec.unused_bands() if dec is not None else list(bands or ())
    if unused:
        err(f"warning: --deadband {','.join(unused)}: no numeric field of "
            f"{'that name' if len(unused) == 1 else 'those names'} was rendered in the window")
    if dec is not None:
        missing = dec.unmatched_names()
    else:   # an empty window built no decoder, and no sample carried any name
        missing = list(dict.fromkeys(n for n in (names or "").split(",") if n))
    if missing:
        err(f"warning: --names {','.join(missing)}: no sample in the window carries "
            f"{'that field' if len(missing) == 1 else 'those fields'}")


def _decoded_row(
    dec: LineDecoder | None, row: dict[str, Any], data: bool = True
) -> dict[str, Any] | None:
    """`row` with its raw text decoded (in `raw`, and `decoded` for --json); None to drop.

    `data` False (--no-data) drops a plot or CAN line, unless --names picked fields from it.
    """
    if dec is None:
        return row if data or not is_data_row(row) else None
    text = dec.decode(row["raw"], row.get("port"))
    if text is None:
        return None
    if not data and is_data_row(row) and (dec.names is None or text == row["raw"]):
        return None
    return {**row, "raw": text, "decoded": text}


def _port_column(s: Settings, rows: Iterable[Any] = ()) -> bool:
    """Whether text rows carry a `[port]` column: they can come from more than one board.

    Judged on the ports attached plus the ports with stored rows (and any port among
    `rows`), the daemon's own rule for its text export, for a finished result as for a
    stream: judged on a result's own rows, a hit from one of two boards came untagged.
    """
    if s.port or s.json_out:
        return False
    # Port "" is the daemon's own rows (SPEC 3.5), not a board.
    seen = {r.get("port") for r in rows if isinstance(r, dict) and isinstance(r.get("port"), str)}
    return len((_stream_boards(s) | seen) - {""}) > 1


def _stream_boards(s: Settings) -> set[str]:
    """The boards a stream's rows can come from: the ports attached plus the ports with
    stored rows."""
    body = Client(s).probe("GET", "/ports")
    body = body if isinstance(body, dict) else {}
    ports, stored = body.get("ports"), body.get("stored")
    # One board detached with history plus another attached is two boards, so the union.
    names = [p.get("alias") for p in ports if isinstance(p, dict)] \
        if isinstance(ports, list) else []
    if isinstance(stored, list):
        names += stored
    return {n for n in names if isinstance(n, str)} - {""}


SESSION_OPTION = session_option()
_CHANNELS = "debug, event, cmd, resp, sys or marker"
CHAN_OPTION = typer.Option(
    [], "--chan", help=f"Only this channel: {_CHANNELS}. Repeatable."
)
JUDGED_CHAN_OPTION = typer.Option(
    None, "--chan",
    help=f"Judge only this channel: {_CHANNELS} (default: whatever the board sent).",
)
# wait and assert: where to start looking, instead of at the call.
SINCE_ID_OPTION = typer.Option(
    None, "--since-id",
    help="Start after this line id: judge the lines stored since, then go on live. "
         "`mcu mark` prints an id to use.",
)
MATCH_OPTION = typer.Option(
    None, "--match", help="Only lines matching this regex, applied to the line as captured, "
                          "not to --decode text.",
)


def joined(values: list[str]) -> str | None:
    """A repeatable comma-separated option as the one list it spells, None when empty."""
    return ",".join(v for v in values if v) or None


def note_no_match(match: str | None, decoding: bool) -> None:
    """Say why a decoded query whose --match found no row may have found none (SPEC 4)."""
    if match and decoding:
        err(f"note: no line matched {match!r}; --match reads the line as captured "
            "(!ps ...), not the text --decode shows")


DECODE_OPTION = typer.Option(
    False, "--decode", help="Render !ps/!p samples as named fields (enums, bit lanes, units)."
)
CHANGES_OPTION = typer.Option(
    False, "--changes", help="With --decode: print a sample only when a rendered field changed."
)
NAMES_OPTION = typer.Option(
    [], "--names",
    help="With --decode: comma-separated field or lane names to render. Repeatable.",
)
DEADBAND_OPTION = typer.Option(
    [], "--deadband", metavar="NAME=V,...",
    help="With --changes: treat a numeric move of V or less as unchanged. Repeatable.",
)
NO_DATA_OPTION = typer.Option(
    False, "--no-data",
    help="Leave out plot and CAN data lines (!p, !pd, !ps, !can). With --names, samples "
         "carrying a named field stay.",
)


def deadbands(specs: list[str], changes: bool) -> dict[str, float]:
    """--deadband as {field: band}, refused in the words /plot/export uses."""
    bands: dict[str, float] = {}
    for item in (joined(specs) or "").split(","):
        if not item:
            continue
        name, sep, value = item.partition("=")
        if not sep or not name:
            die(f"error: deadband needs name=value: {item}", 1)
        if name in bands:
            die(f"error: deadband names {name} twice", 1)
        band = p.parse_plot_value(value)   # the wire's value grammar, as the daemon reads it
        if band is None:
            die(f"error: deadband value is not a number: {item}", 1)
        if band < 0:
            die(f"error: deadband for {name} must be >= 0", 1)
        bands[name] = band
    if bands and not changes:
        die("error: deadband requires changes", 1)
    return bands


FROM_OPTION = typer.Option(
    None, "--from", help="Wall-clock lower bound, HH:MM[:SS[.mmm]] today or ISO date-time.",
)
TO_OPTION = typer.Option(None, "--to", help="Wall-clock upper bound, same forms as --from.")


def _daemon_data(no_data: bool, names: str | None) -> bool:
    """Whether to ask the daemon for data rows: not under --no-data, unless --names needs
    the samples to pick its fields from. The rest are then dropped here."""
    return not no_data or names is not None


def _check_context(context: int, match: str | None, limit: int, filtered: bool) -> None:
    """Refuse a `lines -C` the daemon would, or that would hide rows of the context."""
    if not match:
        die("error: -C/--context needs --match", 1)
    if filtered:
        die("error: -C/--context shows every line around a match; drop --changes and --names", 1)
    if limit > LINES_PAGE or p.context_refusal(context, limit, has_match=True) is not None:
        most = min(LINES_PAGE, p.CONTEXT_ROWS_MAX // (2 * context + 1))
        die(f"error: -C {context} allows a --limit of at most {most} matches", 1)


def _print_groups(rows: list[dict[str, Any]], show_port: bool) -> None:
    """Rows of a `lines -C` answer: `>` marks a match, and `--` parts groups that do not
    touch, as grep prints them."""
    group = None
    for row in rows:
        if group is not None and row.get("group") != group:
            print("--")
        group = row.get("group")
        print(f"{'>' if row.get('match') else ' '} {fmt_line(row, show_port)}")


def order_option(value: str | None) -> str | None:
    if value is not None and value not in ("asc", "desc"):
        raise typer.BadParameter(f"expected asc or desc, got {value!r}", param_hint="--order")
    return value


@app.command()
def lines(
    ctx: typer.Context,
    last_ms: int | None = LAST_MS_OPTION,
    from_: str | None = FROM_OPTION,
    to: str | None = TO_OPTION,
    chan: list[str] = CHAN_OPTION,
    match: str | None = MATCH_OPTION,
    limit: int = typer.Option(
        100, "-n", "--limit", min=0, help="Rows to return (raw rows, before --changes/--names)."
    ),
    since_id: int | None = typer.Option(
        None, "--since-id",
        help="The next --limit rows above this id, oldest first from the daemon; a "
             "truncated answer means call again from the newest id returned.",
    ),
    session: str | None = SESSION_OPTION,
    decode: bool = DECODE_OPTION,
    changes: bool = CHANGES_OPTION,
    names: list[str] = NAMES_OPTION,
    deadband: list[str] = DEADBAND_OPTION,
    no_data: bool = NO_DATA_OPTION,
    context: int = typer.Option(
        0, "-C", "--context", min=0, max=p.CONTEXT_MAX,
        help="With --match: also show N lines before and after each match. The other filters "
             "choose those lines too; --limit then counts matches.",
    ),
    order: str | None = typer.Option(
        None, "--order", callback=order_option, metavar="asc|desc",
        help="Row order: asc is oldest first, desc newest first "
             "(default: asc for text, desc for --json).",
    ),
) -> None:
    """Query the capture. Text is oldest first; --json newest first."""
    s = settings_of(ctx)
    wanted = joined(names)
    bands = deadbands(deadband, changes)
    if context:
        _check_context(context, match, limit, changes or wanted is not None)
    since_ts, until_ts = _clock_bounds(from_, to)
    since_ts, until_ts = _absolute_window(s, since_ts, until_ts, last_ms, session)
    params = _lines_params(
        s, chan, match, limit, since_id, session, since_ts, until_ts=until_ts,
        data=_daemon_data(no_data, wanted),
    )
    fetch = _fetch_lines if since_id is None else _fetch_after
    if context:
        fetch, params["context"] = _fetch_context, context
    body = fetch(s, params, limit)
    rows = list(_decode_pages(
        s, [body["lines"][::-1]], decode, changes, wanted, session, bool(match or chan or no_data),
        bands=bands, data=not no_data,
    ))   # oldest first
    if limit and not body["lines"]:      # 0 asks for no rows
        note_no_match(match, bool(decode or changes or wanted))
    if s.json_out:
        newest_first = rows if order == "asc" else rows[::-1]   # the API's order by default
        out_json({"lines": newest_first, "truncated": body["truncated"]})
        return
    show_port = bool(rows) and _port_column(s, body["lines"])   # no rows, no question
    shown = rows[::-1] if order == "desc" else rows
    unit = "matches" if context else "rows"
    if context:
        _print_groups(shown, show_port)
        # The matches --limit counted, newest first: one past them is only in view as context.
        hits = [r for r in body["lines"] if r.get("match")]
        body = {**body, "lines": hits[:limit] if since_id is None else hits[-limit:]}
    else:
        for row in shown:
            print(fmt_line(row, show_port))
    if since_id is None:
        note_truncated(body, limit, unit=unit)
    else:
        newest = body["lines"][0].get("id") if body["lines"] else since_id
        note_truncated(body, limit, fallback=f"call again with --since-id {newest}",
                       beyond="newer", unit=unit)


@app.command()
def tail(
    ctx: typer.Context,
    n: int = typer.Option(20, "-n", min=0, help="Number of recent lines to show first."),
    follow: bool = typer.Option(False, "-f", "--follow", help="Follow live via WebSocket."),
    chan: list[str] = CHAN_OPTION,
    match: str | None = MATCH_OPTION,
    decode: bool = DECODE_OPTION,
    changes: bool = CHANGES_OPTION,
    names: list[str] = NAMES_OPTION,
    deadband: list[str] = DEADBAND_OPTION,
    no_data: bool = NO_DATA_OPTION,
) -> None:
    """Show recent lines, optionally following live."""
    s = settings_of(ctx)
    chan = [c for c in chan if c]   # as _lines_params: the follow and its notes read it too
    wanted = joined(names)
    bands = deadbands(deadband, changes)
    dec = None
    if decode or changes or wanted:
        dec = LineDecoder(names=wanted.split(",") if wanted else None, changes=changes,
                          bands=bands)
    if not follow:
        _tail_snapshot(s, chan, match, n, dec, final=True, no_data=no_data, wanted=wanted)
        return
    # A stream: judged on the ports attached or stored, and again on each row's port, since a
    # board attached during the follow makes its rows ambiguous from then on.
    boards = None if s.port or s.json_out else _stream_boards(s)
    # Subscribe *first*, then take the snapshot. The other order silently lost every line
    # that landed between the GET /lines answer and the /ws subscription: the follow only
    # ever saw what arrived after it connected. With the socket already open those lines
    # are staged in memory while the snapshot prints, then replayed after it and deduped
    # by row id - the order the web UI's backfill uses, for the same reason.
    def backfill() -> int:
        # The newest row, not the newest one shown: a filter hides the definitions after it.
        top = _newest_line_id(s) if dec is not None else 0
        watermark = _tail_snapshot(
            s, chan, match, n, dec, bool(boards and len(boards) > 1),
            no_data=no_data, wanted=wanted,
        )
        if dec is not None:
            # As of where the follow takes over: primed before the socket opened, a
            # definition stored in between was known to neither.
            _prime(s, dec, max(top, watermark))
        return watermark

    _follow_ws(s, chan, match, dec=dec, boards=boards, data=not no_data, backfill=backfill)


def _tail_snapshot(
    s: Settings, chan: list[str], match: str | None, n: int, dec: LineDecoder | None = None,
    show_port: bool | None = None, final: bool = False, no_data: bool = False,
    wanted: str | None = None,
) -> int:
    """Print the recent-lines snapshot, oldest first. Returns the newest id printed.

    That id is the follow's dedupe watermark; 0 when the snapshot was empty (or carried
    no ids), which lets the follow replay everything it staged. `show_port` None judges
    the port column here. `final`: no follow comes after, so --names can be judged.
    """
    params = _lines_params(s, chan, match, n, None, data=_daemon_data(no_data, wanted))
    body = _fetch_lines(s, params, n)
    if show_port is None:
        show_port = bool(body["lines"]) and _port_column(s, body["lines"])
    watermark = 0
    for row in body["lines"]:
        rid = row.get("id") if isinstance(row, dict) else None
        if isinstance(rid, int) and rid > watermark:
            watermark = rid
    rows: Iterable[dict[str, Any]] = body["lines"][::-1]   # oldest first for reading
    if dec is not None:
        # `dec` says decoding is on and how; the snapshot primes as of its own window,
        # and the follow keeps `dec` itself live from the watermark on.
        rows = _decode_pages(
            s, [list(rows)], True, dec.changes, dec.names, None,
            bool(chan or match or no_data),
            baseline=dec, warn_names=final, bands=dec.bands, data=not no_data,
        )
    for row in rows:
        # emit_stream, not out_json: that swallows a closed pipe, and `--json tail -f | head -1`
        # then followed into devnull for ever.
        emit_stream(json.dumps(row) if s.json_out else fmt_line(row, show_port))
    if n and not body["lines"]:
        note_no_match(match, dec is not None)
    # --json only: a program reading the JSONL cannot tell a cut from the end, while a
    # person who asked for the last N was not shown less than that. Not for `-n 0`, the
    # follow-only form, where older rows exist by definition.
    if n and s.json_out:
        note_truncated(body, n, opt="-n")
    return watermark


# Ceiling on one client-side `--match` search, mirroring store.MATCH_TIMEOUT_S. The value is
# duplicated rather than imported so the CLI does not pull the daemon's SQLite stack in.
FOLLOW_MATCH_TIMEOUT_S = 0.25
MAX_MATCH_LEN = 200   # server.MAX_MATCH_LEN


def _follow_match(pat, raw: str) -> bool:
    """Apply a user `--match` pattern to one row under a timeout.

    The daemon runs every user pattern with `regex` *and* a `timeout=` (store._make_regexp);
    only the engine came across to the client. Adopting `regex` alone gains nothing here,
    because the point of the engine is that its timeout works: `(a|a)+$` against 30 characters
    hangs the follow with no error and no exit code, and Ctrl-C does not land while the match
    is running.
    """
    try:
        if pat.search(raw, timeout=FOLLOW_MATCH_TIMEOUT_S) is not None:
            return True
        plain = without_sgr(raw)   # raw or colour-stripped, the daemon's rule (SPEC 3.4)
        return plain is not None and pat.search(
            plain, timeout=FOLLOW_MATCH_TIMEOUT_S) is not None
    except TimeoutError:
        die(f"--match pattern too slow (over {FOLLOW_MATCH_TIMEOUT_S}s on one line)", 1,
            "bad_regex")
        return False        # unreachable; die() raises


class _DropCounter:
    """Per-episode reporting for a follow loop that skips bad items.

    A follow runs until Ctrl-C, so a message per bad item would bury the stream (and a
    silent skip hides that data was lost). One line when an episode of failures starts,
    one when it ends with the total, both on stderr so `--json` stdout stays parseable
    (SPEC 4).
    """

    def __init__(self, item: str) -> None:
        self.item = item
        self.total = 0
        self.episode = 0   # consecutive failures, so a caller can stop retrying
        self._end: str | None = None

    def bad(self, exc: Exception, first: str | None = None, end: str | None = None) -> None:
        """Count one failure. `first` replaces the episode's opening line and `end`, with
        `{n}` for the count, its closing one."""
        self.total += 1
        self.episode += 1
        if self.episode == 1:
            self._end = end
            err(first or f"warning: skipping bad {self.item}: {exc}")

    def ok(self) -> None:
        if self.episode > 1:
            err((self._end or f"warning: skipped {{n}} {self.item}s").format(n=self.episode))
        self.episode = 0


def _new_rows(rows: list[Any], watermark: int) -> list[Any]:
    """The rows of one staged frame that the snapshot has not already printed.

    A follow subscribes before it fetches its snapshot, so the frames staged during the
    fetch overlap it. A row is a duplicate only when it carries an id at or below the
    newest id printed. Control objects ({"gap": n}, {"capture": ...}) and rows that lost
    their id have no id to compare and are always kept, so the follow loop still reports
    or charges them exactly as it does live. Arrival order is capture order and stands.
    """
    if watermark <= 0:
        return rows
    return [
        row for row in rows
        if not (
            isinstance(row, dict)
            and isinstance(row.get("id"), int)
            and not isinstance(row.get("id"), bool)
            and row["id"] <= watermark
        )
    ]


async def _stage_backfill(ws: Any, backfill: Callable[[], int]) -> tuple[int, list, Any]:
    """Run the snapshot with the socket already open, staging whatever arrives.

    Returns `(watermark, staged payloads, a recv already in flight)`. The recv is handed
    back rather than cancelled so no frame is dropped on the way into the live loop; the
    caller awaits it as its first payload. Frames are drained into memory rather than
    left in the socket, because the websockets receive queue is small and applying TCP
    backpressure to the daemon during the snapshot is what makes it shed lines instead.

    A receive that fails mid-snapshot (the daemon went away) does not cancel the
    snapshot: it is awaited so its rows still print, and the failed recv comes back as
    the pending one, so the close surfaces through the loop's own handlers.
    """
    import asyncio

    task = asyncio.create_task(asyncio.to_thread(backfill))
    staged: list = []
    recv = asyncio.create_task(ws.recv())
    try:
        while True:
            done, _ = await asyncio.wait({recv, task}, return_when=asyncio.FIRST_COMPLETED)
            if recv in done:
                if recv.exception() is not None:
                    return await task, staged, recv
                staged.append(recv.result())
                recv = asyncio.create_task(ws.recv())
            if task in done:
                return task.result(), staged, recv
    except BaseException:
        # The snapshot raising (the reader closed the pipe mid-print, exit 0 territory)
        # must not orphan the in-flight recv: left unawaited, it resolves with the
        # ConnectionClosed of the socket teardown and asyncio prints a "Task exception
        # was never retrieved" traceback to stderr at loop shutdown - which turned this
        # very exit path into test-visible noise on the CI runners. Consume it here.
        recv.cancel()
        try:
            await recv
        except BaseException:
            pass
        raise


def _accepts_tcp(url: str) -> bool:
    """True if a TCP connection to `url`'s host:port opens within 2 s: tells a daemon that
    accepted and then stalled (exit 1) from one that is not there (3)."""
    import socket

    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)   # as websockets
        with socket.create_connection((parsed.hostname or "127.0.0.1", port), timeout=2.0):
            return True
    except (OSError, ValueError):
        return False


def _die_if_refused(s: Settings) -> None:
    """Exit 1 with the reason a plain GET /status is refused for, if it answers with one."""
    status, body, headers = Client(s).probe_status("GET", "/status")
    if headers:
        check_daemon_version(s.url, headers)
    if status >= 400 and isinstance(body, dict) and body.get("error"):
        die_daemon(f"stream refused by daemon: {body['error']}")


def _follow_ws(
    s: Settings, chan: list[str], match: str | None,
    backfill: Callable[[], int] | None = None, dec: LineDecoder | None = None,
    boards: set[str] | None = None, data: bool = True,
) -> None:
    """Follow /ws. `boards` is the set a `[port]` column is judged on, grown by each row's
    port; None prints no column (`-p`, `--json`). `data` as for _decoded_row."""
    import asyncio

    import regex
    import websockets

    if output_failed():
        raise typer.Exit(1)   # stdout closed at start: nothing could ever be delivered
    try:
        # websockets raises the ValueError of a bad port at connect, where it read as a
        # malformed frame (exit 1); the REST commands answer it as a bad url (exit 3).
        parsed = urllib.parse.urlsplit(s.url)
        parsed.port   # noqa: B018 - evaluated for its ValueError
        if not parsed.hostname:
            raise ValueError("no host")
        if parsed.scheme not in ("http", "https"):
            raise ValueError("not an http:// or https:// url")
    except ValueError as exc:
        die_bad_url(s.url, exc)
    # By the parsed scheme, which is lower case where the url's own need not be.
    ws_url = ("wss" if parsed.scheme == "https" else "ws") + s.url[len(parsed.scheme):] + "/ws"
    if s.port:
        # Quoted, or `-p 'sim&chan=sys'` followed port `sim` with every channel.
        ws_url += f"?port={urllib.parse.quote(s.port, safe='')}"
    # `regex`, not stdlib `re`, so --match means the same thing here as it does in the
    # daemon (which compiles every user pattern with it): `\p{L}` matched the first
    # batch through GET /lines and then killed the follow with a re.error traceback.
    # The daemon's own compile (flags and repeat budget) and length cap, so the follow
    # refuses exactly what `lines --match` does.
    if match and len(match) > MAX_MATCH_LEN:
        die(f"bad --match pattern: too long (max {MAX_MATCH_LEN} chars)", 1, "bad_regex")
    from .store import PatternTooLarge, compile_user_regex

    try:
        pat = compile_user_regex(match) if match else None
    except PatternTooLarge as exc:
        die(f"bad --match pattern: too large: {exc}", 1, "bad_regex")
    except regex.error as exc:
        die(f"bad --match pattern: {exc}", 1, "bad_regex")
    except RecursionError:
        die("bad --match pattern: nested too deeply", 1, "bad_regex")

    headers = s.headers()

    show_port = boards is not None and len(boards) > 1

    async def run() -> None:
        drops = _DropCounter("frame")
        watermark = 0

        def handle(payload: Any) -> None:
            nonlocal show_port
            # A malformed frame or row is charged to that item, never to the follow: one
            # bad frame used to end `mcu tail -f` outright. Only parsing is guarded - a
            # closed connection is not a bad frame, and stays with the outer handlers.
            try:
                # Each frame is an array of rows (SPEC 3.4).
                rows = json.loads(payload)
                if not isinstance(rows, list):
                    raise ValueError("frame is not an array of rows")
            except (json.JSONDecodeError, ValueError) as exc:
                # ValueError as well as its JSONDecodeError subclass, like every sibling
                # guard in cli_client: a binary frame whose bytes are not valid UTF-8
                # raises UnicodeDecodeError, which cleared a JSONDecodeError-only guard.
                drops.bad(exc)
                return
            before = drops.total
            for row in _new_rows(rows, watermark):
                # Control objects, not lines (SPEC 3.4). Recognised by their own key
                # rather than by the absence of "id", so a row that merely lost its id is
                # still charged as malformed. Without this the follow ran row["chan"] on
                # them and charged the KeyError to the drop counter, so a shed-rows notice
                # printed as "skipping bad frame: 'chan'" and hid the very thing it was
                # sent to report.
                if isinstance(row, dict) and "id" not in row and (
                    "gap" in row or "capture" in row
                ):
                    if "gap" in row:
                        err(f"warning: daemon shed {row['gap']} line(s) "
                            f"to this subscriber")
                    continue
                try:
                    if dec is not None and row["raw"].startswith("!pd"):
                        dec.decode(row["raw"], row.get("port"))   # learn it even where hidden
                    if chan and row["chan"] not in chan:
                        continue
                    if pat and not _follow_match(pat, row["raw"]):
                        continue
                    row = _decoded_row(dec, row, data)
                    if row is None:
                        continue
                    port = row.get("port")
                    if boards is not None and isinstance(port, str) and port not in boards:
                        boards.add(port)   # port "" (the daemon's rows) is not a board
                        show_port = len(boards - {""}) > 1
                    text = json.dumps(row) if s.json_out else fmt_line(row, show_port)
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    # AttributeError: a `raw` that is not a string, under --decode.
                    drops.bad(exc)
                    continue
                emit_stream(text)   # outside the guard: EPIPE ends the follow
            if drops.total == before:
                drops.ok()

        try:
            # 16 MiB: a frame coalesces up to 500 rows of up to 4 KB each (about 2 MB), past
            # the library's 1 MiB default, which closed a healthy follow as exit 3. A cap
            # with headroom, not None: no limit buffers whatever a wrong service sends.
            async with websockets.connect(
                ws_url, additional_headers=headers or None, max_size=16 * 1024 * 1024,
                proxy=None if bypasses_proxy(s.url) else True,
            ) as ws:
                check_daemon_version(s.url, ws.response.headers)
                pending = None
                try:
                    if backfill is not None:
                        watermark, staged, pending = await _stage_backfill(ws, backfill)
                        for payload in staged:
                            handle(payload)
                    while True:
                        if pending is not None:
                            recv, pending = pending, None
                            payload = await recv   # the staging loop's last recv
                        else:
                            payload = await ws.recv()
                        handle(payload)
                except BaseException:
                    # Same discipline as _stage_backfill's own cleanup: a staged drain
                    # that raises (the reader closed the pipe) must consume the recv it
                    # was handed, or the socket teardown resolves it unretrieved and
                    # asyncio tracebacks to stderr on exit.
                    if pending is not None:
                        pending.cancel()
                        try:
                            await pending
                        except BaseException:
                            pass
                    raise
        except BrokenPipeError:
            raise                       # handled in main(): the reader closed the pipe, exit 0
        except (TimeoutError, asyncio.TimeoutError) as exc:
            # The opening timeout spans the TCP connect and the handshake. Before OSError:
            # on 3.10 asyncio's TimeoutError is not an OSError and escaped as a traceback.
            if _accepts_tcp(s.url):
                die_daemon(f"the daemon at {s.url} accepted the connection but stopped answering: "
                           f"{exc}")
            die(f"daemon unreachable at {s.url}: {exc}{start_hint(s)}", 3)
        except OSError as exc:
            die(f"daemon unreachable at {s.url}: {exc}{start_hint(s)}", 3)
        except websockets.exceptions.ConnectionClosed as exc:
            # The daemon restarted or shut down under a live follow. That is an ordinary
            # end of stream, not a crash: this used to escape as a 6 KB rich traceback
            # because websockets' exceptions derive from Exception, not OSError.
            # `exc.rcvd`, not the deprecated `exc.code`: only a close the daemon sent
            # carries a policy code at all.
            if exc.rcvd is not None and exc.rcvd.code == 1008:
                # Host, same-origin or token guard, or a `port` naming no attached port
                # (SPEC 3.4). The daemon is plainly there, and the same refusal over REST
                # exits 1, so 3 (unreachable) would be a lie in both directions. The reason
                # distinguishes the two; the auth closes send none.
                reason = exc.rcvd.reason or "not authorised"
                die(f"stream refused by daemon: {reason}", 1, daemon_error_kind(reason))
            if exc.rcvd is not None and exc.rcvd.code == 1013:
                # The subscriber cap: a running daemon, so 1 as for the cap's 503 on /wait
                # and /assert. The close carries no reason, so the CLI names the cap.
                die_daemon("error: too many subscribers (the daemon's subscriber cap is reached); "
                           "try again later")
            if exc.rcvd is not None and exc.rcvd.code == 1011 and exc.rcvd.reason:
                # The capture stopped; the daemon still answers.
                die_daemon(f"error: {exc.rcvd.reason}")
            if exc.rcvd is None and exc.sent is not None and exc.sent.code == 1011:
                # The library's own keepalive gave up: the peer is there and silent.
                die_daemon(f"the daemon at {s.url} stopped answering during the follow")
            die("stream closed by daemon", 3)
        except websockets.exceptions.InvalidStatus as exc:
            # Something answered the upgrade, so the daemon is reachable: 1, as the same
            # refusal is over REST. A gateway's 502/504 says nothing answered behind it (3).
            status = exc.response.status_code
            if status not in (502, 504):
                # The same request over REST says why (a token, a wrong server); the
                # handshake carries only the code.
                _die_if_refused(s)
            die(f"websocket refused by daemon: HTTP {status}", 3 if status in (502, 504) else 1,
                None if status in (502, 504) else "daemon_error")
        except websockets.exceptions.WebSocketException as exc:
            _die_if_refused(s)   # as above: names a server that is not mcuscoped
            die(f"websocket error: {exc}", 3)
        except ImportError as exc:     # a SOCKS proxy without its package
            die(f"cannot connect to {s.url}: {exc}", 1)
        except (json.JSONDecodeError, ValueError) as exc:
            # Same widening as the per-frame guard above: a frame that cannot even be
            # decoded to text is a malformed frame, not a traceback.
            die_daemon(f"malformed frame from daemon: {exc}")
        except KeyError as exc:
            die_daemon(f"unexpected row shape from daemon: missing {exc}")
        finally:
            drops.ok()   # report an episode still open when the follow ends

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        raise typer.Exit(0) from None


@app.command()
def wait(
    ctx: typer.Context,
    match: str = typer.Option(..., "--match", help="Regex to match against raw lines.",
                              callback=refuse_empty),
    timeout: int = typer.Option(
        2000, "--timeout", help="Timeout in ms.", callback=live_timeout_option
    ),
    send_cmd: str | None = typer.Option(None, "--send", help="Send this first, then wait."),
    chan: str | None = JUDGED_CHAN_OPTION,
    raw: bool = typer.Option(False, "--raw", help="Treat --send as a raw line, not a command."),
    eol: str | None = EOL_OPTION,
    repeat_ms: int | None = typer.Option(
        None, "--repeat-ms",
        help="Resend --send every N ms until the match (implies --raw).",
    ),
    since_id: int | None = SINCE_ID_OPTION,
) -> None:
    """Wait for a line matching a regex, optionally sending first."""
    s = settings_of(ctx)
    # --repeat-ms implies --raw: what it is for is spraying a keystroke at a bootloader,
    # and a monitor command carries a seq that must not be reused across writes.
    raw = raw or repeat_ms is not None
    if repeat_ms is not None:
        # The daemon's rule, refused here before the round trip and in option names: the
        # daemon's field names are not what this user typed.
        if send_cmd is None:
            die("error: --repeat-ms needs --send", 1)
        if p.repeat_refusal(repeat_ms, timeout, has_send=True, raw=True) is not None:
            die(f"error: --repeat-ms must be between {p.REPEAT_MIN_MS} and --timeout "
                f"({timeout})", 1)
    # An eol the path never reads is bad usage, and the CLI otherwise dropped it silently.
    if eol is not None and send_cmd is None:
        die("error: --eol applies to --send; give --send too", 1)
    if raw and send_cmd is None:
        die("error: --raw applies to --send; give --send too", 1)
    _refuse_since_id_send(since_id, send_cmd)
    body: dict[str, Any] = {"port": s.port, "match": match, "timeout_ms": timeout, "chan": chan}
    if since_id is not None:
        body["since_id"] = since_id
    if send_cmd is not None:
        body["send"] = send_cmd
        body["send_mode"] = "raw" if raw else "cmd"
        body["eol"] = eol
    if repeat_ms is not None:
        body["repeat_ms"] = repeat_ms
    client = Client(s)
    # The look through the stored lines has the daemon's match budget, on top of the wait.
    stored = MATCH_BUDGET_S if since_id is not None else 0.0
    res = client.post("/wait", body, timeout=timeout / 1000 + 5 + stored)
    # A wait whose feed shed rows has not seen the whole window, so a "timeout" from it is
    # not a clean negative. Always to stderr, so --json stdout stays one document (SPEC 4).
    if res.get("dropped"):
        err(f"warning: {res['dropped']} lines were shed, lost or not stored in time; "
            "the result may be a false negative, so retry rather than trust it")
    if res.get("trimmed"):
        err(f"warning: the lines after line {since_id} were lost to retention or a purge; "
            "an earlier match may be among them")
    if s.json_out:
        out_json(res)
    if repeat_ms is not None and not s.json_out:
        # Stderr, so --json stdout stays one document and a match still prints only the line.
        err(f"sent {res['sends']} times, {res['send_failures']} writes failed")
    sent = res.get("cmd_result") if isinstance(res.get("cmd_result"), dict) else {}
    if res["status"] == "send_failed":
        # The command the wait was to observe was refused or unanswered, so its premise is
        # gone and the daemon waited no further: an exit 2 would send the caller to retry
        # with a longer timeout.
        if not s.json_out:
            why = cmd_err_text(sent) if sent.get("status") == "err" \
                else ("it was sent, and the port disconnected before an answer"
                      if sent.get("status") == "disconnected"
                      else f"no response{silence_text(sent)}")
            err(f"--send {send_cmd!r} failed: {why}; nothing was waited for")
        raise typer.Exit(1)
    if res["status"] == "match":
        if not s.json_out:
            print(fmt_line(res["line"], _port_column(s)))
        raise typer.Exit(0)
    if not s.json_out:
        # What was waited for, where, for how long and what was sent, so the reader needs
        # no second command. Built from what is in hand; no wire field is added.
        where = f" on port {s.port}" if s.port else ""
        waited = res.get("waited_ms")
        took = f" in {round(waited)} ms" if isinstance(waited, (int, float)) else ""
        # --repeat-ms has already printed its counts above.
        count = f" (sent {res['sends']})" if send_cmd is not None and repeat_ms is None else ""
        after = "" if since_id is None else f" after line {since_id}"
        err(f"timeout: no line{after} matched {match!r}{where}{took}{count}"
            f"{_down_state(client, s)}")
    raise typer.Exit(2)


def _refuse_since_id_send(since_id: int | None, send_cmd: str | None) -> None:
    """The daemon's rule, in option names: a line older than the send would answer for it."""
    if since_id is not None and send_cmd is not None:
        die("error: --since-id does not combine with --send; send first (mcu send --json gives "
            "its line_id), then use that id", 1)


def _down_state(client: Client, s: Settings) -> str:
    """`; port X is disconnected (REASON)` when the port a wait watched is not connected:
    the reason it timed out, which a longer --timeout would not fix."""
    body = client.probe("GET", "/ports")
    ports = body.get("ports") if isinstance(body, dict) else None
    ports = [pt for pt in ports if isinstance(pt, dict)] if isinstance(ports, list) else []
    if not s.port and len(ports) != 1:
        return ""   # several boards: the wait watched every one of them
    pt = next((pt for pt in ports if not s.port or pt.get("alias") == s.port), None)
    if pt is None or pt.get("connected", True):
        return ""   # connected, or a body that does not say: no claim either way
    return f"; port {pt.get('alias')} is {_port_state(pt)}"



@app.command(name="assert")
def assert_(
    ctx: typer.Context,
    expect: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "--expect", help="Regex that MUST match at least once. Repeatable.",
        callback=refuse_empty,
    ),
    forbid: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "--forbid", help="Regex that must NEVER match. Repeatable.",
        callback=refuse_empty,
    ),
    timeout: int = typer.Option(
        0, "--timeout", help="Live window in ms. Omit to judge already-captured lines.",
        callback=retrospective_timeout_option,
    ),
    min_window: int = typer.Option(
        0, "--min-window", min=0, max=MAX_TIMEOUT_MS,
        help="Keep a live window open at least this long (ms) even once --expect is met.",
    ),
    session: str | None = session_option("Judge a stored session."),  # noqa: B008
    # min 1, not 0: the daemon refuses a zero retrospective window, which would pass every --forbid.
    last_ms: int | None = typer.Option(
        None, "--last-ms", min=1, max=MAX_WINDOW_MS, help="Judge the last N ms."
    ),
    since_id: int | None = SINCE_ID_OPTION,
    send_cmd: str | None = typer.Option(None, "--send", help="Send this first (live mode)."),
    chan: str | None = JUDGED_CHAN_OPTION,
    raw: bool = typer.Option(False, "--raw", help="Treat --send as a raw line, not a command."),
    eol: str | None = EOL_OPTION,
    allow_empty: bool = typer.Option(
        False, "--allow-empty",
        help="Pass a window that held no lines at all (by default that is a failure, "
             "'empty': a --forbid over nothing proves nothing).",
    ),
    allow_dropped: bool = typer.Option(
        False, "--allow-dropped",
        help="Judge a window with lines missing: shed, lost before storage, sent while the "
             "port was disconnected, or trimmed from the --session (by default that is a failure, "
             "'incomplete' unless a --forbid matched, or there is no --forbid and every "
             "--expect matched: a missing line may have been the forbidden or expected one).",
    ),
    expect_reset: bool = typer.Option(
        False, "--expect-reset",
        help="Accept one disconnect that begins in the window and is back within 10 s: a board "
             "whose own USB is the serial port drops it at every reset. What it prints before "
             "the port reopens is not judged.",
    ),
) -> None:
    """Judge a capture window: every --expect seen, no --forbid seen. Exit 0 pass, 1 fail.

    Where `wait` answers "did this line appear?", `assert` answers "did this run pass?":
    several conditions at once, negative conditions included, reduced to one verdict an
    agent or a CI job can act on without reading the log.

    Retrospective (the default) judges lines already stored, so a run can be checked after
    the fact - `--session boot-test` turns last week's capture into a test oracle. With
    `--timeout` it judges a live window instead, optionally sending something first.

    A live window closes as soon as every --expect is met, which would leave --forbid
    judged over only the span the expects happened to take. `--min-window` holds it open
    for a stated period regardless: "boot within 20 s, and stay clean for at least 10" is
    `--expect 'BOOT OK' --forbid ERR --min-window 10000 --timeout 20000`.
    """
    s = settings_of(ctx)
    if not expect and not forbid:
        die("at least one --expect or --forbid is required", 1)
    if min_window:
        # The daemon's rules, refused before the round trip and in option names.
        if timeout <= 0:
            die("error: --min-window needs a live window (give --timeout too)", 1)
        if min_window > timeout:
            die("error: --min-window cannot exceed --timeout", 1)
    # An eol the path never reads is bad usage, and the CLI otherwise dropped it silently.
    if eol is not None and send_cmd is None:
        die("error: --eol applies to --send; give --send too", 1)
    if raw and send_cmd is None:
        die("error: --raw applies to --send; give --send too", 1)
    _refuse_since_id_send(since_id, send_cmd)
    body: dict[str, Any] = {
        "expect": list(expect), "forbid": list(forbid),
        "timeout_ms": timeout, "min_window_ms": min_window, "chan": chan, "port": s.port,
    }
    if allow_empty:
        body["allow_empty"] = True
    if allow_dropped:
        body["allow_dropped"] = True
    if expect_reset:
        body["expect_reset"] = True
    if session:
        body["session"] = session
    if last_ms is not None:
        body["last_ms"] = last_ms
    if since_id is not None:
        body["since_id"] = since_id
    if send_cmd is not None:
        body["send"] = send_cmd
        body["send_mode"] = "raw" if raw else "cmd"
        body["eol"] = eol
    client = Client(s)
    # Over stored lines, each pattern is one daemon scan with its own match budget; the answer
    # (a verdict, or the budget's refusal) must arrive before this client gives up.
    budget = timeout / 1000
    if not timeout or since_id is not None:
        budget += (len(expect) + len(forbid)) * MATCH_BUDGET_S
    res = client.post("/assert", body, timeout=budget + READ_TIMEOUT_S)
    # Same as `wait`: a window with holes in it has not been judged over that window, and a
    # forbid that "did not match" over it is the dangerous direction.
    if res.get("dropped"):
        err(f"warning: {res['dropped']} lines were shed during the window; "
            "the verdict does not cover them, so retry rather than trust it")
    gaps = res.get("gaps") or []
    for gap in gaps:
        err(f"warning: the capture has a gap in the window: {one_line(gap)}")
    code = decided(0 if res["status"] == "pass" else 1)
    if s.json_out:
        out_json(res)
    else:
        sent = res.get("cmd_result")
        send_failed = isinstance(sent, dict) and sent.get("status") in ("err", "timeout")
        if send_failed:
            why = cmd_err_text(sent) if sent["status"] == "err" \
                else f"no response (timeout){silence_text(sent)}"
            err(f"  FAILED  send {send_cmd!r}: {why}; the window judged no stimulus")
        for check in _list_field(res, "expect"):
            if check["matched"]:
                print(f"  ok      expect {check['pattern']!r}: "
                      f"{one_line(_field(check, 'line')['raw'])}")
            else:
                err(f"  FAILED  expect {check['pattern']!r}: never seen")
        for check in _list_field(res, "forbid"):
            if check["matched"]:
                err(f"  FAILED  forbid {check['pattern']!r}: "
                    f"{one_line(_field(check, 'line')['raw'])}")
            elif send_failed:
                # The daemon judges no window after a failed send: "never seen" would read
                # as a clean result.
                print(f"  -       forbid {check['pattern']!r}: not judged")
            else:
                print(f"  ok      forbid {check['pattern']!r}: never seen")
        if res["status"] == "empty":
            print("EMPTY  the window held no lines, so nothing was judged (wrong -p, --session "
                  "or --chan, or a silent board?); --allow-empty accepts it")
        elif res["status"] == "incomplete":
            lost = [f"{res['dropped']} lines were shed unjudged"] if res.get("dropped") else []
            if gaps:
                lost.append("the capture has a gap in the window (see the warning)")
            # A stored window's gap is there on every retry.
            live = timeout and since_id is None
            retry = "retry, or " if live or res.get("dropped") else ""
            print(f"INCOMPLETE  {' and '.join(lost)}, so a clean "
                  f"result is unproven; {retry}--allow-dropped judges it anyway")
        else:
            verdict = "PASS" if res["status"] == "pass" else "FAIL"
            print(f"{verdict}  {res['checked_lines']} lines checked in "
                  f"{fmt_num(res['elapsed_ms'])} ms")
            for d in res.get("disconnects") or []:
                if d["expected"]:
                    print(f"note: port {d['port']} was disconnected for {d['seconds']:.1f} s and "
                          "came back, as expected; what the board printed before it reopened "
                          "was not seen")
            if res["status"] == "pass" and res.get("resets"):
                n = res["resets"]
                print(f"note: the board's tick went back {n} time{'s' if n != 1 else ''} in the "
                      "window, so it may have reset (mcu lines --chan sys says when)")
    raise typer.Exit(code)


session_app = typer.Typer(help="Name a span of the capture so a run can be queried later.")
app.add_typer(session_app, name="session")


def _named_running(body: Any) -> dict[str, Any] | None:
    """The running session of a `/sessions` answer, None when it is the daemon's own auto one
    (which closes for every named run, so its end is not news)."""
    active = _field(body, "active", optional=True)
    return None if active is None or active.get("auto") else active


def _running_or_exit(client: Client, ref: str) -> int:
    """The id of session `ref` (a name or an id) if it is the running one, else exit 1."""
    body = client.get("/sessions", params={"name": ref})
    row = next(iter(_list_field(body, "sessions")), None)
    if row is None:
        die(f"no such session: {ref}", 1, "no_such_session")
    active = _named_running(body)
    if active is None or active["id"] != row["id"]:
        running = "no named session is" if active is None \
            else f"session {active['id']} ({one_line(active['name'])}) is, and was left"
        die(f"session {ref} is not running; {running} running", 1)
    return row["id"]


@session_app.command("start")
def session_start(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Session name, e.g. 'boot-test'."),
    note: str = typer.Option("", "--note", help="Free-text description of the run."),
) -> None:
    """Start a session (closes any running one). Everything captured from now belongs to it."""
    s = settings_of(ctx)
    res = Client(s).post("/sessions", {"name": name, "note": note})
    closed = _field(res, "closed", optional=True)
    if closed is not None:
        err(f"note: this ended the running session {closed['id']} ({one_line(closed['name'])})")
    if s.json_out:
        out_json(res)
    else:
        sess = _field(res, "session")
        print(f"session {sess['id']} started: {one_line(sess['name'])}")


@session_app.command("stop")
def session_stop(
    ctx: typer.Context,
    name: str | None = typer.Argument(
        None, help="Stop only if this session (name or id) is the running one."
    ),
) -> None:
    """Close the running session."""
    s = settings_of(ctx)
    client = Client(s)
    expected = None if name is None else _running_or_exit(client, name)
    # By id, so the daemon refuses if another start got in after the check above.
    res = client.post("/sessions/stop", {} if expected is None else {"id": expected})
    if s.json_out:
        out_json(res)
    else:
        sess = _field(res, "session")
        print(f"session {sess['id']} ended: {one_line(sess['name'])} "
              f"(lines {sess['start_id']}-{sess['end_id']})")


SESSIONS_MAX = 1000   # the /sessions cap (store.list_sessions)


@session_app.command("list")
def session_list(
    ctx: typer.Context,
    limit: int = typer.Option(20, "--limit", min=0, help="Sessions to list."),
) -> None:
    """List recent sessions, newest first."""
    s = settings_of(ctx)
    # One more than asked for says whether the list was cut; the daemon's own cap is 1000.
    asked = min(limit + 1, SESSIONS_MAX) if limit else 0
    body = Client(s).get("/sessions", params={"limit": asked})
    sessions = _list_field(body, "sessions")
    cut = bool(limit) and (len(sessions) > limit or len(sessions) >= SESSIONS_MAX)
    sessions = sessions[:limit]
    if s.json_out:
        out_json({**body, "sessions": sessions, "truncated": cut})
        return
    if not sessions:
        print("--limit 0 lists no sessions" if limit == 0 else "no sessions recorded")
        return
    for sess in sessions:
        state = "running" if sess["ended_ts"] is None else "ended"
        kind = "auto" if sess.get("auto") else "named"
        note = f"  {one_line(sess['note'])}" if sess["note"] else ""
        # Its oldest lines went to retention, the size cap or a purge.
        trimmed = " (trimmed)" if sess.get("trimmed") else ""
        print(
            f"{sess['id']:<5} {one_line(sess['name']):<26} "
            f"{fmt_datetime(number_field(sess, 'started_ts'))} "
            f"{kind:<6} {state:<8} {sess['lines']} lines{trimmed}{note}"
        )
    if cut:
        err(f"note: {len(sessions)} sessions listed, the newest; older ones "
            + ("exist (raise --limit)" if len(sessions) < SESSIONS_MAX - 1 else
               "may exist, reachable by name or id"))


SESSION_BUILD_TIMEOUT_S = 3600.0


@session_app.command("export")
def session_export(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Session name or id."),
    out_file: str = typer.Option(..., "-o", "--out", help="Destination .db path."),
    bundle: bool = typer.Option(
        False, "--bundle",
        help="Write a zip of the capture DB, the lines as text, the plot and CAN CSVs, a CAN "
             "log per port and a manifest, instead of the bare .db.",
    ),
) -> None:
    """Save one session as a standalone capture database, or with --bundle as a zip.

    The .db is a normal MCUscope capture, so an archived run stays queryable with the same
    tools as the live one instead of becoming a dead format. --bundle adds the rendered
    views of the same run for anything that will not open a SQLite file.
    """
    s = settings_of(ctx)
    # Before the .zip suffix below, which turned `-o DIR/` into a hidden `DIR/.zip`.
    _check_out_path(out_file, final=False)
    if bundle:
        # Case-folded: on Windows, the OS the cross-platform mandate exists for, "run.DB"
        # and "run.db" name the same file, so a case-sensitive guard is no guard.
        if out_file.lower().endswith(".db"):
            die("--bundle writes a zip, not a .db", 1)
        if not os.path.splitext(out_file)[1]:
            out_file += ".zip"
    # The final path: `-o run-3` beside a `run-3/` directory writes `run-3.zip`.
    _check_out_path(out_file)
    client = Client(s)
    # By id: a session name is free text, and `/`, `?` or `#` in it would restructure the path.
    ref = _resolve_session(client, name)["id"]
    path = f"/sessions/id:{ref}/{'bundle' if bundle else 'export'}"   # a bare number can be a name
    # The daemon builds the whole file before its first byte: a 3-million-line bundle took
    # 3.5 minutes, so the default 300 s of silence is not a stall here. A daemon that dies
    # closes the connection, which ends the wait at once.
    written = client.download(path, out_file, timeout=SESSION_BUILD_TIMEOUT_S)
    if s.json_out:
        out_json({"file": out_file, "bytes": written})
    else:
        print(f"wrote {written} bytes to {out_file}")


# A bulk delete the daemon carries through even with the client gone. It also waits for
# another delete, a retention sweep or a bundle in progress.
DELETE_TIMEOUT_S = 600.0


def _resolve_session(client: Client, name: str) -> dict[str, Any]:
    """The session row `name` (a name or an id) refers to, or exit 1."""
    # name= resolves server-side through the sessions name index, so a session past the
    # first page is still found (paging the list was capped at the endpoint's own 1000).
    body = client.get("/sessions", params={"name": name})
    match = next(iter(_list_field(body, "sessions")), None)
    if match is None:
        die(f"no such session: {name}", 1, "no_such_session")
    return match


@session_app.command("delete")
def session_delete(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Session name or id."),
    data: bool = typer.Option(False, "--data", help="Also delete the lines it covers."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Delete a session label, and with --data the capture it covers."""
    s = settings_of(ctx)
    match = _resolve_session(Client(s), name)
    if data and not yes:
        confirm_or_exit(
            f"delete session {one_line(match['name'])} and its {match['lines']} captured lines?"
        )
    res = Client(s).delete(f"/sessions/{match['id']}", params={"data": str(bool(data)).lower()},
                           timeout=DELETE_TIMEOUT_S if data else READ_TIMEOUT_S)
    if s.json_out:
        out_json(res)
    else:
        kept = "" if data else " (its lines are kept; --data deletes them)"
        print(f"deleted session {one_line(match['name'])}; "
              f"{res['lines_deleted']} lines deleted{kept}")


def _check_out_path(out_file: str | None, final: bool = True) -> None:
    """Refuse an `-o` that cannot be the file it was meant to be, before any request.

    `-` is the conventional stdout token, which no export here honours: it wrote a file
    named `-` (and `-.zip` from the bundle branch). Refused on every command rather than
    honoured on some: those that can stream do it when `-o` is left off. An empty value is
    an unset shell variable, and `DIR/` with no such directory wrote a file named `DIR`.
    `final` False when a suffix is still to be added, so a directory may have this name.
    """
    if out_file is None:
        return
    if out_file == "-":
        die("error: -o - is not stdout; omit -o for stdout, or give a file path", 1)
    if not out_file:
        die("error: -o is empty; omit -o for stdout, or give a file path", 1)
    if out_file.endswith(("/", os.sep)) or (final and os.path.isdir(out_file)):
        die(f"-o {out_file} is a directory; give a file path", 1)


def _ids_clause(preview: dict[str, Any]) -> str:
    """The " (ids A-B)" part of a purge count, empty when the selection is empty.

    /purge answers null for both ends when nothing matches, which reached the user as
    "would delete 0 lines (ids None-None)".
    """
    lo, hi = preview.get("id_from"), preview.get("id_to")
    return "" if lo is None or hi is None else f" (ids {lo}-{hi})"


@app.command()
def purge(
    ctx: typer.Context,
    session: str | None = session_option("Delete a session's lines."),  # noqa: B008
    before_days: float | None = typer.Option(
        None, "--before-days", help="Delete lines older than N days.", callback=finite_option
    ),
    id_from: int | None = typer.Option(None, "--id-from", help="Delete from this line id."),
    id_to: int | None = typer.Option(None, "--id-to", help="Delete up to this line id."),
    all_: bool = typer.Option(False, "--all", help="Delete the entire capture."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report what would go, delete nothing."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Delete captured lines by session, age, or id range. Not recoverable.

    Retention only ever truncates the oldest end of the capture; this removes exactly the
    span asked for, so a big useless run can go without waiting for it to age out. The
    count is always shown before the delete: pass --dry-run to see it and stop there.
    """
    s = settings_of(ctx)
    if s.port is not None:
        die("purge removes every port's rows; -p does not scope it", 1)
    selectors = [session is not None, before_days is not None,
                 id_from is not None or id_to is not None, all_]
    if sum(selectors) != 1:
        die("exactly one of --session, --before-days, --id-from/--id-to, --all is required", 1)
    if before_days is not None and before_days <= 0:
        # A negative puts before_ts in the future, so "older than N days" selects the whole
        # capture - an unlabelled second route to --all, reachable from one mistyped sign.
        die("--before-days must be greater than 0 (use --all to delete everything)", 1)
    if id_from is not None and id_to is not None and id_from > id_to:
        die(f"--id-from {id_from} is after --id-to {id_to}", 1)
    client = Client(s)
    body: dict[str, Any] = {"dry_run": True}
    if session is not None:
        body["session"] = session
    elif before_days is not None:
        body["before_ts"] = _daemon_now(client) - before_days * 86400
    elif all_:
        body["all"] = True
    else:
        body["id_from"] = id_from
        body["id_to"] = id_to

    preview = client.post("/purge", body, timeout=120.0)
    if dry_run:
        if s.json_out:
            out_json(preview)
        else:
            print(f"would delete {preview['deleted']} lines{_ids_clause(preview)}")
        raise typer.Exit(0)
    if preview["deleted"] == 0:
        if s.json_out:
            # A real delete was asked for: it ran and found nothing, so this is no dry run.
            out_json({**preview, "dry_run": False})
        else:
            print("nothing to delete")
        raise typer.Exit(0)
    if not yes:
        confirm_or_exit(
            f"permanently delete {preview['deleted']} lines{_ids_clause(preview)}?"
        )
    body["dry_run"] = False
    res = client.post("/purge", body, timeout=DELETE_TIMEOUT_S)
    if s.json_out:
        out_json(res)
    else:
        print(f"deleted {res['deleted']} lines")


OUT_OPTION = typer.Option(None, "-o", "--out", help="Write to this file instead of stdout.")

log_app = typer.Typer(help="Export captured lines.")
app.add_typer(log_app, name="log")


def _stdout_untranslated() -> None:
    """Stop stdout translating line endings, so `> FILE` and `-o FILE` write one thing.

    A text stream opened with newline=None (stdout's default) turns every LF it is given
    into os.linesep, so on Windows the piped form of an export came out CRLF where the -o
    form (opened newline="") came out LF: two spellings of the same command, different
    bytes, different sizes, and a CSV whose embedded newlines stop being quoting.
    Guarded like _stdio.widen_stdout_encoding: a replaced or wrapped stdout may not
    reconfigure, and an export must not fail because of it.
    """
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is None:
        return
    with contextlib.suppress(OSError, ValueError):
        reconfigure(newline="")


class _OutFile:
    """An export's `-o FILE`, begun at its first write rather than before the request.

    Nothing is created until the daemon has answered below 400 and sent something, or the
    export ended empty, and the file then appears only whole (AtomicOut): a refusal, a
    stream that dies, or a signal leaves whatever `FILE` held before.
    """

    def __init__(self, path: str, newline: str) -> None:
        self.path = path
        self.newline = newline
        self.out: AtomicOut | None = None

    def write(self, text: str) -> None:
        if self.out is None:
            self.out = AtomicOut(self.path, "w", newline=self.newline)
        self.out.fh.write(text)

    def close(self) -> None:
        """Complete it (an empty export is an empty file), inside the caller's guard."""
        self.write("")
        assert self.out is not None
        self.out.commit()

    def discard(self) -> None:
        """After a failure: drop what was written; FILE is untouched."""
        if self.out is not None:
            self.out.discard()


def _stream_export(
    client: Client, path: str, params: dict[str, Any], out_file: str | None
) -> tuple[int, int]:
    """Stream a text export to `out_file` (stdout when None). Returns (lines, bytes).

    The file appears only whole (_OutFile): a short one reads exactly like a whole one.
    """
    lines = written = 0

    def measure(chunk: str) -> None:
        nonlocal lines, written
        lines += chunk.count("\n")
        written += len(chunk.encode("utf-8"))

    if out_file is None:
        _stdout_untranslated()
        tail = ""

        def to_stdout(chunk: str) -> None:
            nonlocal tail
            measure(chunk)
            # Whole lines only: a failure mid-row appends the --json error object as the
            # final JSONL line (SPEC 4), which a half-written row before it would corrupt.
            head, sep, rest = (tail + chunk).rpartition("\n")
            tail = rest
            try:
                if sep:
                    sys.stdout.write(head + sep)
            except BrokenPipeError:
                # `mcu log export | head`: the reader is done, so we are too. Silence
                # stdout first or the interpreter's shutdown flush prints over us.
                _silence_stdout()
                raise typer.Exit(0) from None

        client.stream_text(path, to_stdout, what="stdout", params=params)
        sys.stdout.write(tail)           # a body whose last line has no newline
        sys.stdout.flush()
        return lines, written

    # newline="" so the body reaches the file byte for byte: the default translates its LF
    # to CRLF on Windows, which breaks both the byte count and a CSV's quoting.
    out = _OutFile(out_file, newline="")
    ok = False
    try:
        def to_file(chunk: str) -> None:
            measure(chunk)
            out.write(chunk)

        client.stream_text(path, to_file, what=out_file, params=params)
        # Closed inside the guarded region: the buffered write is flushed by the close,
        # so a full disk is mapped to exit 1 here rather than raised out of the finally.
        out.close()
        ok = True
    except BrokenPipeError:
        raise                        # handled in main(): the reader closed the pipe
    except OSError as exc:
        die(f"cannot write {out_file}: {exc}", 1)
    finally:
        if not ok:
            out.discard()
    return lines, written


@log_app.command("export")
def log_export(
    ctx: typer.Context,
    last_ms: int | None = LAST_MS_OPTION,
    from_: str | None = FROM_OPTION,
    to: str | None = TO_OPTION,
    chan: list[str] = CHAN_OPTION,
    match: str | None = MATCH_OPTION,
    limit: int = typer.Option(
        0, "-n", "--limit", min=0, help="Newest N matching rows; 0 (default) means every row."
    ),
    session: str | None = SESSION_OPTION,
    out_file: str | None = OUT_OPTION,
    csv: bool = typer.Option(False, "--csv", help="Export as CSV instead of text."),
    decode: bool = DECODE_OPTION,
    changes: bool = CHANGES_OPTION,
    names: list[str] = NAMES_OPTION,
    deadband: list[str] = DEADBAND_OPTION,
    no_data: bool = NO_DATA_OPTION,
) -> None:
    """Dump matching lines as text, JSONL (--json) or CSV (--csv).

    Every matching line is written unless --limit N asks for the newest N. With -o the
    lines go to the file and stdout says how many were written.
    """
    # Two paths, one output contract: `/lines/export` renders a whole window daemon-side,
    # while --limit and --decode/--changes/--names need rows the client walks itself.
    s = settings_of(ctx)
    wanted = joined(names)
    bands = deadbands(deadband, changes)
    _check_out_path(out_file)
    if csv and s.json_out:
        die("--csv and --json are two output formats; pick one", 1)
    paged = bool(limit or decode or changes or wanted)
    if csv and paged:
        # Name the option actually passed, not a fixed pair.
        passed = ("--limit" if limit else "--decode" if decode
                  else "--changes" if changes else "--names")
        die(f"--csv exports the whole window; it does not take {passed}", 1)
    since_ts, until_ts = _clock_bounds(from_, to)
    since_ts, until_ts = _absolute_window(s, since_ts, until_ts, last_ms, session)
    if not paged:   # the daemon renders it, `[port]` column included
        fmt = "csv" if csv else ("jsonl" if s.json_out else "text")
        params = _lines_params(
            s, chan, match, 0, None, session, since_ts, until_ts=until_ts, data=not no_data,
        )
        params.pop("limit")            # /lines/export takes every matching row
        params["format"] = fmt
        count, size = _stream_export(Client(s), "/lines/export", params, out_file)
        if csv:
            count = max(count - 1, 0)  # the header is not a captured line
        if out_file and s.json_out:
            out_json({"file": out_file, "lines": count, "bytes": size, "truncated": False})
        elif out_file:
            print(f"wrote {count} lines to {out_file}")
        return
    params = _lines_params(
        s, chan, match, limit, None, session, since_ts, until_ts=until_ts,
        data=_daemon_data(no_data, wanted),
    )
    truncated = False
    show_port = _port_column(s)   # a stream: judged on the ports attached or stored
    pages: Iterable[list[dict[str, Any]]]
    if limit:
        body = _fetch_lines(s, params, limit)
        pages, truncated = [body["lines"][::-1]], body["truncated"]
        ends = body["lines"]
    else:
        ends = [] if s.json_out else _window_ends(s, params)
        # Decoding needs the rows themselves, streamed a page at a time rather than held
        # whole: a capture is routinely far larger than the process should buffer.
        pages = _iter_pages_asc(s, params)
    show_date = _spans_days(ends)
    fetched = 0

    def counted() -> Iterator[list[dict[str, Any]]]:
        nonlocal fetched
        for page in pages:
            fetched += len(page)
            yield page

    rows = _decode_pages(s, counted(), decode, changes, wanted, session,
                         bool(match or chan or no_data),
                         bands=bands, data=not no_data)

    def render(row: dict[str, Any]) -> str:
        return json.dumps(row) if s.json_out else fmt_line(row, show_port, show_date)
    count = size = 0
    if out_file:
        # newline="\n" so the export is LF on every platform: the default (None) translates
        # to CRLF on Windows, which both inflates the file past the "bytes" count below and
        # makes the same capture export differently there. The rows are paged lazily, so
        # the first write, and with it the open, follows the daemon's first answer.
        out = _OutFile(out_file, newline="\n")
        ok = False
        try:
            for row in rows:
                line = render(row) + "\n"
                out.write(line)
                count += 1
                size += len(line.encode("utf-8"))
            out.close()
            ok = True
        except OSError as exc:
            # An unwritable path is a user error, not a crash: it used to reach the user
            # as a raw FileNotFoundError traceback with no exit-code contract.
            die(f"cannot write {out_file}: {exc}", 1)
        finally:
            if not ok:
                # A daemon that dies mid-walk (typer.Exit, not OSError) left a short file
                # that reads as a whole one. Same guard as plot export and Client.download.
                out.discard()
        if s.json_out:
            out_json({"file": out_file, "lines": count, "bytes": size, "truncated": truncated})
        else:
            print(f"wrote {count} lines to {out_file}")
    else:
        # Stdout gets the -o file's bytes: untranslated, as on the streamed path.
        _stdout_untranslated()
        for row in rows:
            print(render(row))
            count += 1
    if not fetched:
        note_no_match(match, bool(decode or changes or wanted))
    if truncated:
        # The rows read, which the limit cut, not those left after --names or --changes.
        note_truncated({"lines": [None] * fetched, "truncated": True}, limit,
                       fallback="use --limit 0 for every row")


# -- bus sugar: can / i2c / spi / gpio / adc ------------------------------------------


def _run_cmd(
    ctx: typer.Context, text: str, timeout: int = 1000, retry_ms: int = 0,
    eol: str | None = None,
) -> None:
    s = settings_of(ctx)
    # `ERR 6 busy` is transient by definition (the target's TX spacing timer, a bus
    # arbitration loss), so a caller that says how long it can wait gets it retried.
    deadline = time.monotonic() + retry_ms / 1000
    while True:
        res = Client(s).post(
            "/cmd", {"port": s.port, "cmd": text, "timeout_ms": timeout, "eol": eol},
            timeout=timeout / 1000 + 5,
        )
        busy = res.get("status") == "err" and res.get("err_name") == "busy"
        if not busy or time.monotonic() >= deadline:
            _warn_unrecorded(res)
            emit_cmd_result(s, res, text, timeout)
            return   # emit_cmd_result exits; never spin if that ever changes
        time.sleep(0.02)


can_app = typer.Typer(help="CAN commands.")
app.add_typer(can_app, name="can")
BUS_OPTION = typer.Option(
    1, "--bus", min=p.CAN_BUS_MIN, max=p.CAN_BUS_MAX,
    help=f"CAN bus, {p.CAN_BUS_MIN} to {p.CAN_BUS_MAX} (default 1).",
)


@can_app.command("tx")
def can_tx(
    ctx: typer.Context,
    can_id: str = typer.Argument(..., metavar="ID", help="CAN id, hex."),
    data: list[str] | None = typer.Argument(  # noqa: B008 - typer option factory
        None, metavar="DATA", help="Up to 8 hex bytes, together or spaced: 0102 or 01 02."
    ),
    ext: bool = typer.Option(False, "--ext", help="29-bit extended id."),
    rtr: int | None = typer.Option(None, "--rtr", help="Send an RTR frame requesting N bytes."),
    bus: int = BUS_OPTION,
    retry_ms: int = RETRY_OPTION,
) -> None:
    """Transmit a CAN frame."""
    if rtr is not None and not 0 <= rtr <= 8:
        # SPEC 2.4: the DLC token is a single digit 0..8; a sender must not emit anything else.
        raise typer.BadParameter("--rtr takes a DLC of 0 to 8", param_hint="--rtr")
    data = [d for d in data or [] if d]
    if rtr is not None and data:
        # An RTR frame carries no data, so the positional was being dropped in silence.
        raise typer.BadParameter("--rtr and DATA are mutually exclusive", param_hint="--rtr")
    parts = [p.format_can_family(bus), "tx", can_id]
    flags = ""
    if rtr is not None:
        parts.append(str(rtr))
        flags += "r"
    else:
        # `-` is the wire's own spelling of no data.
        parts.append("-" if data in ([], ["-"]) else hex_bytes(data))
    if ext:
        flags = "x" + flags
    if flags:
        parts.append(flags)
    _run_cmd(ctx, " ".join(parts), retry_ms=retry_ms)


@can_app.command("stat")
def can_stat(ctx: typer.Context, bus: int = BUS_OPTION) -> None:
    """Show CAN counters and state for one bus."""
    _run_cmd(ctx, f"{p.format_can_family(bus)} stat")


@can_app.command(
    "filter",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def can_filter(
    ctx: typer.Context,
    what: list[str] = typer.Argument(  # noqa: B008 - typer option factory
        None, metavar="all | ID MASK", help="all, or a hex id and mask."
    ),
    bus: int = BUS_OPTION,
) -> None:
    """Set the CAN receive filter (e.g. `can filter all`, `can filter 100 700`)."""
    _run_cmd(ctx, " ".join([p.format_can_family(bus), "filter", *(what or [])]))


@can_app.command("dump")
def can_dump(
    ctx: typer.Context,
    can_id: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "-i", "--id", help="Only this CAN id (hex). Repeatable.", callback=refuse_empty,
    ),
    bus: int | None = typer.Option(
        None, "--bus", min=p.CAN_BUS_MIN, max=p.CAN_BUS_MAX, help="Only this bus."
    ),
    last_ms: int | None = LAST_MS_OPTION,
    from_: str | None = FROM_OPTION,
    to: str | None = TO_OPTION,
    session: str | None = SESSION_OPTION,
    n: int = typer.Option(20, "-n", min=0, help="Number of newest frames to show."),
    follow: bool = typer.Option(False, "-f", "--follow", help="Follow live."),
    out_file: str | None = typer.Option(
        None, "-o", "--out", help="Write the export here (as CSV, unless --candump)."
    ),
    csv: bool = typer.Option(
        False, "--csv", help="Stream every matching frame as CSV; -n does not apply."
    ),
    candump: bool = typer.Option(
        False, "--candump",
        help="Stream every matching frame as a candump log, for can-utils, python-can or "
             "SavvyCAN; one port's frames (-p).",
    ),
) -> None:
    """Show decoded CAN frames from the capture, or export them with --csv or --candump.

    An export streams the whole window from the daemon (no `-n` limit and no row cap) to -o
    or to stdout; without one the newest `-n` frames are printed and -f follows live.
    """
    s = settings_of(ctx)
    client = Client(s)
    # The refusals come first, so bad usage costs no request.
    _check_out_path(out_file)
    if csv and candump:
        die("--csv and --candump are two output formats; pick one", 1)
    csv = csv or (out_file is not None and not candump)
    export = "--csv" if csv else "--candump" if candump else None
    if export and follow:
        die(f"{export} does not follow", 1)
    if to is not None and follow:
        # The follow polls live frames and knows nothing of the bound, so the backfill
        # stopped at --to and the stream then ran past it for ever. --from is fine: it
        # bounds the backfill, and everything live is after it by definition.
        die("error: --to cannot be combined with -f; a follow has no end", 1)
    if export and s.json_out and out_file is None:
        # With -o the export goes to the file, and --json describes it as the siblings do.
        die(f"{export} and --json are two output formats; pick one", 1)
    since_ts, until_ts = _clock_bounds(from_, to)
    # As `lines` and `log export` do: the daemon re-evaluates `last_ms` against its clock on
    # every request, so a `-n` walk that pages would slide its old edge forward and drop the
    # rows it was walking towards, while reporting the dump complete (SPEC 4).
    since_ts, until_ts = _absolute_window(s, since_ts, until_ts, last_ms, session)
    params = _can_params(s, ",".join(can_id) or None, bus, session)
    if since_ts is not None:
        params["since_ts"] = since_ts
    if until_ts is not None:
        params["until_ts"] = until_ts
    if export:
        params["format"] = export.removeprefix("--")
        rows, size = _stream_export(client, "/can/frames", params, out_file)
        frames_written = max(rows - csv, 0)   # a CSV's header is no frame
        if out_file and s.json_out:
            out_json({"file": out_file, "frames": frames_written, "bytes": size})
        elif out_file:
            print(f"wrote {frames_written} frames to {out_file}")
        return
    # Read before the frames, so a capture replaced in between is noticed by the follow.
    capture = _capture_token(client) if follow else None
    body = _fetch_newest(s, "/can/frames", "frames", "line_id", params, n)
    frames = list(reversed(body["frames"]))
    for fr in frames:
        emit_stream(json.dumps(fr) if s.json_out else fmt_frame(fr))   # as in _tail_snapshot
    # stderr, so a JSONL stdout stream stays parseable; not for `-n 0`, the follow-only form
    if n:
        note_truncated({"lines": frames, "truncated": body["truncated"]}, n, opt="-n",
                       fallback="use --csv for every frame")
    if follow:
        mark = body["next_since_id"]
        since = mark if isinstance(mark, int) else _newest_id(body["frames"], "line_id")
        _dump_follow(client, s, ",".join(can_id) or None, bus, session, since, capture)


@can_app.command("ids")
def can_ids(
    ctx: typer.Context,
    bus: int | None = typer.Option(
        None, "--bus", min=p.CAN_BUS_MIN, max=p.CAN_BUS_MAX, help="Only this bus."
    ),
    last_ms: int | None = LAST_MS_OPTION,
    from_: str | None = FROM_OPTION,
    to: str | None = TO_OPTION,
    session: str | None = SESSION_OPTION,
) -> None:
    """List every CAN id seen: how many frames, how often, and when last.

    One line per port, bus and id. An id that stopped arriving shows an old last-seen time.
    """
    s = settings_of(ctx)
    params = _can_params(s, None, bus, session)
    since_ts, until_ts = _clock_bounds(from_, to)
    for name, value in (("last_ms", last_ms), ("since_ts", since_ts), ("until_ts", until_ts)):
        if value is not None:
            params[name] = value
    client = Client(s)
    body = client.get("/can/ids", params=params)
    rows = _list_field(body, "ids")
    if s.json_out:
        out_json(body)
        return
    rows.sort(key=lambda r: (r["port"], number_field(r, "bus"), number_field(r, "can_id"),
                             r["ext"]))
    show_port = bool(rows) and _port_column(s, rows)
    now = _daemon_now(client) if rows else 0.0
    for row in rows:
        print(fmt_can_id(row, now, show_port))
    if not rows:
        print("no CAN frames in this window")
    if body.get("truncated"):
        err(f"note: {len(rows)} ids listed, the most recently seen; more exist "
            "(narrow with -p or --bus)")


def _can_params(
    s: Settings, can_id: str | None, bus: int | None, session: str | None,
) -> dict[str, Any]:
    """The `/can/frames` filters `can dump` and its follow both send."""
    params: dict[str, Any] = {}
    if s.port:
        params["port"] = s.port
    if session is not None:
        params["session"] = session   # an ended session's follow then prints nothing new
    if can_id:
        params["id"] = can_id
    if bus is not None:
        params["bus"] = bus
    return params


FOLLOW_POLL_S = 0.2       # `can dump -f` poll interval
FOLLOW_GIVE_UP_S = 30.0   # ... and how long it keeps polling a daemon that never answers


def _capture_token(client: Client) -> str | None:
    """The daemon's current capture identity (SPEC 3.4), or None if it cannot be read.

    `probe`, not `get`: a follow must not end because one extra status call failed.
    """
    body = client.probe("GET", "/status")
    token = body.get("capture") if isinstance(body, dict) else None
    return token if isinstance(token, str) else None


def _dump_follow(
    client: Client, s: Settings, can_id: str | None, bus: int | None = None,
    session: str | None = None, since: int = 0, capture: str | None = None,
) -> None:
    """Print frames past line `since`, the last one the backfill covered, until Ctrl-C.

    `capture` is the id space `since` belongs to (SPEC 3.4). A purge, a recreated DB or a
    restored backup mints a new one and restarts ids low, so a watermark held across the
    change matches nothing ever again and the follow goes silent for good.
    """
    if output_failed():
        raise typer.Exit(1)   # stdout closed at start: nothing could ever be delivered
    params = {"limit": 1000, **_can_params(s, can_id, bus, session)}
    # Two counters, because a poll and a frame are different items and only one of them
    # is evidence about the daemon. Sharing one made a poll that answered 200 with
    # undecodable frames count towards "the daemon is gone": 149 such frames then turned
    # the next transient error into exit 3 "unreachable for 30s" after 0.011 s.
    import httpx

    polls = _DropCounter("update")
    frame_drops = _DropCounter("frame")
    giveup_at: float | None = None
    try:
        while True:
            time.sleep(FOLLOW_POLL_S)
            # A failed poll is charged to that poll, not to the follow: this loop had no
            # handling at all, so one transient httpx error ended `can dump -f` with a
            # traceback (SPEC 4). _poll_frames still dies on what no retry can fix.
            covered: list[int] = []
            try:
                frames = list(reversed(_poll_new_frames(client, params, since, covered)))
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                    # The cause, said at once: the give-up below is 30 s away.
                    polls.bad(exc, f"warning: daemon unreachable at {s.url}: {exc}; retrying "
                                   f"for {FOLLOW_GIVE_UP_S:g}s",
                              "warning: {n} consecutive polls failed")
                else:
                    polls.bad(exc)
                # Retrying tolerates a daemon restart under a live follow, but a daemon
                # that is simply gone must end the follow with an exit code rather than
                # poll a dead URL for ever (the other half of review class 16). Measured
                # against the clock, not counted in iterations: each failed poll can pay
                # the 10 s connect timeout, so `episode * FOLLOW_POLL_S` called 30 s after
                # what could be 25 minutes.
                if giveup_at is None:
                    giveup_at = time.monotonic() + FOLLOW_GIVE_UP_S
                elif time.monotonic() >= giveup_at:
                    if isinstance(exc, httpx.TimeoutException) and not isinstance(
                        exc, httpx.ConnectTimeout
                    ):
                        die_daemon(f"the daemon at {s.url} accepted the request but stopped "
                                   f"answering for {FOLLOW_GIVE_UP_S:g}s: {exc}")
                    if not isinstance(exc, httpx.TransportError):
                        # A 5xx or a malformed body is a daemon that answers (SPEC 4: 1).
                        die_daemon(f"error: the daemon at {s.url} kept failing for "
                                   f"{FOLLOW_GIVE_UP_S:g}s: {exc}")
                    die(f"daemon unreachable at {s.url} for {FOLLOW_GIVE_UP_S:g}s: {exc}", 3)
                continue
            giveup_at = None      # the daemon answered; the clock starts fresh next time
            polls.ok()
            # Past what the answer covered even with no frame in it, so a quiet port's poll
            # costs only what is new rather than a re-read of the whole capture (SPEC 3.4).
            since = max([since, *covered])
            if not frames:
                # Only on an empty poll: frames arriving are proof the watermark still
                # works, and a /status call per poll would be pure chatter.
                token = _capture_token(client)
                if token is not None and token != capture:
                    # Also when the held token is None, i.e. the priming read failed: the
                    # two costs are not symmetric. Adopting a first token without resetting
                    # risks a watermark from a capture that no longer exists, and the follow
                    # is then silent for ever; resetting costs at most one bounded replay of
                    # frames already on screen.
                    since = 0         # the new capture's ids restart below the watermark
                    capture = token
            before = frame_drops.total
            for fr in frames:
                try:
                    since = max(since, fr["line_id"])
                    text = json.dumps(fr) if s.json_out else fmt_frame(fr)
                except (KeyError, TypeError, ValueError) as exc:
                    frame_drops.bad(exc)
                    continue
                emit_stream(text)   # outside the guard: EPIPE ends the follow
            if frame_drops.total == before:
                frame_drops.ok()
    except KeyboardInterrupt:
        raise typer.Exit(0) from None
    finally:
        polls.ok()
        frame_drops.ok()


def _poll_new_frames(
    client: Client, params: dict[str, Any], since: int, covered: list[int] | None = None,
) -> list[Any]:
    """Every frame past `since`, newest first, paging down `id_to` past the 1000-frame cap.

    More than a page arrives between polls at a high frame rate or after a failed-poll
    episode, and one capped page silently dropped the older frames. `since == 0` (a new
    capture) stays one page: the replay after a capture change is bounded by design.
    Each page's `next_since_id`, the highest line id it covered, is appended to `covered`.
    """
    page_params = {**params, "since_id": since}
    frames: list[Any] = []
    while True:
        body = _poll_frames(client, page_params)
        # Not _list_field, whose die() is outside the follow's guards: a malformed answer is
        # a failed poll (counted, retried), and a non-object entry is the per-frame guard's.
        page = body.get("frames") if isinstance(body, dict) else None
        if not isinstance(page, list):
            raise ValueError("'frames' is not a list")
        mark = body.get("next_since_id")
        if covered is not None and isinstance(mark, int) and not isinstance(mark, bool):
            covered.append(mark)
        if "id_to" in page_params and _newest_id(page, "line_id") > page_params["id_to"]:
            return frames   # a daemon ignoring `id_to` answers the same page again, for ever
        frames.extend(page)
        if since == 0 or not body.get("truncated") or not page:
            return frames
        oldest = page[-1].get("line_id") if isinstance(page[-1], dict) else None
        if not isinstance(oldest, int) or oldest <= since + 1:
            return frames
        page_params["id_to"] = oldest - 1


def _poll_frames(client: Client, params: dict[str, Any]) -> Any:
    """One `can dump -f` poll, raising on a failure a later poll could survive.

    The mirror image of the per-item rule (review class 16): a guard that keeps looping
    must still recognise what is not per-item. A url httpx cannot parse and a 4xx (a
    filter the daemon rejects) are answers no retry changes, so they end the follow;
    transport failures, timeouts and 5xx are left to the caller to count and retry.
    """
    import httpx

    s = client.s
    try:
        with client.open() as http:
            resp = http.get(
                s.url + "/can/frames", params=params, headers=s.headers(), timeout=10.0
            )
    except httpx.InvalidURL as exc:
        die_bad_url(s.url, exc)
    if 400 <= resp.status_code < 500:
        client.fail(resp)
    if resp.status_code >= 400:
        # Not raise_for_status, whose text is the status line and a link in place of the reason.
        raise httpx.HTTPStatusError(
            f"{error_text(resp)} (HTTP {resp.status_code})", request=resp.request, response=resp)
    return resp.json()


DATA_ARGUMENT = typer.Argument(
    ..., metavar="DATA", help="Hex bytes, together or spaced: 0011AA or 00 11 AA."
)

i2c_app = typer.Typer(help="I2C commands.")
app.add_typer(i2c_app, name="i2c")


@i2c_app.command("scan")
def i2c_scan(ctx: typer.Context) -> None:
    """Scan the I2C bus for devices."""
    _run_cmd(ctx, "i2c scan")


@i2c_app.command("rd")
def i2c_rd(
    ctx: typer.Context,
    addr: str = typer.Argument(..., metavar="ADDR", help="7-bit device address, hex."),
    n: int = typer.Argument(..., metavar="N", help="Bytes to read."),
    reg: str | None = typer.Option(None, "--reg", help="Register hex; uses wrrd."),
) -> None:
    """Read N bytes from an I2C device, optionally from a register (--reg uses wrrd)."""
    if reg is not None:
        _run_cmd(ctx, f"i2c wrrd {addr} {reg} {n}")
    else:
        _run_cmd(ctx, f"i2c rd {addr} {n}")


@i2c_app.command("wr")
def i2c_wr(
    ctx: typer.Context,
    addr: str = typer.Argument(..., metavar="ADDR", help="7-bit device address, hex."),
    data: list[str] = DATA_ARGUMENT,
) -> None:
    """Write hex bytes to an I2C device."""
    _run_cmd(ctx, f"i2c wr {addr} {hex_bytes(data)}")


spi_app = typer.Typer(help="SPI commands.")
app.add_typer(spi_app, name="spi")


@spi_app.command("xfer")
def spi_xfer(
    ctx: typer.Context,
    cs: str = typer.Argument(..., metavar="CS", help="Chip-select name in the firmware."),
    data: list[str] = DATA_ARGUMENT,
) -> None:
    """Full-duplex SPI transfer with the named chip-select."""
    _run_cmd(ctx, f"spi xfer {cs} {hex_bytes(data)}")


gpio_app = typer.Typer(help="GPIO commands.")
app.add_typer(gpio_app, name="gpio")


@gpio_app.command("set")
def gpio_set(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Pin name in the firmware."),
    value: str = typer.Argument(..., metavar="0|1", help="Level to drive."),
) -> None:
    """Set a GPIO output."""
    _run_cmd(ctx, f"gpio set {name} {value}")


@gpio_app.command("get")
def gpio_get(
    ctx: typer.Context, name: str = typer.Argument(..., help="Pin name in the firmware."),
) -> None:
    """Read a GPIO input."""
    _run_cmd(ctx, f"gpio get {name}")


adc_app = typer.Typer(help="ADC commands.")
app.add_typer(adc_app, name="adc")


@adc_app.command("read")
def adc_read(
    ctx: typer.Context, name: str = typer.Argument(..., help="Channel name in the firmware."),
) -> None:
    """Read an ADC channel."""
    _run_cmd(ctx, f"adc read {name}")


# -- plot data (SPEC 9.2) -------------------------------------------------------------


plot_app = typer.Typer(help="List and export decoded plot channels.")
app.add_typer(plot_app, name="plot")


@plot_app.command("channels")
def plot_channels(
    ctx: typer.Context,
    active: float | None = typer.Option(
        None, "--active", help="Only channels with a sample in the last N seconds (N > 0).",
        callback=positive_option,
    ),
) -> None:
    """List discovered plot channels (name, stream, unit, last value, age, point count)."""
    s = settings_of(ctx)
    # -p narrows to one board: two boards declaring one name otherwise merge into one row.
    client = Client(s)
    body = client.get("/plot/channels", params={"port": s.port} if s.port else None)
    channels = _list_field(body, "channels")
    now = _daemon_now(client) if channels and (active is not None or not s.json_out) else 0.0
    if active is not None:
        # Channels from firmware flashed weeks ago sit next to live ones with the same
        # last_value; the age is what tells them apart.
        channels = [ch for ch in channels
                    if now - (number_field(ch, "last_ts") if ch.get("last_ts") else 0) <= active]
        body = {**body, "channels": channels}
    if s.json_out:
        out_json(body)
        return
    if body.get("truncated"):
        err(f"note: {len(_list_field(body, 'channels'))} channels listed, the most recently "
            "sampled; more exist (narrow with -p)")
    if not channels:
        print("no plot channels captured yet" if active is None else "no active plot channels")
        return
    for ch in channels:
        sid = f"s{ch['sid']}" if ch["sid"] is not None else "adhoc"
        unit = f" {one_line(ch['unit'])}" if ch.get("unit") else ""
        typ = ch.get("type") or "-"
        age = fmt_age(now - number_field(ch, "last_ts")) if ch.get("last_ts") else "?"
        # Through the --decode renderer's formatter: a raw float repr shows seventeen
        # significant figures of a 32-bit float next to a value that happens to round,
        # and the inconsistency reads as a fault in the capture. --json keeps the float.
        last = ch["last_value"]
        print(
            f"{one_line(ch['name']):<16} {sid:<6} {typ:<3} "
            f"last={_fmt_value(last) if isinstance(last, float) else last}{unit}  "
            f"age={age}  n={ch['count']}"
        )


@plot_app.command("export")
def plot_export(
    ctx: typer.Context,
    names: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "--names",
        help="Comma-separated channel names; every channel when omitted. Repeatable.",
    ),
    last_ms: int | None = LAST_MS_OPTION,
    from_: str | None = FROM_OPTION,
    to: str | None = TO_OPTION,
    session: str | None = SESSION_OPTION,
    wide: bool = typer.Option(False, "--wide", help="One sample per row (shared stream)."),
    out_file: str | None = OUT_OPTION,
    decode: bool = typer.Option(
        False, "--decode",
        help="Render values through the stream's !pd: enum labels, and one "
             "<channel>.<lane> column per bit lane.",
    ),
    changes: bool = typer.Option(
        False, "--changes", help="With --decode: emit a row only when a value changed."
    ),
    deadband: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "--deadband", metavar="NAME=V,...",
        help="With --changes: treat a numeric move of V or less as unchanged. Repeatable.",
    ),
) -> None:
    """Export channel history as CSV (long by default, --wide for one sample per row).

    The body is streamed rather than read whole: this is the one endpoint that can return
    a very large response (every sample of every named channel over a long run).

    CSV is not JSON, so --json wraps it: with -o, one object describing the file; without,
    one object whose `rows` holds each CSV row as an object keyed by the header.
    """
    s = settings_of(ctx)
    _check_out_path(out_file)
    # Refused client-side in the daemon's own words, so the two refusals read alike and
    # the round trip is skipped for a request it can never accept.
    if changes and not decode:
        die("error: changes requires decode", 1)
    if deadband and not changes:
        die("error: deadband requires changes", 1)
    since_ts, until_ts = _clock_bounds(from_, to)
    wanted = ",".join(names) if names else None   # `--names ""` is refused, not every channel
    params: dict[str, Any] = {"format": "wide" if wide else "long"}
    if wanted is not None:
        params["names"] = wanted
    if last_ms is not None:
        params["last_ms"] = last_ms
    if since_ts is not None:
        params["since_ts"] = since_ts
    if until_ts is not None:
        params["until_ts"] = until_ts
    if session:
        params["session"] = session
    if s.port:
        params["port"] = s.port   # two boards can declare one channel name (SPEC 9.2)
    if decode:
        params["decode"] = "1"
    if changes:
        params["changes"] = "1"
    if deadband:
        params["deadband"] = ",".join(deadband)
    client = Client(s)

    if s.json_out and not out_file:
        parts: list[str] = []
        client.stream_text("/plot/export", parts.append, what="stdout", params=params)
        out_json({
            "names": wanted, "format": "wide" if wide else "long",
            "rows": _csv_objects("".join(parts), wide),
        })
        return

    newlines, size = _stream_export(client, "/plot/export", params, out_file)
    if out_file:
        rows = max(newlines - 1, 0)  # minus the header
        if s.json_out:
            out_json({"file": out_file, "rows": rows, "bytes": size})
        else:
            print(f"wrote {rows} rows to {out_file}")


_LONG_TEXT = ("name", "port", "time", "unit")   # of a long plot CSV


def _csv_objects(body: str, wide: bool) -> list[dict[str, Any]]:
    """A plot export CSV as one object per row, keyed by its header.

    A cell in the ASCII decimal grammar is a number, an empty one null, anything else (an
    enum label) a string; the text columns stay strings whatever they hold.
    """
    import csv

    reader = csv.reader(io.StringIO(body))
    header = next(reader, [])
    # By position, since in a wide CSV a channel can carry any name: its first column is
    # the time and its last the port. They go in first, so a channel called `port` replaces the port
    # and not the other way round.
    wide_text = (0, len(header) - 1) if wide and header else ()
    if wide:
        channels = header[3:-1]
        if clash := [n for n in ("ts", "tick_ms") if n in channels]:
            die(f"error: --json --wide cannot hold a channel called {clash[0]} beside the "
                "sample's own; use the CSV or leave out --wide", 1)
        for key in ("port", "time"):
            if key in channels:
                err(f"note: \"{key}\" is the channel of that name, not the sample's {key}")

    def as_object(row: list[str]) -> dict[str, Any]:
        cells = list(zip(header, row, strict=True))
        out: dict[str, Any] = {cells[i][0]: cells[i][1] for i in wide_text}
        for i, (key, cell) in enumerate(cells):
            if i not in wide_text:
                # Text columns stay text: a port or an ad-hoc channel can be called `1`.
                out[key] = cell if not wide and cell and key in _LONG_TEXT else _csv_value(cell)
        return out

    try:
        return [as_object(row) for row in reader]
    except ValueError:
        die_daemon(f"unexpected response from daemon: plot export row {reader.line_num} does not "
                   "match its header")
        raise AssertionError("unreachable") from None


def _csv_value(cell: str) -> Any:
    if cell == "":
        return None
    if p.is_decimal_token(cell.removeprefix("-")):
        return int(cell)
    value = decimal_float(cell)
    return cell if value is None else value


# -- daemon control -------------------------------------------------------------------


daemon_app = typer.Typer(help="Start/stop/check the local mcuscoped daemon.")
app.add_typer(daemon_app, name="daemon")


CONFIG_OPTION = typer.Option(
    None, "--config", "-c", help="Config file for the daemon (forwarded as mcuscoped -c).",
    callback=refuse_empty,
)
SIM_OPTION = typer.Option(
    False, "--sim", help="Start with the bundled simulator attached (zero-hardware demo)."
)
START_TIMEOUT_OPTION = typer.Option(
    DAEMON_START_TIMEOUT_S, "--timeout", "-t", metavar="SECONDS",
    help="Seconds to wait for the daemon to answer /status (env MCUSCOPE_START_TIMEOUT).",
    callback=finite_option,
    show_default="20 unless MCUSCOPE_START_TIMEOUT is set",
)
OPEN_OPTION = typer.Option(
    False, "--open", help="Open the web UI in the default browser once the daemon answers."
)


def _ui_url(s: Settings) -> str:
    return s.url + "/ui/"


def _named_config(config: str | None) -> str | None:
    """The config file a start names (--config, else MCUSCOPED_CONFIG) as an absolute path.

    A named file that does not exist is refused before anything is probed, stopped or
    spawned, as mcuscoped refuses it. `~` and a relative path are resolved here and the
    result forwarded, so the daemon opens the file that was checked.
    """
    named = config or os.environ.get("MCUSCOPED_CONFIG")
    if not named:
        return None
    path = os.path.abspath(os.path.expanduser(named))
    if not os.path.isfile(path):
        die(f"no such config file: {path}", 1)
    return path


@daemon_app.command("start")
def daemon_start(
    ctx: typer.Context,
    config: str | None = CONFIG_OPTION,
    sim: bool = SIM_OPTION,
    wait_s: float = START_TIMEOUT_OPTION,
    open_ui: bool = OPEN_OPTION,
) -> None:
    """Start mcuscoped in the background and wait until it answers.

    With --open, a daemon that is already running just gets its web UI opened.

    `mcu --token X daemon start` makes the daemon require X of network clients. One that
    does not answer within --timeout is stopped again.
    """
    if open_ui and settings_of(ctx).json_out:
        # The browser command inherits this stdout (a console browser, BROWSER=cmd), and
        # anything it prints lands after the JSON object.
        die("--open cannot be combined with --json", 1)
    _start_daemon(ctx, _named_config(config), sim, wait_s, open_ui, open_running=open_ui)


def _start_daemon(
    ctx: typer.Context, config: str | None, sim: bool, wait_s: float, open_ui: bool,
    open_running: bool = False, restore: PortRestore | None = None,
) -> None:
    """The spawn itself. `open_running` opens the web UI of a daemon already there instead
    of refusing (`daemon start --open`). `restore` brings back the ports `restart` found
    attached. `config` is already settled: either a path the user typed, checked and resolved
    by _named_config, or one a running daemon reported, which `restart` forwards unchanged
    (it is resolved in the daemon's frame, not in the CLI's)."""
    s = settings_of(ctx)
    if s.url_from in ("config", "default"):
        # The config this start runs on names the address (SPEC 4), not the one the
        # global options were resolved from: `start --config X` binds X's [server].
        url, url_from, bind_host = resolve_url(None, config, strict=True)
        s = dataclasses.replace(s, url=url, url_from=url_from, bind_host=bind_host)
    running = _status_body(s, timeout=5.0, refuse_hung=True)
    if running is not None:
        if open_running:
            _open_running(s, running, config, sim)
            return
        die_daemon("daemon already running")
    if s.url_from in ("flag", "env"):
        require_bindable(s)
    # Before the spawn: resolving it creates the data directory and can fail, and doing
    # that afterwards left a running daemon behind a traceback.
    pid_path = _pid_file(s)
    args = [sys.executable, "-m", "mcuscope.daemon"]
    if s.url_from in ("flag", "env"):
        # An address given explicitly is the one to serve; otherwise the config's stands,
        # a `0.0.0.0` bind included.
        host, port = _host_port(s)
        args += ["--host", host, "--port", str(port)]
    if config:
        args += ["--config", config]
    if sim:
        args.append("--sim")
    # The daemon's stderr goes to a file rather than DEVNULL: a start that fails (a bad
    # config, a port in use, a missing module) otherwise leaves nothing to read.
    err_path: str | None = _stderr_log_path(pid_path)
    err_start = 0
    try:
        # Appended, never truncated: two starts racing for one host:port share the path,
        # and the loser's truncation wiped the serving daemon's log. The failure tail reads
        # from where this start began.
        err_fh: Any = _open_append(err_path)   # closed below, after the spawn
        err_start = os.fstat(err_fh.fileno()).st_size
    except OSError as exc:
        err(f"warning: cannot write the daemon log {err_path}: {exc}")
        err_fh, err_path = subprocess.DEVNULL, None
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": err_fh,
        "stdin": subprocess.DEVNULL,
    }
    # The child echoes this on every response (SPEC 3.4): the only proof that an answer
    # here is this start's own daemon, whatever launcher chain sits in between.
    start_id = secrets.token_hex(16)
    kwargs["env"] = {**os.environ, "MCUSCOPED_START_ID": start_id}
    if restore is not None:
        kwargs["env"]["MCUSCOPED_HELD_PORTS"] = restore.held_env()
    if s.token:
        # Via the environment, not argv: the token must not show in the process list.
        kwargs["env"]["MCUSCOPED_TOKEN"] = s.token
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        )
    else:
        kwargs["start_new_session"] = True
    proc: subprocess.Popen[Any] | None = None
    # One handler from the spawn on, so no Ctrl-C lands between Popen returning and it. One
    # inside Popen, after the child exists, is CPython's and cannot be caught here.
    try:
        try:
            proc = subprocess.Popen(args, **kwargs)
        finally:
            if err_path is not None:
                err_fh.close()      # the child holds its own handle
        _await_spawned(s, proc, start_id, pid_path, err_path, err_start, wait_s, open_ui,
                       restore)
        from .config import exposure_warning

        # The daemon warns on its stdout, which this start discarded.
        exposed = exposure_warning(
            s.bind_host or _host_port(s)[0],
            s.token or os.environ.get("MCUSCOPED_TOKEN", "").strip() or None)
        if exposed:
            err(exposed)
        if s.url_from == "config" and config and resolve_url(None)[0] != s.url:
            # Later commands read the default config (or MCUSCOPED_CONFIG), not this one.
            err(f"note: this daemon serves {s.url}, which later commands reach with --url "
                f"{s.url}, or MCUSCOPED_CONFIG={config}")
    except KeyboardInterrupt:
        # Ctrl-C leaves a live child as it is (a stop may already be under way), so name it.
        if proc is None:
            raise
        if proc.poll() is None:
            err(f"this start's own process (pid {proc.pid}) is still running")
        else:
            _remove_pid_record(pid_path, proc.pid)
        raise


def _await_spawned(
    s: Settings, proc: subprocess.Popen[Any], start_id: str, pid_path: str,
    err_path: str | None, err_start: int, wait_s: float, open_ui: bool,
    restore: PortRestore | None = None,
) -> None:
    """Record the spawned daemon, wait for it, and give the verdict: report it started, or
    exit 1 with the child stopped or named."""
    try:
        if not _write_pid_record(pid_path, proc.pid):
            # The record names a live process: another daemon for this host:port claimed
            # it, and taking it leaves that one addressed by nothing (pidfile's rule). The
            # readiness check below decides whether this spawn was the redundant one.
            from .pidfile import read_pid_record

            what = "names another process" if read_pid_record(pid_path) is not None \
                else "is unreadable or corrupt"
            err(f"warning: {pid_path} {what}; replaced only if this start's daemon answers")
    except OSError as exc:
        # The daemon was already spawned above, so this must not become a traceback: that
        # would break the SPEC 4 exit-code contract *and* leave a running daemon behind.
        # It also is not fatal - the daemon claims its own record for the same host:port
        # on startup (pidfile.claim), which is what `daemon stop` reads - so say so and
        # carry on to the readiness wait rather than killing a healthy daemon.
        err(f"warning: could not write the pid file {pid_path}: {exc}")
    # Honour --timeout as given (clamped only against negatives). A 0.5s floor used to sit
    # here, which silently overrode the documented "Seconds to wait" for any smaller value
    # and turned "wait 0.05s" into a race the daemon could win on an idle machine.
    deadline = time.monotonic() + max(wait_s, 0.0)
    body: dict[str, Any] | None = None
    refusal: tuple[int, str] | None = None
    answered_id: str | None = None
    announced = restarted = False
    ceiling = build_until = 0.0
    while True:
        if time.monotonic() >= deadline:
            # An older capture builds its missing indexes before the daemon answers, which
            # can outlast any --timeout; stopping the daemon then only restarts the build
            # next time. Wait it out, then give the daemon a fresh --timeout, so one that
            # wedges after the build still fails in bounded time.
            # A child that died meanwhile is caught by the poll below the probe.
            names, built = _index_build(err_path, err_start)
            if names is None or (built and restarted):
                break
            if built:
                restarted = True
                deadline = time.monotonic() + max(wait_s, 0.0)
            elif not announced:
                announced = True
                ceiling = cli_daemonctl.INDEX_BUILD_CEILING_S
                build_until = time.monotonic() + ceiling
                err(f"mcuscoped is building index {names} on an older capture (one time); "
                    f"waiting. Ctrl-C leaves it building (pid {proc.pid})")
            elif time.monotonic() >= build_until:
                # Not stopped: that would only restart the build on the next start.
                die_daemon(f"mcuscoped is still building index {names} after {ceiling:g}s; "
                           f"left running (pid {proc.pid})")
        # A guard refusal carrying this start's id is not the pre-spawn one: the daemon this
        # command just started is up and this CLI holds no token for it, which is a success
        # it cannot report as a failure without leaving a running daemon behind (SPEC 4).
        body, refusal, answered_id = _status_or_refusal(s, timeout=0.5)
        if body is not None or refusal is not None:
            break
        if proc.poll() is not None:      # it died; no point waiting out the deadline
            break
        time.sleep(0.1)
    if body is None and refusal is None:
        _abandon_daemon(proc, pid_path, s, wait_s, err_path, err_start)
    # "Something mcuscoped answers here" is not "the daemon I spawned is up". Two starts
    # racing for one host:port leave the loser's child failing on the capture lock while the
    # winner answers. An answer without this start's id is a failure of *this* start: its
    # own child is stopped (_reap_losing_start), and the pid named is the one serving.
    if answered_id != start_id:
        tail = _reap_losing_start(proc, pid_path, err_path, err_start)
        winner = _status_pid(body, "pid") if body is not None else None
        die_daemon(f"another daemon is already serving at {s.url}"
                   f"{f' (pid {winner})' if winner else ''}{tail}")
    if proc.poll() is not None:
        _remove_pid_record(pid_path, proc.pid)
        die_daemon(f"mcuscoped exited with status {proc.poll()} just after answering at {s.url}"
                   f"{_stderr_tail(err_path, start=err_start)}")
    if refusal is not None:
        err(f"note: the daemon requires a token (HTTP {refusal[0]}: {refusal[1]}); pass "
            "--token or set MCUSCOPE_TOKEN for later commands")
    # The serving process is the one to act on; under a Windows venv launcher the spawned
    # pid is the launcher, which a `taskkill` would hit instead.
    pid = (_status_pid(body, "pid") if body is not None else None) or proc.pid
    _record_own_daemon(pid_path, proc.pid, pid)
    ui_url = _ui_url(s)
    ports = restore.run(s) if restore is not None else []
    if restore is not None and restore.failed:
        decided(1)
    if s.json_out:
        res: dict[str, Any] = {"ok": True, "pid": pid, "ui_url": ui_url}
        if restore is not None:
            res["ok"], res["ports"] = not restore.failed, ports
        if pid != proc.pid:
            res["launcher_pid"] = proc.pid
        out_json(res)
    else:
        which = f"pid {pid}" + (f"; launcher {proc.pid}" if pid != proc.pid else "")
        print(f"started mcuscoped ({which}); web UI: {ui_url}")
        for line in map(port_restore_line, ports):
            print(f"  {line}")
    if open_ui:
        _open_browser(ui_url)


def _open_browser(url: str) -> None:
    import webbrowser

    webbrowser.open(url)


def _open_running(s: Settings, body: dict[str, Any], config: str | None, sim: bool) -> None:
    """`daemon start --open` against the running daemon `body` describes: the page is what
    was asked for, so exit 0, unless --config or --sim asked for a daemon this one is not."""
    ui_url = _ui_url(s)
    _open_browser(ui_url)
    unapplied = []
    if config and os.path.normcase(str(body.get("config_path"))) != os.path.normcase(config):
        unapplied.append(f"config {config}")
    if sim and not _has_sim(s):
        unapplied.append("--sim")
    if unapplied:
        die_daemon(f"daemon already running without {' and '.join(unapplied)}; opened its web "
                   f"UI: {ui_url} ('mcu daemon restart' takes the same options)")
    print(f"daemon already running; web UI: {ui_url}")


def _has_sim(s: Settings) -> bool:
    """Whether the daemon at `s` has the in-process simulator attached."""
    ports = Client(s).probe("GET", "/ports") or {}
    return any(str(pt.get("device", "")).startswith("sim://")
               for pt in ports.get("ports", []) if isinstance(pt, dict))


@daemon_app.command("restart")
def daemon_restart(
    ctx: typer.Context,
    config: str | None = CONFIG_OPTION,
    sim: bool = SIM_OPTION,
    wait_s: float = START_TIMEOUT_OPTION,
    open_ui: bool = OPEN_OPTION,
) -> None:
    """Stop the daemon if it is running, then start it again: its config file and sim port
    are kept unless the options here override them, and the attached ports are attached again."""
    s = settings_of(ctx)
    if open_ui and s.json_out:
        die("--open cannot be combined with --json", 1)   # before anything is stopped
    from .config import default_config_path

    elsewhere = daemon_elsewhere(s, restarting=True)
    running = elsewhere or s
    body = _status_body(running, timeout=5.0, refuse_hung=True)
    # Same daemon again: its config file and sim port are carried unless overridden, or a
    # restart after `start -c x --sim` came back on the default capture with no sim port.
    # Not the default path, which a daemon started without one reports: forwarding it would
    # refuse a restart that should come back on defaults.
    carried = body.get("config_path") if body is not None else None
    config = _named_config(config)   # refused before anything is stopped
    if config is None and carried and carried != str(default_config_path()):
        # The daemon reports the path absolute (resolved at its startup), so the check
        # here is on the file it runs on, from any directory. Only a 0.4.0 daemon reports
        # the relative path it was given, resolved here against this CLI's cwd.
        config = _named_config(carried)
    if body is None:
        err(f"no daemon running at {s.url}; starting one")
        _start_daemon(ctx, config, sim, wait_s, open_ui)
        return
    if elsewhere is not None:
        _refuse_taken_address(elsewhere, config)
    sim = sim or _has_sim(running)
    restore = PortRestore(running)
    try:
        # The stop too: interrupted after the daemon accepted it, the ports are gone as well.
        _stop_daemon(running, restarting=True)
        _start_daemon(ctx, config, sim, wait_s, open_ui, restore=restore)
    finally:
        restore.report_unfinished()
    if restore.failed:
        raise typer.Exit(1)


def _refuse_taken_address(running: Settings, config: str | None) -> None:
    """Exit 1 when the daemon at `running` could not bind the address `config` has now: checked
    before it is stopped, since the capture would be left with no daemon."""
    from .daemon import _port_conflict

    url, _, host = resolve_url(None, config, strict=True)
    port = _host_port(dataclasses.replace(running, url=url))[1]
    if port == _host_port(running)[1]:
        return   # its own listener can be the conflict: a wildcard bind over one address
    conflict = _port_conflict(host or "127.0.0.1", port)
    if conflict is not None:
        die_daemon(f"nothing was stopped, since the daemon could not start at the config's "
                   f"address: {conflict}")


@daemon_app.command("stop")
def daemon_stop(ctx: typer.Context) -> None:
    """Stop the local mcuscoped daemon, however it was started."""
    s = settings_of(ctx)
    _stop_daemon(daemon_elsewhere(s) or s)


def _stop_daemon(s: Settings, restarting: bool = False) -> None:
    pid_path = _pid_file(s)
    if not os.path.exists(pid_path):
        # No record - a daemon started some other way, or one whose data dir was
        # unwritable when it tried to claim one. It still answers POST /shutdown,
        # so ask /status who is serving instead of refusing to stop a live daemon.
        body = _status_body(s, refuse_hung=True)
        if body is None:
            die_daemon(f"no daemon is running at {s.url}; nothing to stop")
        _stop_running_daemon(s, body, restarting=restarting)
        return
    from .pidfile import pid_running, read_pid_record, remove_record_if

    # None when the record is unreadable, empty or not a pid. That is not proof the
    # daemon is dead: it used to delete the record and exit 1 here, which destroyed a
    # healthy daemon's record without ever asking /status - while the no-record branch
    # above, with strictly less information, stopped the daemon correctly. /status is
    # asked first now, and the record is only ever removed when provably stale.
    pid = read_pid_record(pid_path)
    # Only act on a pid that a live mcuscoped is answering for. A pid file left behind
    # by a crashed daemon eventually names an unrelated, recycled process, and killing
    # that would be a nasty surprise; a stale file is simply removed instead.
    body = _status_body(s)
    if body is None:
        if pid is None:
            die_daemon(f"pid file {pid_path} was unreadable or corrupt, and no daemon is "
                       f"responding at {s.url}; left it in place")
        if pid_running(pid):
            # /status did not answer with a usable body, but the process it names is
            # there: a daemon still starting up. Removing the record of a live daemon is
            # how one becomes unstoppable, so keep it and report what was found.
            die_daemon(f"no usable /status from {s.url}, but pid {pid} is still running; "
                       f"left its record {pid_path} in place. If it does not recover, end that "
                       "process")
        if not remove_record_if(pid_path, pid, note_prefix="warning: "):
            die_daemon(f"no daemon responding at {s.url}; the stale pid file {pid_path} (was pid "
                       f"{pid}) changed or could not be moved, so it was left as it is")
        die_daemon(f"no daemon responding at {s.url}; removed stale pid file (was pid {pid})")
    _stop_running_daemon(s, body, pid_path, pid, restarting=restarting)


@daemon_app.command("status")
def daemon_status(ctx: typer.Context) -> None:
    """Report whether the daemon is reachable."""
    s = settings_of(ctx)
    # Anything that is not mcuscoped counts as not running (exit 3), except a peer that
    # accepts and never answers: starting another daemon would not help there.
    body = _status_body(s, timeout=5.0, refuse_hung=True)
    if body is None:
        code = decided(3)
        if s.json_out:
            out_json({"running": False})
        else:
            print("not running" + start_hint(s))
        raise typer.Exit(code)
    if s.json_out:
        out_json({"running": True, "version": body["version"], "uptime_s": body["uptime_s"]})
    else:
        print(f"running: mcuscoped {one_line(body['version'])} "
              f"up {number_field(body, 'uptime_s'):.0f}s")


config_app = typer.Typer(help="The daemon's config file.")
app.add_typer(config_app, name="config")


@config_app.command("path")
def config_path(ctx: typer.Context) -> None:
    """Print where mcuscoped reads config.toml from by default."""
    from .config import default_config_path

    path = str(default_config_path())
    if settings_of(ctx).json_out:
        out_json({"path": path})
    else:
        print(path)


# -- ai-guide -------------------------------------------------------------------------

AI_GUIDE = """\
mcu: hardware debug bridge CLI (talks to the mcuscoped daemon over 127.0.0.1)

RECIPES (start here; `mcu status` first: exit 3 means `mcu daemon start`)
  The patterns ("app: ready", PANIC), the names (state, vbus) and the alias board are
  examples: use your firmware's own. With several boards attached add -p ALIAS.

  1. AFTER FLASHING: did the new firmware boot, and stay up?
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
     All exit 0: no fault since N, no second boot since L, and the board still answers. A
     fault or reset slower than your watch is not seen: raise --timeout, or use recipe 2.
     Without the monitor firmware ping times out (exit 2) on a healthy board too: check
     instead that new lines still arrive. On any failure read what the board said:
       mcu lines --since-id N --no-data --limit 500

  2. "IT SOMETIMES CRASHES": what comes before each reset?
       mcu session start soak
     Let it run until it has crashed a few times, then:
       mcu session stop soak
       mcu lines --session soak --match "target reset|PANIC|HardFault" -C 10 --no-data
     shows each reset or fault (">") with the 10 lines on both sides. "target reset" is the
     daemon's own row, written when the board's tick goes back; firmware that sends no
     ticks (!p, !ps, !can, !m @tick) gets none, so add its boot banner to the pattern.
     What the plotted values did just before one of them, with its time in --from and --to
     (today's; for another day 2026-09-01T14:02:10):
       mcu lines --session soak --from 14:02:10 --to 14:02:20 --no-data --names state \
--names vbus --changes --deadband vbus=1 --limit 5000
     One crash shows a candidate, not a cause: look for what precedes every reset and is
     absent elsewhere. To check a fix, soak again; all three must hold:
       mcu assert --session soak --forbid "PANIC|HardFault"
       mcu assert --session soak --chan sys --forbid "target reset" --allow-empty
       mcu cmd ping
     The first fails a fault, a board that said nothing, or one whose port disconnected (its
     own USB does at every reset). The second passes any board that sends no ticks: forbid
     its boot banner in the first instead. Neither sees a board
     that hung after its last line; ping does (for firmware without the monitor, see 1).

  3. A NOISY BOARD: read it without the plot and CAN lines
       mcu lines --no-data
     is the newest 100 of the other lines (--limit N for more). What the hidden ones carry,
     one row per plot value and per CAN id:
       mcu plot channels
       mcu can ids
     The text plus the values that matter, printed only when they change:
       mcu lines --last-ms 60000 --limit 5000 --no-data --names state --names vbus \
--changes --deadband vbus=1
     Here the plot and CAN lines count towards --limit: "results truncated" on stderr means
     the 60 s were not all read, so raise it.

WHAT IT IS
  mcuscoped owns the serial link to an MCU running the "monitor" firmware and logs
  every line to SQLite. `mcu` is a thin client.
  Use --json for an answer you parse or branch on (status, ports, cmd, wait, assert). Read
  log lines (lines, tail, log export) as text: --json is about three times the size.
  Who is on the other end: mcu cmd ping (prints "monitor 1 <board name>"), mcu cmd info
  (uptime, can=N buses, firmware tokens). gpio/adc/spi names (led, vbat, imu below) are
  the firmware's own; they are examples, not a list.

EXIT CODES (contract)
  0 success / match    1 error (bus ERR, HTTP error, bad usage, a daemon that stopped answering)
  2 timeout the board or the wait reported     3 daemon unreachable
  A closed or full stdout/stderr never changes the code; unwritable output (a full disk, a
  stdout closed at start) turns 0 into 1.

PITFALLS (read before writing your own commands)
  - Writes need -p when more than one port is attached (cmd, send, break, sysrq, can tx,
    wait/assert --send): refused, exit 1, listing the aliases. Reads without -p (lines,
    tail, wait, log export, can dump) span EVERY port; their text rows then carry [port]
    whenever more than one board is attached or has stored rows, whatever the result
    holds (not can dump's; tail -f also from the first row of a board attached during
    it); the daemon's own rows show [-]. A detached board's history stays readable with -p.
  - -p X on reads (lines, tail, log export, --json streams) also returns the daemon's own
    rows: markers made without -p, session boundaries, daemon notices. wait and assert
    judge only X's rows, so `mcu -p X mark ...` when a verdict should see the marker.
  - An unknown -p is refused (exit 1, "no such port") by every command, reads and
    status/session included, except ai-guide, config and daemon, which ignore it. An
    empty -p is refused by every command (exit 1).
  - `send` writes a raw line with no seq; the monitor ignores it. Use `cmd` (or
    wait/assert --send) for monitor commands; `send` is for other consoles and bootloaders.
  - `wait` sees only lines that arrive after it starts, unless --since-id N names an older
    line to start from: without it a board that booted while the command started is missed.
    To know a port is up, read `mcu ports --json` (ports[].connected) first.
  - A wait timeout (exit 2) whose "dropped" is non-zero (stderr warns "lines were shed
    or not stored in time") may have missed its match: retry rather than trust the timeout.
  - wait/assert judge only lines the board sent: their own --send, earlier tx rows, markers
    and sys notices are neither matched nor counted unless --chan names their channel
    (--chan cmd, marker or sys). A silent board plus a `mcu mark` is still "empty".
  - A --send the monitor refuses (ERR) or never answers ends `wait` at once: status
    "send_failed", exit 1, cmd_result says which (ERR on stderr). On `assert` it is a
    FAILED verdict, and its --forbid lines print "not judged": nothing was.
  - A verdict over a window that held no lines is "empty", exit 1 (a --forbid over nothing
    proves nothing); --allow-empty accepts it. A window with lines missing is
    "incomplete", exit 1, unless a --forbid matched or there is no --forbid and every
    --expect matched (a missing line may have been the forbidden or the expected one).
    "dropped" > 0: the live feed shed them, so retry. "gaps" (list of texts): the capture
    itself lacks them (dropped before storage, a port disconnected or the daemon stopped
    part way, or a --session trimmed by retention; session list marks it "(trimmed)"), so a
    stored window stays incomplete and only --allow-dropped judges it anyway. Without -p
    every port counts, except one that was down throughout. A retrospective
    assert with no --session or --last-ms judges the whole capture.
  - A board whose own USB is the serial port disconnects at every reset. For a reset you
    planned add --expect-reset: one disconnect that begins in the window and is back within
    10 s is accepted. Without it, or with a second one (a bootloader that opens the port
    too), the answer is "incomplete". Lines printed before the port reopened (up to about
    a second after the board reappears) are not judged; firmware that waits for the USB port to be
    opened before it prints loses none.
  - PowerShell splits an unquoted a,b into two arguments: quote it (--names "state,vbat") or
    repeat the option.
  - An option taking one value is refused when given twice (exit 1). Repeatable: --chan (on
    lines, tail, log export), --names, --deadband, --expect, --forbid and can dump --id.
  - `lines` returns the newest 100 by default and --limit (or -n) counts raw rows before
    --changes/--names filter. For a whole run use `log export` (every row by default).
  - --limit 0 / -n 0 differs by command: `lines` returns no rows, only "truncated";
    `log export` returns every row; `session list` lists none; `tail -n 0 -f` and
    `can dump -n 0 -f` follow with no backfill.
  - A JSONL stream cut short (tail -n, can dump -n, log export --limit) says so only on
    stderr ("note: results truncated at N rows"); `lines --json` has "truncated". Text
    `tail` prints no such note: it shows the last N, as asked.
  - mark and send take a text starting with '-' as it is (mcu mark "-pwm duty 50"), except
    one that reads as a global option (--json, --version, --help, -pNAME); there, and
    elsewhere, put `--` before a positional argument that starts with '-'.
  - Prompts (purge, session delete --data) are refused unless stdin is a terminal, before
    any count is shown: pass -y, or see the count first with `purge --dry-run`.
  - An empty value (`--session "$RUN"` with RUN unset) is refused for --session, --from,
    --to, --expect, --forbid, `wait --match`, `can dump --id` and `attach --alias` (exit 1);
    an empty --chan, --names or `lines --match` counts as not given, but `plot export`
    refuses an empty --names (left out, it means every channel).
  - Numbers are ASCII decimal: other scripts' digits, `_` and `+` are refused (exit 1).
  - Text output shows line boundaries inside a line or a name (\\x0b, \\u2028) escaped
    everywhere, so one row stays one line; on a terminal other control bytes too (\\x1b,
    \\x07) and text direction characters (\\u202e), colour (SGR) kept. --json carries
    the text as captured; --csv does too, except for an apostrophe before a leading
    = + - @ (a spreadsheet would run it as a formula), so parse a number like -12.5 from
    --json.

GLOBAL OPTIONS (any position; before `--`)
  --json            one JSON object per command; tail, log export and can dump print JSONL
                    (one object per row, -f or not), a fatal error as the last line
  -p, --port ALIAS  choose a port (see PITFALLS)
  --url URL         daemon base URL; else env MCUSCOPE_URL, else the config's [server]
                    host and port (the default config, or env MCUSCOPED_CONFIG; a 0.0.0.0
                    host is reached on 127.0.0.1), else http://127.0.0.1:8558
  --token TOKEN     access token for a remote daemon (or env MCUSCOPE_TOKEN)
  --version         client version and interpreter (honours --json)
  A daemon older than this mcu is refused (exit 1, naming both versions): upgrade it with
  mcu daemon restart. A dev build must match exactly. The `mcu daemon` commands work
  against any version.
  A --json error is {"error", "kind", "exit_code"}; "kind" says what to do next:
    ambiguous_port (add -p), no_such_port (see mcu ports), port_disconnected (wait for
    the reconnect), no_such_session (see mcu session list), bad_regex (fix --match or the
    pattern), usage (fix the command line; also an interrupt, "interrupted" or
    "aborted"), unreachable (exit 3: start the daemon),
    daemon_error (the daemon failed or refused; read "error")

HEALTH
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
                                   again with another --baud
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
    plot_undecodable=              per port: plot lines the daemon could not read, so
                                   they drew nothing (the sys rows say why)
    can_undecodable=               per port: !can lines that did not decode
    resets=                        per port: times the board's tick (!p, !ps, !can, !m @tick)
                                   went back, which a reset does; a sys row says when:
                                   "tick went back A -> B (target reset?)". Ticks in units
                                   other than ms can miss one or invent one, and a boot loop
                                   that always prints the same tick shows none
  disconnect_reason (--json, and in brackets above):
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
  mcu ports                       list attached ports (says so when there are none)
  mcu devices                     host serial devices: device, description, vid:pid, serial
  mcu attach socket://127.0.0.1:9900 --alias board [--baud N] [--eol none|lf|crlf]
                                  --alias names it (default: the device's basename, or
                                  "board" for a URL; an existing alias is retargeted, with
                                  a note); --baud default 115200; --eol what the port
                                  appends to every line it sends (default lf). Waits up to
                                  1 s for the open and prints "(connected)" or "not open:
                                  <OS error>" with a hint, exit 0 either way: read
                                  port.connected and port.disconnect_detail in --json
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
  mcu detach board                (an alias never contains '/')
  mcu release board               close the port so a flasher on the same UART can use it
                                  (any other program gets "busy" while it is attached);
                                  then `mcu reconnect board` opens it again and says whether
                                  it did, as attach does (it also skips a retry wait).
                                  Another alias waiting for the same device is released too
                                  ("also_released"), and stays so until its own reconnect

THE CORE LOOP (send, wait, query)
  mcu cmd "i2c rd 48 2"           send a monitor command, print its data ("ok" when it has
                                  none); ERR -> stderr, exit 1; no response -> exit 2
                                  ("timeout: no response to ... within N ms", then what the
                                  port did: sent nothing (power, wiring), sent bytes with no
                                  line ending (baud rate), or sent lines but has not
                                  answered as a monitor since the daemon started (none in
                                  the firmware: use send; or it hangs). --json: rx_lines,
                                  rx_bytes, ever_answered)
  mcu cmd ... --timeout 500 --retry-ms 500   --timeout: response wait in ms; --retry-ms
                                  keeps retrying `ERR 6 busy` for that long
  mcu send "boot 0"               write one raw line, no seq, no response wait (see
                                  PITFALLS); --json "line_id" is the stored tx row: pass
                                  it as --since-id to read the board's answer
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
  mcu wait --send "can tx 300 AABB" --match "301 AABB"   send then wait for the reply
                                  (an ERR or unanswered send: "send_failed", exit 1)
  --raw                           with wait/assert --send: write the line verbatim instead
                                  of as a monitor command (no seq, no response matching);
                                  refused without --send, as --eol is
  mcu wait --send "" --repeat-ms 50 --match "=>" --timeout 30000
      resend the line every 50 ms until it matches, to catch a bootloader's autoboot window
      start it BEFORE powering the target: writes to a disconnected port are counted, not fatal
  mcu lines --last-ms 5000 --chan event --match "1A3"    query the capture (the workhorse)
  mcu tail -f --chan debug        follow live output; exit 3 if the daemon stops under it,
                                  exit 1 at the subscriber cap ("too many subscribers")
  mcu -p board mark "starting test"   drop an annotation into the log (without -p it is
                                  the daemon's own row, which wait/assert -p skip)
  --eol none|lf|crlf              line ending for one send (cmd/send/wait/assert); the
                                  port's own setting applies when omitted. `--eol none`
                                  appends nothing, which is how a bare control character
                                  is sent: mcu send --eol none $'\\x03'   (Ctrl-C, bash)
                                  PowerShell: mcu send --eol none ([char]3)
                                  To a monitor, follow it with `mcu send ""` (a bare line
                                  end), or the next `cmd` starts with that byte and times out
  mcu break --ms 250              serial break (line held low), 1..2000 ms
  mcu sysrq b                     break, then one ASCII character with no terminator: Linux
                                  magic SysRq (b reboot, t tasks, w blocked tasks). Needs
                                  the target's kernel sysrq enabled and its console on
                                  this UART; one character only. On a monitor port, follow
                                  it with `mcu send ""`, as for `--eol none`
  `cmd` and `--send` take the monitor's own grammar, not the `mcu` sugar: a CAN frame is
  `can tx ID DATA [x][r]` (x = extended id, r = RTR), on bus 2 `can2 tx ...`. `--ext` is
  sugar only: `mcu can tx C0103 B400 --ext` sends `can tx C0103 B400 x`.

READING THE CAPTURE (lines, tail and log export)
  Windows: --last-ms N (0 to 10^15, back from the daemon's clock, or with an ended
    --session back from its newest line), --session NAME, and wall-clock bounds
    --from HH:MM[:SS[.mmm]] --to HH:MM[:SS[.mmm]]   today, local time; give the date for
    another day (2026-09-01T19:53:35); --from after --to is refused. Bounds intersect.
  Size: `lines` gives the newest --limit/-n (default 100; --limit 0 returns no rows, only
    `truncated`); `log export` gives EVERY row (--limit N = the newest N). tail takes -n.
    A text `log export` over more than one day puts the date before each line's time.
    A stderr note says when more rows exist (from tail only with --json).
  Polling: mcu lines --since-id N --limit 500   the next 500 rows ABOVE id N; when the note
    (or --json "truncated") says more exist, call again with the newest id returned
  Context: mcu lines --match "PANIC" -C 5   each match with 5 lines before and after it
    (-C/--context, at most 100): ">" starts a match, "--" parts groups. --chan, --no-data
    and the window choose those lines too, and --limit counts matches. --json rows carry
    "match" and "group". To page on with --since-id, continue from the --limit-th match
    (oldest first), not from the newest row, which is context. Refused without --match, and
    with --changes or --names
  Order: text is oldest first; `lines --json` is newest first (--order asc|desc overrides
    either); the JSONL of tail, log export and can dump is oldest first
  Filters: --chan debug|event|cmd|resp|sys|marker (repeat it for several channels),
    --match REGEX (matches the raw line, never the --decode text), --no-data (leaves out
    the plot and CAN data lines !p, !pd, !ps and !can, which bury a busy board's text; with
    --names a sample carrying a named field stays)
  mcu log export --csv -o run.csv   the window as CSV (time,id,ts,port,dir,chan,seq,raw);
    --csv refuses --json, --limit and --decode. -o FILE writes the file and prints a count
  Decoding plot samples (the readable timeline for a test run):
    --decode        render !ps/!p samples as named fields from the firmware's !pd definition:
                    "s0 state=CHARGING vbat=25.54V io=robot|relay|bat" (enum labels, bit-lane
                    names, units resolved; the !pd rows themselves are hidden)
    --changes       print a stream's sample only when a rendered field changed (implies --decode)
    --names a,b     render only these fields (implies --decode); a lane name selects its
                    whole group, so --changes then prints for the other lanes too; a name no
                    sample in the window carries is warned about on stderr
    --deadband vbus=1,imot=2   with --changes: a numeric move of V or less, counted from
                    the last value printed, is no change; a name that banded no rendered
                    number is warned about on stderr
                    Values show 6 significant digits, and --changes compares them as shown;
                    `mcu plot export` has them in full
  mcu log export --session run-3 --no-data --names state --changes
                                  the whole run's text and state changes
  mcu lines --last-ms 60000 --limit 5000 --no-data --names state,vbus --changes --deadband vbus=1
                                  the quiet view: firmware text plus state changes
                                  (--limit counts the samples read, so raise it)
  mcu lines --from 19:53:35 --to 19:54:00 --decode --names state,vbat
  mcu tail -f --no-data --names state --changes          the same, live. Without --names an
                                  analog value prints at nearly every sample, and without
                                  --no-data so does every CAN frame
  mcu lines --match "^!e"         firmware error notices: "!e plot 3 badarg def" means the
                                  monitor rejected plot stream 3; the stream never appears.
                                  "!e event p overflow": !p lines over 255 bytes are being
                                  cut at a space (trailing pairs lost). Later cut lines
                                  carry no notice; "!e event p overflow cut=<n>" ends the
                                  run with its count, at a !p that fits, a cut of another
                                  type, or 1 s with no cut. A cut keeping nothing past the
                                  type or a marker's @<tick> is not sent at all; a !p whose
                                  first pair does not fit arrives as "!p <tick>".
                                  "!e can bus <n> dropped": a frame for a bus above the
                                  build's MON_CAN_BUSES was dropped (sent once per init).
                                  "!e txdrop <n>": n monitor lines (plots, CAN, events,
                                  replies) did not fit the board's TX buffer and were lost
                                  since the previous such notice. The first comes right
                                  after the loss; while losses go on, one every 1 to 16 s.
                                  The firmware's own printf text is not counted
  Every --json row carries the decoded text in "decoded" (and in "raw") when decoding.

VERDICTS (one pass/fail answer instead of a log to read)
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
  PITFALL: --expect, --forbid and --match read the line as it came over the wire, not what
  --decode prints. `--forbid "state=FAULT"` always passes on a !ps stream, whose lines are
  "!ps 0 1234 3": match that form, or have the firmware print the state as text. A
  --decode --match query that finds no line says so on stderr.
  Live windows close as soon as every --expect is met; --min-window holds one open so
  --forbid covers it. With no --expect the whole window is used. --chan, --raw and --eol
  work as in wait; --allow-empty and --allow-dropped as in PITFALLS. At most 16 --expect
  and --forbid patterns in total. A pattern matches a line as captured or without its
  colour codes, so --forbid '^<err>' also sees a red "<err>" line.
  status (--json): pass (exit 0); fail, empty, incomplete (exit 1); "reason" says why.
  "disconnects": when a port was not open in the window ("expected": --expect-reset took it).
  "resets": times the board's tick went back in the window, so it may have restarted. It
  never changes the verdict (a PASS in text adds a note); to fail on one, also run
  mcu assert --chan sys --forbid "target reset" --allow-empty over the window.

SESSIONS (name a run, then query just that run)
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
  mcu session list [--limit N]    recent runs with their line counts ("auto" vs "named")
  --session boot-test             scopes lines, log export, plot export, can dump, assert
  mcu session export boot-test -o run.db         archive it as a standalone capture DB
  mcu session export boot-test --bundle -o run.zip   everything about the run: the .db, the
                                  lines as text, a CSV per plot stream, the CAN frames as CSV
                                  and as a candump log per port, and manifest.json (each plot
                                  column's unit; "lost": notices of lost lines, {} when none)
  mcu session delete boot-test --data -y         drop the label, and its lines with --data

DELETING CAPTURE (not recoverable)
  mcu purge (--session S | --before-days N | --id-from A --id-to B | --all) [--dry-run] [-y]
      the prompt shows the count; --dry-run only reports it; -y (--yes) skips the prompt;
      with no terminal on stdin and no -y it refuses before counting (see PITFALLS);
      it spans every port, so any -p is refused (exit 1)

PLOTS (numeric channels the firmware emits as `!p <tick> name=value`)
  mcu plot channels [--active 60] channels with unit, last value, age, count (-p: one board;
                                  --active S: only those seen in the last S seconds); at
                                  most 1000, the most recently sampled ("truncated": true
                                  and a stderr note when more exist)
  mcu plot export --last-ms 10000 [--names vbat,temp] -o run.csv [--wide]
      every channel without --names; CSV columns time,ts,tick_ms,sid,name,value,port,unit;
      -p PORT scopes it to one board; --wide gives one row per sample tick; --from/--to,
      --session bound it; --decode (enum labels, bit lanes as <channel>.<lane> columns),
      --changes with --decode (a row only when a value moved), --deadband vbat=0.05 with
      --changes (a smaller move is none); --json without -o: {"names", "format", "rows":
      [{"time", "ts", "tick_ms", "sid", "name", "value", "port", "unit"}, ...]} (--wide:
      time, ts, tick_ms, one key per channel, port); an enum label that is a decimal number
      (9600) comes back as a number
  mcu plotjuggler on [host:port] [--save]   mirror points to PlotJuggler's UDP Server; off
                                  stops, no args shows state; alias pj

BUS SUGAR (all wrap `cmd`)
  mcu can tx 1A3 DEADBEEF [--ext] [--bus 2] [--retry-ms 500]
  mcu can tx 1A3 --rtr 4          a remote frame asking for 4 bytes; takes no DATA
  mcu can dump --id 100 -f        decoded CAN frames, live; --bus N one controller; -n N
                                  newest frames (-n 0 -f: follow only); polls failing for
                                  30 s end it: exit 3 unreachable, 1 if it kept erroring
  mcu can dump -i 100 -i 200 --from 19:53 --to 19:54 --csv -o frames.csv
                                  -i/--id repeatable; --csv streams every matching frame
                                  (no -n, no follow); --candump instead writes the log
                                  can-utils, python-can and SavvyCAN read (one port, -p);
                                  --last-ms, --session bound it too;
                                  --to is refused with -f (--follow)
  mcu can ids [--session S]       which ids are on the bus: one line per port, bus and id
                                  with n= frames, period=, last= seen, age= and the newest
                                  data; an old age= is a node that went quiet. --bus,
                                  --last-ms, --from, --to narrow it; --json: {"ids": [...],
                                  "truncated"}, where can_id is decimal
  mcu can stat / mcu can filter all           both take --bus N
  DATA is hex, together or spaced (AABB or AA BB), two digits a byte: `1 2` is refused
  mcu i2c scan / mcu i2c rd 48 2 --reg 00 (wrrd) / mcu i2c wr 50 0011AA
  mcu spi xfer imu 00FF / mcu gpio set led 1 / mcu gpio get led / mcu adc read vbat

TYPICAL AGENT PATTERN
  1. mcu ports --json                         (which boards, and are they connected?)
  2. mcu -p board cmd "..." --json            (act; check "status": ok|err|timeout)
  3. mcu -p board wait --send "..." --match "..." --json   (send-and-wait for the effect;
                                              "status": match|timeout|send_failed)
  4. mcu -p board lines --last-ms N --no-data (inspect what happened, as text)
  5. mcu -p board assert --last-ms N --expect ... --forbid ...   (pass/fail on an exit code)

TIMING-CRITICAL WORK (anything faster than about 1 Hz)
  Every `mcu` call is a new process (about 200 ms). The daemon's REST API is the same
  thing without the start-up; two primitives:
    POST http://127.0.0.1:8558/send   {"port": "board", "line": "...", "eol": "none|lf|crlf"}
    GET  http://127.0.0.1:8558/lines?since_id=N&order=asc&limit=1000
         rows with id > N, oldest first; set N to the last id returned and repeat at once
         while "truncated" is true, so no row is skipped
  Check `mcu wait --repeat-ms` first: it runs a send-until-match loop inside the daemon.

DAEMON CONTROL
  mcu daemon status                  exit 0 running, 3 when nothing answers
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
                                     in-process simulator;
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
  mcu config path                    where the default config.toml lives
  env MCUSCOPE_DATA_DIR | MCUSCOPE_CONFIG_DIR | MCUSCOPE_CACHE_DIR name those directories
  mcu --install-completion / --show-completion   shell completion (only right after `mcu`)
"""


@app.command("ai-guide")
def ai_guide(ctx: typer.Context) -> None:
    """Print a compact usage guide written for an AI agent."""
    if settings_of(ctx).json_out:
        # SPEC 4: with --json every command prints exactly one JSON object, no prose.
        out_json({"guide": AI_GUIDE})
        return
    print(AI_GUIDE)


# -- entry point ----------------------------------------------------------------------


def _split_global_opts(argv: list[str], root: Any = None) -> tuple[list[str], list[str]]:
    """cli_argv.split_global_opts bound to this module's `app`, or its built tree `root`."""
    return cli_argv.split_global_opts(root or app, argv)


def _is_broken_pipe_exit(exc: BaseException) -> bool:
    """True when this SystemExit(1) is a library ending the process over a closed pipe.

    Two of them do, and neither is a failure of the command: click/typer catch EPIPE
    raised inside a command, swap stdout for a PacifyFlushWrapper and exit 1 (duck-typed,
    because typer vendors its own copy of click), and rich - which renders --help and
    every usage error - answers a broken pipe by devnulling stdout and raising
    SystemExit(1) from the handler, leaving the BrokenPipeError on the exception chain.
    """
    if type(sys.stdout).__name__ == "PacifyFlushWrapper":
        return True
    for _ in range(10):          # bounded: a __context__ chain can be circular
        # BrokenPipeError only, for the reason the dispatcher's OSError arm gives: any
        # OSError from anywhere in the command can land on this chain.
        if isinstance(exc, BrokenPipeError):
            return True
        if exc.__context__ is None:
            break
        exc = exc.__context__
    return False


def main(argv: list[str] | None = None) -> int:
    _stdio.widen_stdout_encoding()
    # Windows' closed-pipe EINVAL becomes BrokenPipeError at the stream, so rich, click and
    # every handler below recognise it. console_entry does this too; main() is also driven
    # directly (by the tests, and by `python -m`).
    _stdio.translate_closed_pipe_errors()
    guard_stdout()
    code = _dispatch(argv)
    # A command whose stdout could not be written has not done what it reported.
    if code == 0 and output_failed():
        code = 1
    # The interpreter flushes stdout during shutdown, and a closed pipe there prints
    # "Exception ignored ... BrokenPipeError" and exits 120 over whatever we returned.
    # Flushing here, where it can be handled, keeps the exit-code contract intact.
    # The command's code stands: a failing `mcu assert | head -1` stays 1.
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        _silence_stdout()
    except OSError as exc:
        _stdout_unwritable(exc)      # a no-op when the guard already reported it
        return code or 1
    return code


def _dispatch_error(msg: str, code: int, kind: str | None = None) -> int:
    """Report a failure the dispatcher itself caught, and answer with its exit code.

    Not die(): these arms are outside the command, so raising typer.Exit here would land
    nowhere. The --json half is the same promise die() keeps (SPEC 4: exactly one JSON
    object per command), which the usage-error arm honoured and these three did not.
    """
    err(msg)
    if json_mode():
        out_json(error_object(msg, code, kind))
    return code


def _mapped_exit(code: int) -> int:
    """Map a command's own exit code onto SPEC 4's 0/1/2/3."""
    # typer turns a Ctrl-C raised inside a command into Exit(130); SPEC 4 maps an
    # interrupt to 1. A -f follow catches its own and has already exited 0.
    if code == 130:
        return _dispatch_error("interrupted", 1)
    return code


def _dispatch(argv: list[str] | None = None) -> int:
    # With standalone_mode=False, click returns a command's `Exit` code as the call's
    # return value (rather than exiting), so capture it. Older clicks raise instead,
    # so the except clauses below cover both behaviors.
    if argv is None:
        argv = sys.argv[1:]
    # Resolved per invocation, not per process: main() is callable more than once (the
    # tests do), and a mode left over from the previous call is not this one's.
    set_json_mode(False)
    reset_output_state()
    if _stdio.stdout_was_closed():
        # The devnull repair would otherwise report every command a success (SPEC 4).
        _stdout_unwritable(OSError(errno.EBADF, "stdout was closed when mcu started"))
    try:
        # Inside the try: hoisting can itself reject the command line (a global option
        # with no value), and that exit has to land on the contract like any other.
        # The command tree is built once, for the hoisting and the run: about 13 ms each time.
        root = typer.main.get_command(app) if isinstance(app, typer.Typer) else app
        head, rest = _split_global_opts(argv, root)
        if cli_argv.wants_json(head):
            # Set the mode here, not only in the group callback: an eager option
            # (--version) and every error raised before the callback runs (a bad global
            # option, an unknown command) still owe --json its one object.
            set_json_mode(True)
        argv = head + rest
        rv = root(args=argv, standalone_mode=False)
        # click returns a command's Exit code here rather than raising it, so both this
        # and the arm below go through _mapped_exit.
        return _mapped_exit(rv if isinstance(rv, int) else 0)
    except EXIT_EXCEPTIONS as exc:
        return _mapped_exit(int(getattr(exc, "exit_code", 0) or 0))
    except USAGE_ERRORS as exc:
        try:
            exc.show()
        except OSError:
            _silence_stderr()        # a closed or full stderr must not own the exit code (120)
        if json_mode():
            # SPEC 4 promises exactly one JSON object per command, and click writes its
            # usage message to stderr only; without this, --json got nothing on stdout.
            out_json(error_object(exc.format_message(), 1, "usage"))
        return 1
    except ABORT_EXCEPTIONS:
        return _dispatch_error("aborted", 1)
    except OSError as exc:
        # `mcu tail | head` closes the pipe early. That is the reader's normal exit, not
        # our failure, so report success (or the verdict a command had reached before it
        # printed: `mcu assert | head -1` must not turn a FAIL into 0) - and redirect stdout
        # to devnull first, because the interpreter flushes it during shutdown and would
        # print its own
        # "Exception ignored ... BrokenPipeError" and exit 120 over the top of us.
        # Any other OSError is a real failure and keeps going to the crash handler - which
        # is why this arm is BrokenPipeError alone: it sees errors from the whole program,
        # and reading any Windows EINVAL here made a bad path, a socket operation or a
        # serial URL exit 0. The streams themselves translate the one case that qualifies.
        if not isinstance(exc, BrokenPipeError):
            if output_failed():
                return decided_code() or 1   # our own stdout refused a write; already reported
            raise
        _silence_stdout()
        return decided_code()
    except KeyboardInterrupt:
        return _dispatch_error("interrupted", 1)
    except (KeyError, IndexError, BadFieldError) as exc:
        # A daemon response we index directly but that does not have the shape we index it
        # with (version skew, a proxy, the wrong port): a missing key or a short list.
        # Every command indexed body["..."] unguarded, so this reached the user as a rich
        # traceback instead of an exit code.
        #
        # TypeError is deliberately NOT here (review class 18): it is the shape a genuine
        # CLI bug takes, and catching it blamed the daemon for our own defect and replaced
        # the crash log with "unexpected response from daemon". The bodies whose *type* can
        # be wrong go through _list_field, which says the same thing at the point of use.
        return _dispatch_error(f"unexpected response from daemon: {exc}", 1, "daemon_error")
    except SystemExit as exc:  # e.g. --help
        code = int(exc.code) if isinstance(exc.code, int) else 0
        # `mcu lines | head` is not a failure, so a library's own answer to EPIPE is
        # translated back to what the command had reached, 0 when it had reached nothing.
        return decided_code() if code == 1 and _is_broken_pipe_exit(exc) else code


def console_entry() -> int:
    """Console-script entry: repaired std streams plus a crash-file backstop."""
    import gc

    # A run allocates about 40k objects it keeps to the end, so collecting them finds
    # nothing: fewer collections while it runs (a long follow still collects), and none of
    # the interpreter's own at exit.
    gc.set_threshold(50_000, 20, 100)
    try:
        return _stdio.console_entry(main, "mcu", reports_closed_stdout=True)
    finally:
        gc.freeze()


if __name__ == "__main__":
    raise SystemExit(console_entry())
