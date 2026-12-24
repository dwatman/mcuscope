"""Daemon lifecycle for the `mcu daemon` subcommands: spawn, readiness, pid record, stop.

The commands themselves (typer wiring, output) stay in cli.py; this module holds the
machinery that decides whether a daemon is running, writes and tidies the pid record,
abandons one that never came up, and stops one however it was started. The daemon's own
side of the pid record lives in pidfile.py.
"""

from __future__ import annotations

import contextlib
import dataclasses
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from .cli_client import (
    HUNG,
    START_ID_HEADER,
    VERSION_HEADER,
    Client,
    Settings,
    bypasses_proxy,
    config_file,
    die_bad_url,
    resolve_url,
    server_url,
)
from .cli_output import decimal_float, die, die_daemon, err, one_line, out_json
from .dirs import private_opener


def _host_port(s: Settings) -> tuple[str, int]:
    try:
        parsed = urlsplit(s.url)
        return parsed.hostname or "127.0.0.1", parsed.port or 8558
    except ValueError as exc:
        # An unterminated IPv6 literal, or a non-numeric port: urlsplit and .port both raise.
        die_bad_url(s.url, exc)


def require_bindable(s: Settings) -> None:
    """Refuse an address `daemon start` could not serve and then find: anything but
    http://HOST:PORT. The daemon came up on the default address in its place, and the start
    then waited out its timeout and stopped it."""
    try:
        parsed = urlsplit(s.url)
        ok = (parsed.scheme == "http" and parsed.hostname and parsed.port
              and not (parsed.path or parsed.query or parsed.fragment))
    except ValueError as exc:
        die_bad_url(s.url, exc)
    if not ok:
        die_bad_url(s.url, ValueError("a daemon is started at http://HOST:PORT"))


def _pid_file(s: Settings) -> str:
    """Path of the pid record for the daemon at `s.url` (see pidfile.py).

    Resolving it creates the data directory, which can fail (a read-only home, an
    XDG_DATA_HOME that is a file or a dangling symlink). pidfile.claim wraps the same call;
    both CLI call sites did not, so it escaped the SPEC 4 exit-code contract as a traceback
    - on `daemon start` after the child had already been spawned.
    """
    from .pidfile import pid_file_path

    host, port = _host_port(s)
    try:
        # Keyed by the host the daemon binds (the config's `0.0.0.0`), as it claims it.
        return pid_file_path(s.bind_host or host, port)
    except OSError as exc:
        die(f"cannot use the daemon pid file: {exc}", 1)
    raise AssertionError("unreachable")  # for type-checkers; die() always raises


def _stderr_log_path(pid_path: str) -> str:
    """Where a spawned daemon's stderr goes: the pid record's name with `.err`, appended to
    by every start (a truncating open by a start that loses the bind race would wipe the
    winner's file). Keyed by host:port like the record."""
    base = pid_path[:-4] if pid_path.endswith(".pid") else pid_path
    return base + ".err"


def _open_append(path: str) -> Any:
    """`open(path, "ab")` whose appends hold in a child that inherits the handle.

    On POSIX O_APPEND lives on the shared open file description. Windows' CRT emulates it
    in the opening process only, so a spawned daemon would write at its own offset, over a
    racing start's lines; a handle opened with FILE_APPEND_DATA alone appends in every
    process that holds it. FILE_READ_ATTRIBUTES is what os.fstat needs (the caller reads
    the size to know where this start's lines begin); it grants no write.
    """
    if sys.platform != "win32":
        return open(path, "ab", opener=private_opener)  # noqa: SIM115  (closed after the spawn)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE)
    file_append_data, read_attributes, synchronize = 0x0004, 0x0080, 0x00100000
    share_all = 0x1 | 0x2 | 0x4          # read, write, delete: as a CRT open shares
    open_always, file_attribute_normal = 4, 0x80
    handle = k32.CreateFileW(path, file_append_data | read_attributes | synchronize,
                             share_all, None, open_always, file_attribute_normal, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    fd = msvcrt.open_osfhandle(handle, os.O_APPEND | getattr(os, "O_BINARY", 0))
    return open(fd, "ab")  # noqa: SIM115


def _stderr_lines(err_path: str | None, start: int = 0) -> list[str]:
    """What the daemon wrote to its stderr file from byte `start` (where this start's child
    began appending); [] if nothing can be read."""
    if not err_path:
        return []
    try:
        with open(err_path, "rb") as fh:
            fh.seek(start)
            return fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


# store.INDEX_BUILD_NOTICE and INDEX_BUILT_NOTICE, which the store logs around the index
# build an older capture needs before the daemon answers. Copied, not imported: store.py
# is heavy for the CLI. A test holds them equal.
INDEX_BUILD_NOTICE = "building index"
INDEX_BUILT_NOTICE = "built index"
# The whole lines store.Store.start logs, so a warning quoting a db_path that contains the
# words cannot pass for a notice. The greedy path takes the last ": <notice> ".
_INDEX_BUILD_LINE = re.compile(
    rf"^capture .*: {re.escape(INDEX_BUILD_NOTICE)} (.+) once \(about [^)]*\)$")
_INDEX_BUILT_LINE = re.compile(rf"^capture .*: {re.escape(INDEX_BUILT_NOTICE)} .+ in [0-9.]+ s$")
# How long `daemon start` waits on a build past its --timeout before giving up on it.
INDEX_BUILD_CEILING_S = 600.0


def _index_build(err_path: str | None, start: int = 0) -> tuple[str | None, bool]:
    """(the index names the daemon's stderr says it is building, None if it says nothing
    of a build; whether a later line says the build finished). Other warnings can follow
    either notice, so each is matched anywhere in the lines, never only at the end."""
    names, built = None, False
    for line in _stderr_lines(err_path, start):
        if m := _INDEX_BUILD_LINE.match(line):
            names = m.group(1)
        elif _INDEX_BUILT_LINE.match(line):
            built = True
    return names, built


def _stderr_tail(err_path: str | None, n: int = 10, start: int = 0) -> str:
    """The last `n` lines the daemon wrote to its stderr file from byte `start` (where this
    start's child began appending), for a start that failed; "" if none."""
    lines = _stderr_lines(err_path, start)
    if not lines:
        return ""
    k = min(n, len(lines))
    return f"\nlast {k} line{'s' if k != 1 else ''} of {err_path}:\n" + "\n".join(lines[-n:])


def _start_timeout_default() -> float:
    """Readiness wait for `daemon start`, overridable from the environment.

    Three seconds was optimistic: opening a multi-gigabyte capture, or a first run on a
    cold or network filesystem, can take longer, and the old code called that a failure.
    """
    raw = os.environ.get("MCUSCOPE_START_TIMEOUT")
    if raw:
        wait_s = decimal_float(raw)   # not float(): "nan" skipped the wait, "٣" read as 3
        if wait_s is not None:
            return max(wait_s, 0.5)
        err(f"warning: MCUSCOPE_START_TIMEOUT={raw!r} is not a number of seconds; "
            "using 20")
    return 20.0


# The function, not its value: click calls a callable default at invocation, so
# MCUSCOPE_START_TIMEOUT is read per `daemon start` rather than frozen at import. It was
# fixed for the life of the interpreter, which is not what an environment variable means
# (and is how the tests drive two runs in one process).
DAEMON_START_TIMEOUT_S = _start_timeout_default
# How long `daemon stop` waits for the daemon to exit after a clean stop request
# (POST /shutdown, or the SIGTERM fallback on POSIX). Graceful shutdown itself is
# capped at 5 s of in-flight requests (daemon.GRACEFUL_SHUTDOWN_S), then the port teardown
# and 5.5 s for the last writes (store.STOP_FLUSH_S): 11.7 s measured with the capture locked.
DAEMON_STOP_GRACE_S = 15.0

_STATUS_BODY_KEYS = {"version", "uptime_s", "ports"}


def _is_status_body(body: Any) -> bool:
    """True if `body` looks like a genuine mcuscoped /status response.

    `uptime_s` is type-checked, not merely present: it goes straight into a format
    specifier, and a responder sending null for it raised TypeError at the user. Newer
    fields (`pid`, `write_errors`) stay optional so an older daemon still qualifies.
    """
    if not (isinstance(body, dict) and _STATUS_BODY_KEYS <= body.keys()):
        return False
    return isinstance(body["uptime_s"], (int, float)) and not isinstance(body["uptime_s"], bool)


def _status_or_refusal(
    s: Settings, timeout: float = 2.0, refuse_hung: bool = False,
) -> tuple[dict[str, Any] | None, tuple[int, str] | None, str | None]:
    """The /status body, the daemon's own guard refusal (code, message) when it answered
    with one, and the start id it echoes (None without one).

    The guard answering (token, Host, lockout) means the daemon is running, which every
    caller but one reads as a refusal to report. `daemon start`'s post-spawn readiness wait
    reads it, and the id it carries, to decide whether the daemon it started is up.
    `refuse_hung` as for _status_body.
    """
    code, body, headers = Client(s).probe_status("GET", "/status", timeout=timeout)
    if code == HUNG and refuse_hung:
        _refuse_hung(s)
    start_id = headers.get(START_ID_HEADER)
    if code in (401, 403, 429) and isinstance(body, dict) and isinstance(body.get("error"), str):
        return None, (code, body["error"]), start_id
    return (body if _is_status_body(body) else None), None, start_id


def _refuse_hung(s: Settings) -> None:
    """Exit 1 naming a daemon that accepts connections and does not answer.

    Read as absent, it sent the user to start a second one, which failed on the capture lock.
    """
    from .pidfile import pid_running, read_pid_record

    pid = read_pid_record(_pid_file(s))
    named = (f"; if it stays that way, end its process (pid {pid})"
             if pid is not None and pid_running(pid) else "")
    die_daemon(f"the daemon at {s.url} accepted the request but stopped answering{named}")


def _status_body(
    s: Settings, timeout: float = 2.0, refuse_hung: bool = False,
) -> dict[str, Any] | None:
    """The daemon's /status body, or None if nothing at `s.url` is mcuscoped.

    A reachable URL that answers with something else (a stray service, a proxy, a stale
    process on the port) counts as "not running" rather than crashing on non-JSON or on
    missing keys. Shared by every `mcu daemon` subcommand so they agree on what "running"
    means. `refuse_hung` exits 1 on a peer that accepts and never answers, for a caller that
    would act on "not running"; a stop waiting for silence reads it as None.
    """
    body, refusal, _ = _status_or_refusal(s, timeout, refuse_hung)
    if refusal is not None:
        # It is running, and reading this as absent would spawn a second daemon that dies
        # on the port.
        code, message = refusal
        die_daemon(f"daemon at {s.url} refused the request (HTTP {code}): {message}")
    return body


def _remove_pid_record(pid_path: str, pid: int) -> None:
    """Remove the pid record only while it still names `pid`.

    Between writing a record and giving up on the process it names, another daemon can
    have claimed the same host:port record (pidfile.claim). Removing that one leaves a
    live daemon with nothing addressing it, which is exactly the unstoppable-daemon
    state this whole path exists to avoid. pidfile.remove_record_if also puts back a
    record written between its read and its removal.
    """
    from .pidfile import remove_record_if

    remove_record_if(pid_path, pid, note_prefix="warning: ")


def _write_pid_record(pid_path: str, pid: int) -> bool:
    """Record `pid` at `pid_path`; False when another record is there and not stale.

    pidfile.claim's rule, applied to the CLI's own write: a record naming a *running*
    process is never overwritten here (the one exception is _record_own_daemon), because
    overwriting lets the loser of a start race take the winner's record (see pidfile's
    module docstring). A stale record is taken only while it still names the dead pid, and
    the write itself is create-if-absent, so a record written after the read (a winner's
    rewrite) is never replaced. Raises OSError like the write it wraps.
    """
    from .pidfile import create_record, pid_running, read_pid_record, remove_record_if

    existing = read_pid_record(pid_path)
    if existing == pid:
        return True
    if existing is not None:
        if pid_running(existing):
            return False
        remove_record_if(pid_path, existing, note_prefix="warning: ")
    return create_record(pid_path, pid)


def _replace_pid_record(pid_path: str, pid: int) -> None:
    """Write `pid` to the record, whatever it named. Raises OSError like the write."""
    from .config import replace_atomic

    # Atomically: a plain open("w") truncates first, and a concurrent `daemon stop` reading
    # at that instant would see an empty file, call it corrupt and delete it. The temp name
    # carries our pid so two concurrent starts do not write each other's bytes.
    tmp_path = f"{pid_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="", opener=private_opener) as fh:
            fh.write(str(pid))
        replace_atomic(tmp_path, pid_path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)   # do not leave the half-written .tmp lying beside it
        raise


def _record_own_daemon(pid_path: str, pid: int, serving: int | None) -> None:
    """Make the record name the daemon this start spawned, once its answer carried this
    start's id.

    Two racing starts can both read "no record" and both write, so the loser's record can
    land last, and its reap then removes it: the winner ran unrecorded, and off loopback
    (where /shutdown is refused) `daemon stop` could not stop it. The id proves the serving
    daemon is this start's, so overwriting another pid here cannot take a live daemon's
    record. A record naming the daemon itself (`serving`, its own claim) is left as it is.
    """
    from .pidfile import read_pid_record

    recorded = read_pid_record(pid_path)
    if recorded == pid or (serving is not None and recorded == serving):
        return
    try:
        _replace_pid_record(pid_path, pid)
    except OSError as exc:
        err(f"warning: could not write the pid file {pid_path}: {exc}")
        return
    if recorded is not None:
        err(f"note: {pid_path} named pid {recorded}; it now names this start's pid {pid}")


def _stop_child(proc: subprocess.Popen[Any]) -> bool:
    """Terminate a child `daemon start` spawned, kill it if it outlives DAEMON_STOP_GRACE_S
    (a serving daemon's SIGTERM runs the graceful shutdown), and wait; True once it exited.

    On Windows `proc` may be the venv launcher. Terminating it closes the launcher's
    kill-on-close job, which ends the interpreter too (a Windows-only test pins that).
    """
    for stop in (proc.terminate, proc.kill):
        with contextlib.suppress(OSError):
            stop()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=DAEMON_STOP_GRACE_S)
            return True
    return False


def _reap_losing_start(
    proc: subprocess.Popen[Any], pid_path: str, err_path: str | None, err_start: int,
) -> str:
    """Stop the child of a start whose URL answers without its start id; the suffix for
    its failure message.

    At once: a child still starting (inside the capture lock's retry, or not yet there)
    takes the lock and the port as soon as the winner stops, and every second spent
    waiting is a second it can do so.
    """
    note = ""
    if proc.poll() is None:
        if not _stop_child(proc):
            # Its pid record stays, so it remains addressable.
            return (f"; this start's own process (pid {proc.pid}) is still running and "
                    f"could not be stopped (pid file {pid_path})"
                    f"{_stderr_tail(err_path, start=err_start)}")
        note = f"; stopped this start's own process (pid {proc.pid})"
    # The record this start wrote, if the winner's was not there yet; only while it still
    # names the child, so the winner's own record is left alone.
    _remove_pid_record(pid_path, proc.pid)
    return note + _stderr_tail(err_path, start=err_start)


def _start_failure(pid_path: str, err_path: str | None, err_start: int) -> str:
    """Why a start failed, to end its message with: what the daemon wrote to its stderr file,
    or that the disk is full, which leaves that file empty."""
    tail = _stderr_tail(err_path, start=err_start)
    if tail:
        return tail
    from .store import DISK_FULL_ADVICE, _disk_free  # heavy: only here

    with contextlib.suppress(OSError):
        if _disk_free(err_path or pid_path) < 1 << 20:
            return (f"; the disk that holds {os.path.dirname(pid_path)} is full: "
                    f"{DISK_FULL_ADVICE}")
    return ""


def _abandon_daemon(
    proc: subprocess.Popen[Any], pid_path: str, s: Settings, wait_s: float,
    err_path: str | None = None, err_start: int = 0,
) -> None:
    """Deal with a spawned daemon that never answered, then exit 1. Never returns.

    The old failure path deleted the pid file and left the process running, so a daemon
    that was merely slow became one nothing could stop: `daemon status` reported it up and
    `daemon stop` said "no pid file". Either the child goes away, or its pid record stays
    and the message names the pid.
    """
    exited = proc.poll()
    if exited is not None:
        _remove_pid_record(pid_path, proc.pid)
        die_daemon(f"mcuscoped exited with status {exited} without answering at {s.url}"
                   f"{_start_failure(pid_path, err_path, err_start)}")
    if _stop_child(proc):
        _remove_pid_record(pid_path, proc.pid)
        die_daemon(f"mcuscoped did not come up at {s.url} within {wait_s:g}s; stopped it "
                   f"(raise --timeout if it just needs longer)"
                   f"{_start_failure(pid_path, err_path, err_start)}")
    # Could not be stopped: keep the pid record so it stays addressable, and say so.
    die_daemon(f"mcuscoped did not come up at {s.url} within {wait_s:g}s and could not be "
               f"stopped; it is still running as pid {proc.pid} (pid file {pid_path})")


def _status_pid(body: dict[str, Any], key: str) -> int | None:
    value = body.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _serving_pids(body: dict[str, Any]) -> set[int]:
    """The pids that are the daemon answering /status: its own `pid`, and on Windows its
    `ppid`, the venv launcher shim `daemon start` spawned and recorded. Empty for a daemon
    that reports neither (pre 0.1.2 has no `pid`, pre 0.5.0 no `ppid`).

    Only ever compared with a local pid, never signalled on its own: it may be another
    machine's (a remote --url, a tunnelled loopback port).
    """
    pids = {_status_pid(body, "pid")}
    if sys.platform == "win32":
        pids.add(_status_pid(body, "ppid"))
    pids.discard(None)
    return pids  # type: ignore[return-value]


# A file's time comes from a coarser clock than time.time() and can lag it by a tick. Kept
# far below the time a daemon takes to come up, so a config written just before the start
# does not count as changed after it.
MTIME_SLACK_S = 0.05


@dataclasses.dataclass
class Running:
    """A daemon that a live pid record in the data dir names."""

    s: Settings                     # how to reach it
    pid: int
    body: dict[str, Any] | None     # its /status; None when it refused to answer or hung
    # When it started, by this machine's clock: a step of the clock moves both sides of its
    # uptime_s alike.
    started: float | None = None

    def _path(self, key: str) -> str | None:
        """A path it reports. An absolute one only: a 0.4.0 daemon's relative one is relative
        to a directory this process does not know."""
        path = (self.body or {}).get(key)
        return path if isinstance(path, str) and os.path.isabs(path) else None

    def uses(self, key: str, path: str | None) -> bool:
        """Whether the file `key` of its /status names is `path`."""
        mine = self._path(key)
        return mine is not None and path is not None and (
            os.path.normcase(os.path.realpath(mine)) == os.path.normcase(os.path.realpath(path)))

    def started_before_change(self, path: str) -> bool:
        """Whether the file `path` was written after this daemon started. If not, its address
        differs from the file's for another reason: a --port given by hand."""
        try:
            changed = os.stat(path).st_mtime
        except OSError:
            return False
        return self.started is not None and changed > self.started - MTIME_SLACK_S

    def as_json(self) -> dict[str, Any]:
        return {"url": self.s.url, "pid": self.pid, "config_path": self._path("config_path")}

    def named(self) -> str:
        config = self._path("config_path")
        return f"{self.s.url} (pid {self.pid}{f', config {config}' if config else ''})"


@dataclasses.dataclass
class Elsewhere:
    """The daemons of this data dir that run at another address than the one asked for."""

    found: list[Running]
    # The one that runs on this config file, when it is certain which one that is and the
    # file was changed after it started.
    ours: Running | None

    def named(self) -> str:
        return ", ".join(r.named() for r in self.found)


_PID_FILE_NAME = re.compile(r"mcuscoped-(.+)-([0-9]{1,5})\.pid")


def _of_this_machine(host: str) -> bool:
    """Whether every address of `host` is one of this machine's, which alone can be bound."""
    try:
        infos = socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)
        for family, kind, proto, _, addr in infos:
            with socket.socket(family, kind, proto) as probe:
                probe.bind(addr)
    except (OSError, UnicodeError):     # UnicodeError: a name IDNA cannot encode
        return False
    return bool(infos)


def _running_daemons(s: Settings) -> list[Running]:
    """Every daemon but the one at `s.url` that a live pid record in the data dir names.

    A record alone proves nothing, since its pid can be another process's by now: the address
    in its name must answer as mcuscoped, and name that pid as its own (_serving_pids). One
    that answers with a refusal or not at all is listed without a body.

    The probe carries the token, so it goes only to an address of this machine, past any proxy.
    """
    from .dirs import user_dir
    from .pidfile import pid_running, read_pid_record

    data_dir = user_dir("data")
    try:
        names = sorted(os.listdir(data_dir))
    except OSError:
        return []
    out = []
    for name in names:
        m = _PID_FILE_NAME.fullmatch(name)
        pid = read_pid_record(os.path.join(data_dir, name)) if m else None
        if m is None or pid is None or not pid_running(pid):
            continue
        host = m[1]
        with contextlib.suppress(ValueError):   # pid_file_path wrote an IPv6 `:` as `-`
            host = str(ipaddress.IPv6Address(host.replace("-", ":")))
        there = dataclasses.replace(s, url=server_url(host, int(m[2])), bind_host=host,
                                    direct=True)
        if there.url == s.url or not (bypasses_proxy(there.url) or _of_this_machine(host)):
            continue
        code, body, headers = Client(there).probe_status("GET", "/status")
        now = time.time()
        if _is_status_body(body):
            if pid in _serving_pids(body):
                out.append(Running(there, pid, body, now - body["uptime_s"]))
        elif code == HUNG or VERSION_HEADER in headers:
            out.append(Running(there, pid, None))
    return out


def running_elsewhere(s: Settings, config: str | None = None) -> Elsewhere:
    """What runs when nothing answers at `s.url`, an address that came from the config
    (`config`, as for config_file): its [server] may have been changed since the daemon started.

    Several daemons on different configs can share a data dir, so `ours` is one whose /status
    names this config file, and only while no other could be it as well.
    """
    path = config_file(config)
    found = _running_daemons(s)
    mine = [r for r in found if r.uses("config_path", path)]
    unsure = any(r.body is None for r in found)
    certain = len(mine) == 1 and not unsure and mine[0].started_before_change(path)
    return Elsewhere(found, mine[0] if certain else None)


def _answers(s: Settings) -> bool:
    code, body, _ = Client(s).probe_status("GET", "/status", timeout=5.0)
    return code == HUNG or code in (401, 403, 429) or _is_status_body(body)


def daemon_elsewhere(
    s: Settings, restarting: bool = False, config: str | None = None,
) -> Settings | None:
    """The daemon `mcu daemon stop`/`restart` is to act on when it is not at `s.url`; None to
    go on with `s.url`. Exits 1 naming what runs when it cannot tell which is meant.
    `config` is the file `restart --config` names: with nothing at `s.url`, the daemon looked
    for is that file's, not the default config's.

    Never for an address from --url or MCUSCOPE_URL, which names one daemon and no other.
    """
    if s.url_from not in ("config", "default"):
        return None
    if _answers(s):
        return None
    if config is not None:
        url, url_from, bind_host = resolve_url(None, config, strict=True)
        if url != s.url:
            s = dataclasses.replace(s, url=url, url_from=url_from, bind_host=bind_host)
            if _answers(s):
                return None     # where the start will find it, and refuse
    elsewhere = running_elsewhere(s, config)
    if elsewhere.ours is not None:
        err(f"note: nothing answers at {s.url}; this config's daemon is running at "
            f"{elsewhere.ours.named()}")
        return elsewhere.ours.s
    if not elsewhere.found or (restarting and not _may_hold_capture(elsewhere.found, config)):
        return None
    or_start = ", or start this config's with 'mcu daemon start'" if restarting else ""
    die_daemon(f"no daemon is running at {s.url}, and it is not certain that one of these is "
               f"meant, so nothing was stopped: {elsewhere.named()}. Stop one with "
               f"'mcu --url URL daemon stop'{or_start}")


def _may_hold_capture(found: list[Running], config: str | None) -> bool:
    """Whether one of `found` runs on this config file or its capture, or did not say: the
    daemon a restart would start could then not open that capture."""
    from .config import ConfigError, load_config, resolve_db_path

    path = config_file(config)
    try:
        capture = resolve_db_path(load_config(path, warnings=[]))
    except ConfigError:
        capture = None
    return any(r.body is None or r.uses("config_path", path) or r.uses("db_path", capture)
               for r in found)


def _stop_running_daemon(
    s: Settings, body: dict[str, Any], pid_path: str | None = None,
    recorded: int | None = None, restarting: bool = False,
) -> None:
    """Stop the daemon whose /status `body` answered at `s.url`, then report; dies on any
    failure.

    `recorded` is the pid the local record at `pid_path` names. It is signalled or waited
    on only when `body` corroborates it (_serving_pids): a crashed daemon's record can name
    a recycled pid while another daemon, local or tunnelled, serves the URL. Otherwise POST
    /shutdown is the whole of it, judged on /status going quiet. The tidy-up removes the
    record only while it still names `recorded` (see _remove_pid_record).

    A record corroborated only as the daemon's `ppid` names its parent, which is a launcher
    shim only by assumption: the stop is judged on /status going quiet, and the parent is
    signalled only if /status still names it after the grace. `restarting` (`daemon
    restart`) reports nothing and then waits, without signalling, for that parent to exit:
    /status goes quiet before the daemon releases its capture lock, which the new one needs.
    """
    pid = recorded if recorded is not None and recorded in _serving_pids(body) else None
    parent_only = pid is not None and pid != _status_pid(body, "pid")
    named = f"pid {pid}" if pid is not None else s.url
    stopped = _request_shutdown(s) and _wait_daemon_gone(
        s, None if parent_only else pid, DAEMON_STOP_GRACE_S)
    if not stopped and parent_only:
        # Asked again at the moment of signalling: the daemon may have gone meanwhile, and
        # the parent of a daemon that has gone is not ours to kill.
        current = _status_body(s, timeout=1.0)
        if current is None:
            stopped = True
        elif pid not in _serving_pids(current):
            pid = None
    if not stopped:
        if pid is None:
            why = ("no local pid record names it" if recorded is None else
                   f"its pid record {pid_path} names pid {recorded}, which is not the "
                   "process serving it")
            die_daemon(f"the daemon at {s.url} did not stop on a shutdown request, and {why}, so "
                       "no process was signalled; stop it where it runs")
        # No POST /shutdown (older daemon), or it accepted and then failed to exit.
        try:
            _signal_daemon_stop(pid)
        except (ProcessLookupError, OSError) as exc:
            if pid_path is not None:
                _remove_pid_record(pid_path, pid)
            die_daemon(f"could not stop pid {pid}: {exc}")
        if not _wait_pid_gone(pid, DAEMON_STOP_GRACE_S):
            die_daemon(f"pid {pid} did not exit within {DAEMON_STOP_GRACE_S:g}s")
    # The daemon removes its own record when it owns one; this covers the launcher-pid
    # record it refused to clobber, and a stale record naming another process. Through
    # _remove_pid_record, so a record a *new* daemon claimed for this host:port between
    # the stop and here is left alone rather than deleted out from under it.
    if pid_path is not None and recorded is not None:
        _remove_pid_record(pid_path, recorded)
    if restarting and parent_only and pid is not None:
        # A shim exits once its child has; a parent that is not one never does, and the
        # start then goes ahead as it would have without the wait.
        _wait_pid_gone(pid, DAEMON_STOP_GRACE_S)
    # Belt and braces for the shim case: if something still answers, the recorded pid
    # was not the daemon and the kill did not propagate. Say so rather than lie.
    if _status_body(s, timeout=1.0) is not None:
        die_daemon(f"a process is still answering at {s.url} after stopping {named}; "
                   "the daemon runs under a different pid - stop it from the process list")
    if restarting:      # `daemon restart` reports once, for the start
        return
    if s.json_out:
        out_json({"ok": True, "pid": pid})
    elif pid is not None:
        print(f"stopped mcuscoped ({named})")
    elif recorded is None:
        print(f"stopped mcuscoped at {s.url} (no local pid record: asked it to shut down, "
              "signalled nothing)")
    else:
        print(f"stopped mcuscoped at {s.url} (its pid record named pid {recorded}, not the "
              "serving process: asked it to shut down, signalled nothing)")


def _wait_daemon_gone(s: Settings, pid: int | None, timeout_s: float) -> bool:
    """True once the daemon is gone: judged by `pid`, the daemon's own corroborated pid,
    where one is known, else by /status."""
    if pid is not None:
        return _wait_pid_gone(pid, timeout_s)
    deadline = time.monotonic() + timeout_s
    while _status_body(s, timeout=1.0) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _request_shutdown(s: Settings) -> bool:
    """True if the daemon accepted POST /shutdown (graceful stop on every platform).

    The endpoint exists because Windows has no graceful *signal* that crosses console
    boundaries (see _signal_daemon_stop); a REST call reaches the daemon no matter how
    it was launched. Absent on pre-0.1.2 daemons, which answer with an error envelope.
    """
    body = Client(s).probe("POST", "/shutdown")
    return isinstance(body, dict) and body.get("ok") is True


def _wait_pid_gone(pid: int, timeout_s: float) -> bool:
    """Wait for `pid` to exit; True once it is gone. Probes without signalling: on
    Windows any real os.kill probe is destructive (see pidfile.pid_running)."""
    from .pidfile import pid_running

    deadline = time.monotonic() + timeout_s
    while pid_running(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _signal_daemon_stop(pid: int) -> None:
    """Fallback stop for a daemon without POST /shutdown, or one that failed to exit.

    On POSIX SIGTERM is graceful (uvicorn runs the lifespan). On Windows os.kill is
    TerminateProcess and the console ctrl events cannot reach a detached daemon, so
    POST /shutdown is the graceful stop there and this is the hard last resort.
    """
    os.kill(pid, signal.SIGTERM)


class PortRestore:
    """The ports `mcu daemon restart` found attached, and putting them back.

    A runtime attachment lives in the daemon alone (SPEC 3.3), so a restart lost every port
    attached by hand and the run it was recording. The config's own autoconnect ports are left
    to it: an edited entry is what a restart is there to apply. An entry that was removed reads
    like a port attached by hand, so that one is attached again.
    """

    def __init__(self, s: Settings) -> None:
        ports = _listed_ports(s)
        self.ports = [pt for pt in ports or [] if pt.get("alias")]
        if ports is None:
            err("warning: could not read which ports are attached, so none is attached again and "
                "a released one the config names is opened; check 'mcu ports' after the restart")
        self.failed: list[dict[str, Any]] = []
        # Read before the stop, while the boards are where they were.
        body = Client(s).probe("GET", "/devices") if self.ports else None
        listed = body.get("devices") if isinstance(body, dict) else None
        self._devices = [d for d in listed if isinstance(d, dict)] \
            if isinstance(listed, list) else []
        self._names = {str(pt["alias"]): self._names_of(pt) for pt in self.ports}

    def _names_of(self, pt: dict[str, Any]) -> set[str]:
        """Every name for the board or port a /ports entry is bound to. Where a serial number
        last connected is not one: another board can have that name by now."""
        from .config import device_names  # imports tomlkit: not for every command

        serial = pt.get("serial_number")
        names = {f"serial {serial}"} if serial else device_names(pt.get("device"))
        for dev in self._devices:
            sn = dev.get("serial_number")
            group = device_names(dev.get("device")) | device_names(dev.get("by_id"))
            # Some adapters all carry one serial number, which then names none of them.
            if sn and sum(d.get("serial_number") == sn for d in self._devices) == 1:
                group.add(f"serial {sn}")
            if group & names:
                names |= group
        return names

    def held_env(self) -> str:
        """MCUSCOPED_HELD_PORTS for the new daemon (SPEC 3.4), "" when nothing was released.

        `names` finds a released port the config has renamed; `open` are the ports that were
        capturing on such a device, which it must not hold.
        """
        held = [str(pt["alias"]) for pt in self.ports if pt.get("held")]
        if not held:
            return ""
        names = set().union(*(self._names[alias] for alias in held))
        return json.dumps({
            "aliases": held, "names": sorted(names),
            "open": [alias for alias, own in self._names.items()
                     if alias not in held and own & names]})

    def _renamed_to(self, alias: str, now: dict[Any, dict[str, Any]]) -> Any:
        """The alias under which the new daemon's config attached `alias`'s device, if any. Two
        that shared it before the restart are not a rename."""
        own = self._names[alias]
        return next((a for a, pt in now.items() if self._names_of(pt) & own
                     and not self._names.get(a, set()) & own), None)

    def run(self, s: Settings) -> list[dict[str, Any]]:
        """Attach what the new daemon at `s` lacks. One result per port: `result` is attached,
        released (attached, not opened), config (the config attached it), renamed (the config
        attached its device under the alias `now_alias`), new (the daemon attached it and it was
        not attached before) or failed."""
        listed = _listed_ports(s)
        now = {pt.get("alias"): pt for pt in listed or []}
        added = [alias for alias in now if alias not in {pt["alias"] for pt in self.ports}]
        renamed: set[Any] = set()
        out = []
        while self.ports:
            old = self.ports[0]
            res: dict[str, Any] = {"alias": old["alias"], "device": _port_target(old)}
            new = now.get(old["alias"])
            # The same device under an alias of the config's: attached beside it, two readers
            # would take each other's bytes.
            moved = self._renamed_to(str(old["alias"]), now) if new is None else None
            if listed is None:
                # Attached blind, a port could override the config's own entry.
                self.failed.append(old)
                res["result"], res["error"] = "failed", "the new daemon did not list its ports"
            elif new is not None:
                res["result"] = "released" if new.get("held") else "config"
                # A daemon from before /ports listed `identify` cannot disagree about it.
                old = {"identify": new.get("identify"), **old}
                if _port_setup(new) != _port_setup(old):
                    res["device"], res["was"] = _port_target(new), _port_setup(old)
                    res["now"] = _port_setup(new)
            elif moved is not None:
                renamed.add(moved)
                res["result"], res["now_alias"] = "renamed", moved
                res["held"] = bool(now[moved].get("held"))
            else:
                status, answer, _ = Client(s).probe_status(
                    "POST", "/ports", timeout=10.0, body=_attach_body(old))
                if status == 200:
                    res["result"] = "released" if old.get("held") else "attached"
                else:
                    self.failed.append(old)
                    res["result"] = "failed"
                    why = answer.get("error") if isinstance(answer, dict) else None
                    res["error"] = str(why or "the daemon gave no usable answer")
            out.append(res)
            self.ports.pop(0)       # only now: report_unfinished names what is left
        out += [{"alias": alias, "device": _port_target(now[alias]), "result": "new"}
                for alias in added if alias not in renamed]
        return out

    def report_unfinished(self) -> None:
        """Name the ports not attached or not reached, for a restart that failed or was
        interrupted: this list exists nowhere else by then. Which are attached now depends on
        how far it got."""
        left = self.failed + [pt for pt in self.ports if pt not in self.failed]
        if not left:
            return
        err("attached before this restart; compare 'mcu ports', and attach what is missing with:")
        for pt in left:
            err(one_line(f"  mcu attach {_port_setup(pt)} --alias {pt['alias']}")
                + ("   (was released)" if pt.get("held") else ""))


def _listed_ports(s: Settings) -> list[dict[str, Any]] | None:
    """The daemon's attached ports, None when it gave no usable list. Tried more than once,
    since "no answer" taken for "no ports" loses or overrides them."""
    for attempt in range(3):
        if attempt:
            time.sleep(0.2)
        body = Client(s).probe("GET", "/ports")
        ports = body.get("ports") if isinstance(body, dict) else None
        if isinstance(ports, list):
            return [pt for pt in ports if isinstance(pt, dict)]
    return None


def _port_target(pt: dict[str, Any]) -> str:
    serial = pt.get("serial_number")
    return f"--serial {serial}" if serial else str(pt.get("device"))


def _port_setup(pt: dict[str, Any]) -> str:
    """The `mcu attach` arguments of a /ports entry, its alias aside, to print or compare."""
    extra = "" if pt.get("eol", "lf") == "lf" else f" --eol {pt['eol']}"
    if pt.get("identify") is False:
        extra += " --no-identify"
    return f"{_port_target(pt)} --baud {pt.get('baud')}{extra}"


def _attach_body(pt: dict[str, Any]) -> dict[str, Any]:
    """The POST /ports body that attaches a /ports entry again."""
    body = {k: pt[k] for k in ("alias", "baud", "eol", "identify") if k in pt}
    if pt.get("serial_number"):
        body["serial_number"] = pt["serial_number"]
    else:
        body["device"] = pt.get("device")
    body["held"] = bool(pt.get("held"))
    return body


def port_restore_line(res: dict[str, Any]) -> str:
    """One PortRestore.run result as text."""
    head = one_line(f"{res['alias']} -> {res['device']}")
    if res["result"] == "failed":
        return f"{head}: NOT attached again: {one_line(res['error'])}"
    sim = str(res["device"]).startswith("sim://")
    said = {"attached": "attached again",
            "config": "attached by --sim" if sim else "attached from the config",
            "new": "attached by the new daemon; it was not attached before the restart",
            "released": f"still released ('mcu reconnect {res['alias']}' opens it)",
            "renamed": f"the config attached it as {res.get('now_alias')}"
                       + (", still released" if res.get("held") else ""),
            }[res["result"]]
    if "was" in res:
        said += one_line(f", as {res['now']} (was {res['was']})")
    return f"{head}: {said}"
