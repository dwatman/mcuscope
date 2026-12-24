"""Output and error plumbing for the `mcu` CLI (cli.py).

Everything the CLI writes - human text, --json objects, stderr diagnostics - and the
SPEC 4 exit discipline around writing it: die() and the module-level --json mode it
reads, the closed-pipe handling on both std streams, the row/frame formatters, and the
confirmation prompt. cli.py holds the commands; this module changes only when how they
report does.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import typing
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import typer

from . import protocol as p

# fmt_line is re-exported for cli.py; the daemon imports it from render directly.
from .render import SGR, fmt_age, fmt_ts, one_line
from .render import fmt_line as fmt_line

if TYPE_CHECKING:
    from .cli_client import Settings


def err(msg: str) -> None:
    """Write one human message to stderr; a closed stderr drops it silently.

    An undeliverable message must not change the exit code (an unguarded BrokenPipeError
    turned every error exit into 0).
    """
    err_write(msg + "\n")


# SGR (colour) sequences, kept on a terminal; every other C0 or C1 control but TAB and LF
# is shown escaped, so a target's cursor moves, clipboard writes (OSC 52) and bells never
# act on the operator's terminal. So are the bidirectional format characters, which reorder
# the row they stand in: a session name carrying one could disguise the rest of its line.
_CONTROLS = re.compile(
    r"(\x1b\[[0-9;:]*m)|[\x00-\x08\x0b-\x1f\x7f-\x9f"
    r"\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


_SGR_RESET = "\x1b[0m"
_RESETS = (_SGR_RESET, "\x1b[m")


def _escaped(m: re.Match[str]) -> str:
    code = ord(m.group())
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def visible(text: str) -> str:
    """`text` for a terminal: SGR kept, any other control as `\\xNN` or `\\uNNNN`.

    A line whose last kept SGR is not a reset gets one before its LF (or at the end), so a
    colour a row sets cannot restyle the next row, a prompt, or the operator's shell.
    """
    out = _CONTROLS.sub(lambda m: m.group(1) or _escaped(m), text)
    if "\x1b" not in out:          # every other ESC was escaped, so only kept SGRs remain
        return out
    return "\n".join(
        line + _SGR_RESET if (sgr := SGR.findall(line)) and sgr[-1] not in _RESETS else line
        for line in out.split("\n")
    )


def _isatty(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def err_write(text: str) -> None:
    """Write text to stderr, discarding it (and the stream) if stderr is closed.

    Every stderr write goes through here: a failed write left in the buffer makes the
    interpreter's shutdown flush raise and exit 120, whatever the command returned.
    """
    try:
        if _isatty(sys.stderr):
            text = visible(text)
        sys.stderr.write(text)
        sys.stderr.flush()
    except OSError:          # a closed pipe or a full disk: either way nowhere to report it
        _silence_stderr()


def _silence_stderr() -> None:
    """Point stderr at devnull so interpreter shutdown cannot re-raise a broken pipe."""
    _to_devnull(sys.stderr)


# Set once by the global callback. `die()` is called from helpers that have no Settings
# in hand (Client.request, the stream helpers), so the mode is kept here rather than
# threaded through every signature.
_JSON_MODE = False


def set_json_mode(on: bool) -> None:
    global _JSON_MODE
    _JSON_MODE = on


def json_mode() -> bool:
    """The current --json mode, for callers in other modules (the state itself is here)."""
    return _JSON_MODE


# The fixed `kind` vocabulary of a --json error (SPEC 4): what to do next, without parsing
# the prose. `usage` is anything the CLI refused or failed at itself.
ERROR_KINDS = (
    "ambiguous_port", "no_such_port", "port_disconnected", "no_such_session", "bad_regex",
    "usage", "unreachable", "daemon_error",
)


# A 400 of the daemon's whose request was right: the port or the disk failed it.
FAILED_NOT_REFUSED = re.compile(
    r"port \S+ (is busy with |write failed: |break failed: |detached$"
    r"|was re-attached during the reconnect$)|export failed: ")


def daemon_error_kind(msg: str) -> str:
    """The `kind` of a refusal the daemon worded (its 4xx `error`, a WebSocket close reason)."""
    if msg.startswith("port is ambiguous"):
        return "ambiguous_port"
    if msg.startswith("no such port"):
        return "no_such_port"
    if msg.startswith("port ") and msg.endswith(
            (" is not connected", " disconnected", " was disconnected during the reconnect")):
        return "port_disconnected"
    if msg.startswith("no such session"):
        return "no_such_session"
    if "regex" in msg:
        return "bad_regex"
    return "daemon_error"


def error_object(msg: str, code: int, kind: str | None = None) -> dict[str, Any]:
    """The --json error object: `error` without the human `error: ` prefix, and its kind."""
    if kind is None:
        kind = "unreachable" if code == 3 else "usage"
    assert kind in ERROR_KINDS, kind
    return {"error": msg.removeprefix("error: "), "kind": kind, "exit_code": code}


def die(msg: str, code: int, kind: str | None = None) -> None:
    """Report a fatal error and exit with the SPEC 4 code.

    In --json mode the error is also emitted on stdout as the command's one JSON object,
    so a consumer parsing stdout gets `{"error", "kind", "exit_code"}` instead of nothing
    at all. The human message still goes to stderr, which no stdout parser reads. `kind`
    defaults to `unreachable` for exit 3 and `usage` otherwise.
    """
    obj = error_object(msg, code, kind)
    err(msg)
    if _JSON_MODE:
        out_json(obj)
    raise typer.Exit(code)


def die_daemon(msg: str) -> None:
    """Exit 1 for a daemon that failed or refused in a way no flag fixes (`daemon_error`)."""
    die(msg, 1, "daemon_error")


def _list_field(body: Any, key: str) -> list:
    """One documented list field of a daemon response, or exit 1 with a clean message.

    A 200 whose `lines` is null or an object is version skew, a proxy, or the wrong port
    answering - not a CLI bug - and it used to reach the user as `reversed(None)` deep in
    a command. Checked here rather than by a blanket `except TypeError` in the dispatcher,
    which would swallow genuine bugs and blame the daemon for them (review class 18).
    """
    val = body.get(key) if isinstance(body, dict) else None
    if not isinstance(val, list):
        die_daemon(f"unexpected response from daemon: {key!r} is not a list")
    # The elements too: every caller subscripts them by name, so a list of strings or
    # numbers reached the user as a TypeError traceback and a crash log - the same skew
    # this function exists to report, one level down. One all() pass over rows we are
    # about to format anyway. A dict *missing* a key stays the caller's business; those
    # paths already handle KeyError cleanly.
    if not all(isinstance(item, dict) for item in val):
        die_daemon(f"unexpected response from daemon: {key!r} has non-object entries")
    return val


def _field(body: Any, key: str, optional: bool = False) -> Any:
    """One documented object field of a daemon response, or exit 1 with a clean message.

    The sibling of _list_field for the fields a command subscripts or calls .get() on: the
    same version skew reaches them (`"session": "x"`), where it landed as a TypeError
    traceback and a crash log rather than as the mapped exit code. `optional` is for the
    blocks a daemon sends as null: those come back None (absent ones too) and
    the caller's `if` skips them, but a non-null value still has to be an object.
    """
    val = body.get(key) if isinstance(body, dict) else None
    if optional and val is None:
        return None
    if not isinstance(val, dict):
        die_daemon(f"unexpected response from daemon: {key!r} is not an object")
    return val


class BadFieldError(ValueError):
    """A daemon value of the wrong type. `main` reports it as an unexpected response, exit 1;
    a follow's per-row guard skips the row, which a die() here would not let it do."""


def number_field(row: dict[str, Any], key: str) -> Any:
    """One documented number of a daemon row, or BadFieldError.

    For the values a row formatter computes with or formats as a number: the scalar level of
    what _list_field and _field check.
    """
    val = row[key]
    if not isinstance(val, (int, float)):
        raise BadFieldError(f"{key!r} is not a number")
    return val


# Windows spells a closed-pipe write or flush as OSError(EINVAL) rather than
# BrokenPipeError. That is translated once, at the stream itself
# (_stdio.translate_closed_pipe_errors), so every handler here - and every library that
# renders our output - sees the one exception type on both platforms. Nothing in the CLI
# classifies errnos: an OSError that is not a BrokenPipeError is a real failure.


def _to_devnull(stream: Any) -> None:
    """Repoint a stream's file descriptor at devnull.

    The bytes a failed write left in the buffer are then flushed somewhere harmless, so
    the interpreter's shutdown flush cannot raise over the top of our exit code.
    """
    with contextlib.suppress(Exception):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stream.fileno())


# ntpath.isreserved's device names (3.13+, so copied): COM0 and LPT0 are not devices.
_RESERVED = {"NUL", "CON", "PRN", "AUX", "CONIN$", "CONOUT$",
             *(f"{d}{i}" for d in ("COM", "LPT") for i in (*range(1, 10), *"\u00b9\u00b2\u00b3"))}


def is_reserved_name(path: str) -> bool:
    """A Windows device name (NUL, CON, COM1 ...), with or without an extension."""
    return re.split(r"[\\/]", path)[-1].split(".")[0].rstrip(" ").upper() in _RESERVED


class AtomicOut:
    """An export's `-o` target, written whole or not at all.

    The bytes go to a temp file beside the file `path` resolves to, which `commit()` moves
    onto it, so an export that fails or is killed (a signal runs no cleanup) never leaves a
    short file that reads like a whole one, and never truncates what was there. A symlink
    is kept and its target replaced. A FIFO or a device (`/dev/null`) is not a file to
    replace: it is written in place, and `/dev/stdout` goes where stdout goes, so a shell's
    `>> file` keeps what the file held. Written in place too is
    a file whose directory takes no temp file (a read-only directory), with a warning. A
    replaced file is a new inode: hard links, owner, ACLs and xattrs are not carried over
    (SPEC 4).
    """

    def __init__(self, path: str, mode: str, newline: str | None = None) -> None:
        self.path = path
        real = os.path.realpath(path)
        try:
            # Of `path`: `real` of a /dev/stdout that is a pipe is "/proc/N/fd/pipe:[..]", no file.
            st: os.stat_result | None = os.stat(path)
        except OSError:
            st = None
        # A name stat answered for is judged by its mode: a newer Windows treats some
        # reserved spellings (`out\con.csv`) as ordinary files.
        device = st is None and os.name == "nt" and is_reserved_name(real)
        kw: dict[str, Any] = {} if "b" in mode else {"encoding": "utf-8", "newline": newline}
        self._real = real
        self.tmp: str | None = None
        try:
            if is_own_stdout(path):
                sys.stdout.flush()
                self.fh = open(os.dup(1), mode, **kw)  # noqa: SIM115 - closed by commit/discard
                return
            if device or (st is not None and not stat.S_ISREG(st.st_mode)):
                self.fh = open(path, mode, **kw)  # noqa: SIM115 - closed by commit/discard
                return
            try:
                # A short fixed prefix: the target's own name plus a suffix can pass NAME_MAX.
                fd, self.tmp = tempfile.mkstemp(
                    prefix=".mcu-", suffix=".partial", dir=os.path.dirname(real)
                )
            except OSError as exc:
                self.fh = open(real, mode, **kw)  # noqa: SIM115
                err(f"warning: no temporary file beside {path} ({exc.strerror}); writing it "
                    "directly, so an interrupted export leaves it partial")
                return
            os.close(fd)
            # mkstemp's 0600, unless the file being replaced had its own mode.
            os.chmod(self.tmp, stat.S_IMODE(st.st_mode) if st is not None else _default_mode())
            self.fh = open(self.tmp, mode, **kw)  # noqa: SIM115
        except OSError as exc:
            self.discard()
            # Named by the path asked for, not by the temp file nobody typed.
            raise OSError(exc.errno, exc.strerror, path) from None

    def commit(self) -> None:
        """Close (a full disk surfaces here) and move the whole file onto the target."""
        self.fh.close()
        if self.tmp is not None:
            try:
                os.replace(self.tmp, self._real)
            except OSError as exc:   # the caller's discard() removes the temp
                raise OSError(exc.errno, exc.strerror, self.path) from None
            self.tmp = None

    def discard(self) -> None:
        """After a failure: close and remove the temp file; the target is untouched."""
        fh = getattr(self, "fh", None)
        if fh is not None:
            with contextlib.suppress(OSError):
                fh.close()
        if self.tmp is not None:
            with contextlib.suppress(OSError):
                os.chmod(self.tmp, stat.S_IREAD | stat.S_IWRITE)  # Windows keeps a read-only one
            with contextlib.suppress(OSError):
                os.remove(self.tmp)
            self.tmp = None


def is_own_stdout(path: str) -> bool:
    """Whether `path` is what this process's stdout is open on (`/dev/stdout`), POSIX only."""
    try:
        return os.name == "posix" and os.path.samestat(os.stat(path), os.fstat(1))
    except OSError:      # no such file, or stdout is closed
        return False


def _default_mode() -> int:
    """0666 less the umask: the mode a plain `open` gives a new file."""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def _silence_stdout() -> None:
    """Point stdout at devnull so interpreter shutdown cannot re-raise a broken pipe."""
    _to_devnull(sys.stdout)


# A stdout write that failed for anything other than a closed pipe (a full disk, a quota).
# The write must not own the exit code - unhandled it escapes as a traceback and exit 120 -
# so it is recorded here and main() maps it to 1.
_OUT_FAILED = False


def reset_output_state() -> None:
    """Clear the failed-stdout flag and the decided code; main() is callable more than once
    in one process."""
    global _OUT_FAILED, _DECIDED
    _OUT_FAILED = False
    _DECIDED = 0


_DECIDED = 0


def decided(code: int) -> int:
    """Record, before its first print, the exit code a command has already reached; returns it.

    A print into a closed pipe or a full disk ends the command there. Whether that happens
    mid-command or at main()'s final flush is only a matter of buffering (PYTHONUNBUFFERED,
    or more than one buffer of text), and must not decide whether a failed verdict reads 0.
    """
    global _DECIDED
    _DECIDED = code
    return code


def decided_code() -> int:
    return _DECIDED


def output_failed() -> bool:
    return _OUT_FAILED


def _stdout_unwritable(exc: OSError) -> None:
    global _OUT_FAILED
    if _OUT_FAILED:          # the guard and its caller both see one failure: report it once
        return
    _OUT_FAILED = True
    _silence_stdout()
    err(f"cannot write output: {exc}")


class _GuardedStdout:
    """stdout that records its own write failure (a full disk) before raising it.

    A bare print reached the dispatcher as an OSError it could not tell from any other, so it
    crash-logged; output_failed() now tells it. Raised, not swallowed, so a guarded caller
    (out_json, emit_stream) still owns its exit code. Everything else is delegated, as _stdio's
    _PipeErrorStream does, so rich and click still see the real stream.

    On a terminal, human output passes through visible(); --json, pipes and files get the
    bytes as captured. Every print and export write crosses this one point.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._tty = _isatty(stream)

    def write(self, s: str) -> int:
        try:
            if self._tty and not _JSON_MODE:
                self._stream.write(visible(s))
                return len(s)
            return self._stream.write(s)
        except BrokenPipeError:
            raise
        except OSError as exc:
            _stdout_unwritable(exc)
            raise

    def flush(self) -> None:
        try:
            self._stream.flush()
        except BrokenPipeError:
            raise
        except OSError as exc:
            _stdout_unwritable(exc)
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def guard_stdout() -> None:
    """Install _GuardedStdout once; main() runs more than once in one process."""
    if sys.stdout is not None and not isinstance(sys.stdout, _GuardedStdout):
        sys.stdout = _GuardedStdout(sys.stdout)


def out_json(obj: Any) -> None:
    """Write the command's one JSON object to stdout, dropping it if stdout is closed.

    The stderr half of this guard (err_write) exists because an undeliverable message must
    not change the exit code; the same is true here, and worse: the write is flushed so the
    failure lands where it can be handled, instead of at the interpreter's shutdown flush
    where every --json error exit came back 0 (the broken-pipe arm's answer).
    """
    try:
        print(json.dumps(obj), flush=True)
    except BrokenPipeError:
        _silence_stdout()
    except OSError as exc:
        _stdout_unwritable(exc)


def emit_stream(text: str) -> None:
    """Print one line of a follow stream, flushed.

    A follow loop writes to a pipe as often as to a terminal (`mcu tail -f --json | jq`,
    or an agent reading the stream), and Python block-buffers a pipe at 8 KB - which makes
    a live follow look like it has hung until enough output piles up.
    """
    try:
        print(text, flush=True)
    except BrokenPipeError:
        # The reader is done, so the follow is too (`mcu tail -f | head -1`). Silence
        # stdout first or the interpreter's shutdown flush prints over the top of us.
        _silence_stdout()
        raise typer.Exit(0) from None
    except OSError as exc:
        # Our own stdout, not the daemon: raised as typer.Exit so the follow loop's
        # "daemon unreachable" OSError arm cannot claim it.
        _stdout_unwritable(exc)
        raise typer.Exit(1) from None


def fmt_datetime(ts: float) -> str:
    """Date and time, for listings that can span days (sessions, notably)."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def fmt_size(n: int) -> str:
    """A byte count as the web UI shows it (statusbar.js `fmtBytes`): 512 B, 4.2 MB, 31 MB."""
    if n < 1024:
        return f"{n} B"
    value, units = n / 1024, ("kB", "MB", "GB", "TB")
    i = 0
    while value >= 1024 and i < len(units) - 1:
        value, i = value / 1024, i + 1
    return f"{value:.1f} {units[i]}" if value < 10 else f"{value:.0f} {units[i]}"


_HEX_BYTES = re.compile(r"(?:[0-9A-Fa-f]{2})+")


def hex_bytes(parts: Iterable[str]) -> str:
    """DATA arguments as the one hex token the wire takes, each a whole number of bytes.

    Judged one by one: `1 2` joined would send the single byte 0x12.
    """
    parts = list(parts)
    for part in parts:
        if not _HEX_BYTES.fullmatch(part):
            raise typer.BadParameter(
                f"{part!r} is not whole hex bytes; write two digits a byte, as 01 or 01FF",
                param_hint="DATA",
            )
    return "".join(parts)


# [0-9], never \d: re matches every Unicode decimal digit with \d, so Arabic-Indic digits
# opened a window at 12:30. Every sibling grammar in the tree spells the set out.
_CLOCK_RE = re.compile(
    r"^(?:(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})[T ])?"
    r"(?P<h>[0-9]{2}):(?P<mi>[0-9]{2})(?::(?P<s>[0-9]{2})(?:\.(?P<f>[0-9]{1,6}))?)?$"
)


def parse_clock(text: str) -> float:
    """`[YYYY-MM-DDT]HH:MM[:SS[.fff]]`, local time, today by default, as a POSIX timestamp.

    An explicit grammar rather than `fromisoformat`: that accepts forms outside the
    documented one (`20260901` as 20:26:09.01, a bare hour, a `+09:00` offset that
    silently shifts the window) and its fraction rules differ between 3.10 and 3.11.
    """
    m = _CLOCK_RE.match(text)
    try:
        if m is None:
            raise ValueError
        g = m.groupdict()
        day = (
            datetime.date(int(g["y"]), int(g["mo"]), int(g["d"])) if g["y"]
            else datetime.date.today()
        )
        clock = datetime.time(
            int(g["h"]), int(g["mi"]), int(g["s"] or 0),
            int((g["f"] or "0").ljust(6, "0")),
        )
        dt = datetime.datetime.combine(day, clock)
        # Within a day of either end the local-offset conversion overflows in some
        # zones and not others (9999-12-31T23:59 raises east of UTC, converts west
        # of it), so reject both ends outright: the answer must not depend on the
        # machine's zone. Still inside the try, for the platform's own epoch limit
        # (Windows refuses anything before 1970).
        one_day = datetime.timedelta(days=1)
        if not datetime.datetime.min + one_day <= dt <= datetime.datetime.max - one_day:
            raise ValueError
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        raise typer.BadParameter(
            f"expected HH:MM[:SS[.mmm]] or YYYY-MM-DDTHH:MM:SS, got {text!r}"
        ) from None


def positive_option(value: float | None) -> float | None:
    """Click callback: a bound that must be greater than zero to be satisfiable."""
    if value is not None and not (value > 0):
        raise typer.BadParameter(f"must be greater than 0, got {value!r}")
    return value


def _fmt_value(v: float) -> str:
    return str(int(v)) if v.is_integer() and abs(v) < 1e15 else f"{v:.6g}"


class LineDecoder:
    """Render plot lines as named fields (`--decode`), optionally only on change.

    `!pd` definitions are learned as they stream past (and primed newest-first from the
    store, see `prime`), `!ps` samples render against them with enum labels and bit-lane
    names resolved, `!p` ad-hoc lines carry their own names. Every other line passes
    through untouched, so the decoded stream keeps its debug and CAN context.
    Definitions and the --changes baseline are per port: a sid is unique only within one.
    """

    def __init__(
        self, names: Iterable[str] | None = None, changes: bool = False,
        bands: dict[str, float] | None = None,
    ) -> None:
        self._pds: dict[str | None, p.PlotDecoder] = {}
        self.names = ",".join(names) if names is not None else None   # as --names took it
        self._names = set(names) if names is not None else None
        self.changes = changes
        self.bands = bands or {}   # --deadband: field -> the largest move that is no change
        self._banded: set[str] = set()   # --deadband names some numeric field answered to
        # Per stream, each field's (name, text, number or None) as last printed.
        self._last: dict[tuple[str | None, str], list[tuple[str, str, float | None]]] = {}
        self._seen: set[str] = set()   # --names entries some sample carried

    def unmatched_names(self) -> list[str]:
        """The --names entries no decoded sample carried, in the order given."""
        if self.names is None:
            return []
        return [n for n in dict.fromkeys(self.names.split(",")) if n and n not in self._seen]

    def unused_bands(self) -> list[str]:
        """The --deadband names no rendered numeric field carried: they banded nothing."""
        return [n for n in self.bands if n not in self._banded]

    def _moved(self, key: tuple[str | None, str], fields: list[Any]) -> bool:
        """Whether any field changed since this stream's last printed sample. A move within
        a field's band is none, measured from what was printed, so a slow drift still shows."""
        last = self._last.get(key)
        if last is None or [f[0] for f in last] != [f[0] for f in fields]:
            return True
        for (_n, was, was_num), (name, text, _names, num) in zip(last, fields, strict=True):
            band = self.bands.get(name)
            if band is not None and num is not None and was_num is not None:
                if abs(num - was_num) > band:
                    return True
            elif text != was:
                return True
        return False

    def share_changes(self, other: LineDecoder) -> None:
        """Continue `other`'s --changes baseline, so a sample it printed is not new here."""
        self._last = other._last

    def _pd(self, port: str | None) -> p.PlotDecoder:
        return self._pds.setdefault(port, p.PlotDecoder())

    def prime(self, raws: Iterable[str], port: str | None = None) -> None:
        """Learn `port`'s definitions from rows read newest-first out of the store."""
        for raw in raws:
            self._pd(port).learn(raw, keep_existing=True)

    def decode(self, raw: str, port: str | None = None) -> str | None:
        """Decoded text for `raw`; the line itself when it is not a sample; None to drop."""
        if not raw.startswith("!p"):
            return raw
        pd = self._pd(port)
        if raw.startswith("!pd"):
            # A definition is metadata, rebroadcast every 5 s: noise once learned. A line
            # learn() rejects (a malformed one, or another token such as `!pdo`) taught
            # nothing, so it stays visible.
            return None if pd.learn(raw) else raw
        sample = pd.feed(raw)
        if sample is None:
            return raw    # a sample ahead of its definition, or malformed: show as is
        fields = self._fields(sample, pd)
        if self._names is not None:
            fields = [f for f in fields if f[2] & self._names]
            for f in fields:
                self._seen |= f[2] & self._names
            if not fields:
                return None
        key = f"s{sample.sid}" if sample.sid is not None else "p:" + ",".join(f[0] for f in fields)
        self._banded |= {f[0] for f in fields if f[3] is not None and f[0] in self.bands}
        if self.changes and not self._moved((port, key), fields):
            return None
        self._last[(port, key)] = [(name, text, num) for name, text, _, num in fields]
        return f"{key} " + " ".join(f"{name}={text}" for name, text, *_ in fields)

    def _fields(
        self, sample: p.PlotSample, pd: p.PlotDecoder
    ) -> list[tuple[str, str, set[str], float | None]]:
        """(name, rendered value, names it answers to, number) per channel, in definition
        order. The number is None where the value renders as a label (an enum, bit lanes)."""
        definition = pd.definition(sample.sid) if sample.sid is not None else None
        if definition is None:
            return [(n, _fmt_value(v), {n}, v) for n, v in sample.points]
        out: list[tuple[str, str, set[str], float | None]] = []
        # By name: SPEC 2.5 drops a non-finite point, so the points are not one per channel.
        # Names are unique within a definition, lanes included. A missing point renders `-`.
        points = dict(sample.points)
        for ch in definition.channels:
            if ch.kind == "bits":
                lanes = [lane for lane in (ch.lanes or ()) if lane is not None]
                on = [lane for lane in lanes if points.get(lane)]
                out.append((ch.name, "|".join(on) or "-", {ch.name, *lanes}, None))
                continue
            value = points.get(ch.name)
            if value is None:
                text = "-"
            elif ch.kind == "enum":
                label = dict(ch.labels or ()).get(int(value))
                text = label if label is not None else str(int(value))
            else:
                text = _fmt_value(value) + (ch.unit or "")
            out.append((ch.name, text, {ch.name}, None if ch.kind == "enum" else value))
        return out


def fmt_num(value: Any, spec: str = ".0f") -> str:
    """Format a number the daemon sent, tolerating one that is not a number (`null`)."""
    try:
        return format(float(value), spec)
    except (TypeError, ValueError):
        return "?"


def finite(value: float | None) -> bool:
    """True unless `value` is a nan or an infinity.

    `float()` and click's FLOAT accept "nan"/"inf", and a deadline built from either is
    already past.
    """
    return value is None or math.isfinite(value)


def finite_option(value: float | None) -> float | None:
    """Click callback rejecting a non-finite value as bad usage rather than passing it on."""
    if not finite(value):
        raise typer.BadParameter(f"expected a finite number, got {value!r}")
    return value


# ASCII decimal, an exponent allowed: float() also takes other scripts' digits, `_`
# grouping, padding, `nan` and `inf`, and rewrites them into a number nobody typed.
_DECIMAL_FLOAT = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")


def decimal_float(text: str) -> float | None:
    """`text` as a finite float when it is ASCII decimal, else None."""
    if not _DECIMAL_FLOAT.fullmatch(text):
        return None
    value = float(text)
    return value if math.isfinite(value) else None


# The number kinds a parameter can hold, by what its converted value is.
_KINDS = {int: "integer", float: "finite number"}


def number_kind(prm: Any) -> str | None:
    """"integer" or "finite number" when `prm` converts to int or float, else None.

    Typer up to 0.28 gives each parameter a click ParamType (`prm.type`, from its vendored
    `typer._click.types`); 0.29 dropped those types and coerces from the annotation through
    pydantic (`prm.type_descriptor`). Both shapes are read, so neither version slips past.
    A list or a homogeneous tuple of numbers counts as its element. A parameter showing
    neither shape raises: a typer that moved them again must fail at import, not drop the
    grammar from every number without a word.
    """
    desc = getattr(prm, "type_descriptor", None)
    if desc is not None:
        ann = desc.annotation
        if typing.get_origin(ann) in (list, tuple):
            elems = set(typing.get_args(ann))
            ann = elems.pop() if len(elems) == 1 else None
        return _KINDS.get(ann) if isinstance(ann, type) else None
    types = getattr(typer._click, "types", None)
    t = getattr(prm, "type", None)
    if types is None or t is None:
        raise TypeError(f"typer {typer.__version__}: parameter {prm.name!r} has no type "
                        "this CLI can read; see the typer bound in pyproject.toml")
    if isinstance(t, types.IntParamType):
        return _KINDS[int]
    if isinstance(t, types.FloatParamType):
        return _KINDS[float]
    return None


class AsciiNumberParam:
    """Marks a parameter refusing a number int()/float() would rewrite (SPEC 4).

    Integers take `protocol.int_arg`'s grammar (ASCII digits, a leading `-`), floats
    `decimal_float`'s: `mcu i2c rd 48 ٣` sent `i2c rd 48 3`. The check runs on the raw
    text in `process_value`, which every typer version calls before its own conversion, so
    the range, the callback and the error path stay the installed typer's.
    """

    __slots__ = ()   # an empty marker: the generated class keeps its base's layout
    number_kind: str

    def check_ascii(self, ctx: Any, value: Any) -> None:
        for item in value if isinstance(value, (list, tuple)) else (value,):
            if not isinstance(item, str):
                continue   # a default, already a number
            if self.number_kind == _KINDS[int]:
                ok = p.is_decimal_token(item.removeprefix("-"))
            else:
                ok = decimal_float(item) is not None
            if not ok:
                raise typer.BadParameter(
                    f"{item!r} is not an ASCII decimal {self.number_kind}", ctx=ctx, param=self,
                )
            self._check_range(ctx, item)

    def _check_range(self, ctx: Any, item: str) -> None:
        """Refuse an out-of-range value in click's words on typer 0.29+.

        Up to 0.28 click's IntRange/FloatRange say "-1 is not in the range x>=0"; 0.29's
        pydantic says "Input should be greater than or equal to 0", dropping what was typed.
        A clamped option is left to typer, which clamps rather than refuses.
        """
        desc = getattr(self, "type_descriptor", None)
        info = getattr(desc, "parameter_info", None)
        if info is None or info.clamp or (info.min is None and info.max is None):
            return
        num = int(item) if self.number_kind == _KINDS[int] else float(item)
        if (info.min is None or num >= info.min) and (info.max is None or num <= info.max):
            return
        if info.min is None:
            bounds = f"x<={info.max}"
        elif info.max is None:
            bounds = f"x>={info.min}"
        else:
            bounds = f"{info.min}<=x<={info.max}"
        raise typer.BadParameter(f"{num} is not in the range {bounds}.", ctx=ctx, param=self)


_ascii_classes: dict[tuple[type, str], type] = {}


def _ascii_class(base: type, kind: str) -> type:
    """`base` with the ASCII check ahead of its own `process_value`.

    The marker goes after `base` and the override in the class body: on CPython 3.13 a
    mixin ahead of typer's parameter class changes the instance layout, and `__class__`
    assignment refuses the swap.
    """
    def process_value(self: Any, ctx: Any, value: Any) -> Any:
        self.check_ascii(ctx, value)
        return base.process_value(self, ctx, value)  # type: ignore[attr-defined]

    return type(f"Ascii{base.__name__}", (base, AsciiNumberParam),
                {"process_value": process_value, "number_kind": kind})


def _ascii_param(prm: Any) -> None:
    """Give `prm` the ASCII grammar when it is numeric; leave anything else alone.

    The parameter keeps its identity (typer holds references to it); only its class moves.
    """
    kind = number_kind(prm)
    if kind is None or isinstance(prm, AsciiNumberParam):
        return
    key = (type(prm), kind)
    if key not in _ascii_classes:
        _ascii_classes[key] = _ascii_class(*key)
    prm.__class__ = _ascii_classes[key]


class AsciiNumbersGroup(typer.core.TyperGroup):
    """The root group: every numeric option and argument below it takes ASCII decimal.

    Applied to the built tree, so a `typer.Option(min=, max=)` declared anywhere keeps its
    range and cannot be missed.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        todo: list[Any] = [self]
        while todo:
            cmd = todo.pop()
            for prm in cmd.params:
                _ascii_param(prm)
            todo.extend(getattr(cmd, "commands", {}).values())


def fmt_frame(fr: dict[str, Any]) -> str:
    flags = ("x" if fr["ext"] else "") + ("r" if fr["rtr"] else "") or "-"
    # Bus 1 is unmarked, as on the wire (SPEC 2.4); a row from before the column reads as 1.
    bus = fr.get("bus", 1)
    tag = f"bus={bus} " if bus != 1 else ""
    ts, can_id = number_field(fr, "ts"), number_field(fr, "can_id")
    return (
        f"{fmt_ts(ts)}  {tag}id={can_id:X} {flags} "
        f"dlc={fr['dlc']} data={fr['data_hex'] or '-'}"
    )


def fmt_can_id(row: dict[str, Any], now: float, show_port: bool = False) -> str:
    """One /can/ids row (SPEC 3.4) as `mcu can ids` prints it; ids and buses as fmt_frame."""
    port = f"[{one_line(row['port']) or '-'}] " if show_port else ""
    tag = f"bus={row['bus']} " if row["bus"] != 1 else ""
    can_id, last = number_field(row, "can_id"), number_field(row, "last_ts")
    period = None if row["period_ms"] is None else number_field(row, "period_ms")
    if period is None:
        every = "-"
    elif period < 1000:
        every = f"{period:g}ms"
    else:
        every = f"{period / 1000:.1f}s"
    data = "remote" if row["rtr"] else row["data_hex"] or "-"
    return (
        f"{port}{tag}id={can_id:X} {'x' if row['ext'] else '-'} n={row['count']} "
        f"period={every} last={fmt_ts(last)} age={fmt_age(now - last)} "
        f"dlc={row['dlc']} data={data}{_can_gaps(row)}"
    )


def _can_gaps(row: dict[str, Any]) -> str:
    """The gaps a `gap_ms` query asked for, or "" when the row has none of its fields."""
    if "gaps_over" not in row:
        return ""
    if row["max_gap_ms"] is None:
        return " gap=- over=0"
    return (f" gap={number_field(row, 'max_gap_ms'):.0f}ms at "
            f"{fmt_ts(number_field(row, 'max_gap_ts'))} over={row['gaps_over']}")


def note_truncated(
    body: dict[str, Any], limit: int, opt: str = "--limit",
    fallback: str = "use 'mcu log export' for every row", beyond: str = "older",
    unit: str = "rows",
) -> None:
    """Warn on stderr when /lines capped the result set.

    `/lines` answers `{"lines": [...], "truncated": bool}`, but only --json ever showed
    the flag: a capped query read as a complete one, which is how "the error never
    happened" gets concluded from a window that simply did not reach back far enough.
    stderr keeps stdout a clean stream of rows (or of JSON) either way.

    The count reported is the one that came back, not the one that was asked for: the
    daemon caps the result set below the request, so naming the request read as "your
    limit did this" and offered "raise --limit" where raising it changes nothing. That
    remedy is only offered when the user's own limit was the binding cap.
    `opt` and `fallback` come from the caller: the remedy names options its command has.
    `beyond` is "newer" for a `--since-id` page, which walks upwards; `unit` is what the
    limit counts.
    """
    if not body.get("truncated"):
        return
    rows = body.get("lines")
    got = len(rows) if isinstance(rows, list) else 0
    remedy = f"raise {opt} or {fallback}" if got == limit else fallback
    err(f"note: results truncated at {got} {unit}; {beyond} {unit} exist ({remedy})")


# Typer vendors its own copy of click (`typer._click`), so a control-flow exception raised
# from inside a typer command is NOT the class of the same name in the installed `click`,
# which nothing here raises and which costs a noticeable part of the startup to import.
ABORT_EXCEPTIONS = (typer.Abort,)
EXIT_EXCEPTIONS = (typer.Exit,)
USAGE_ERRORS = (typer._click.exceptions.UsageError,)


def confirm_or_exit(question: str) -> None:
    """Ask before a destructive action; exit 1 if the answer is no.

    Declining is a normal outcome: a plain message, non-zero so a script never reads
    "cancelled" as "done". The prompt goes to stderr and stdin is read directly, since
    `typer.confirm` still writes to stdout even with err=True and would corrupt a --json
    consumer's parse.
    """
    if not _stdin_is_interactive():
        # No human can answer: a program that never writes one waits for ever, and one whose
        # stdin carries its own stream loses a line to the read. Refuse, naming the way through.
        die("refusing to prompt for confirmation: stdin is not a terminal; pass -y to confirm",
            1)
    err_write(f"{question} [y/N]: ")
    try:
        answer = sys.stdin.readline()
    except (*ABORT_EXCEPTIONS, EOFError, KeyboardInterrupt, OSError, ValueError):
        answer = ""
    if not answer.endswith("\n"):
        err_write("\n")                  # EOF or ^C left the cursor mid-line
    if answer.strip().lower() not in {"y", "yes"}:
        die("cancelled", 1)


def _stdin_is_interactive() -> bool:
    """True if stdin is a terminal a human could answer on. Never raises."""
    return _isatty(sys.stdin)


def emit_cmd_result(s: Settings, res: dict[str, Any], text: str, timeout_ms: int) -> None:
    """Print a /cmd result for command `text` and exit with the contract code."""
    if s.json_out:
        out_json(res)
    status = res.get("status")
    if status == "ok":
        if not s.json_out:
            print(one_line(res.get("data") or "ok"))   # a command with no data still says it landed
        raise typer.Exit(0)
    if status == "timeout":
        if not s.json_out:
            where = f" on port {s.port}" if s.port else ""
            err(f"timeout: no response to {text!r}{where} within {timeout_ms} ms"
                f"{silence_text(res)}; raise --timeout, or check the port with 'mcu status'")
        raise typer.Exit(2)
    if not s.json_out:
        err(cmd_err_text(res))
        if res.get("err_code") == p.ERROR_CODES["badcmd"]:
            err("note: the board's firmware has no such command; the standard monitor cannot list "
                "what it has, see 'mcu ai-guide cmd'")
    raise typer.Exit(1)


QUIET_AFTER_S = 10


def quiet_text(pt: dict[str, Any]) -> str:
    """What a connected /ports entry says about a port that shows no lines, or "": bytes with no
    line ending yet, nothing received, or how long it has been silent.

    webui/statusbar.js portQuiet says the same.
    """
    if not pt.get("connected") or "rx_idle_s" not in pt:   # an answer without it says nothing
        return ""
    idle = None if pt["rx_idle_s"] is None else number_field(pt, "rx_idle_s")
    pending = pt.get("rx_pending")
    said = []
    if pending:
        n = pending["bytes"]
        said.append(f"{n} byte{'s' if n != 1 else ''} received with no line ending"
                    + (f": {one_line(pending['text'])}" if pending.get("text")
                       else " (wrong baud rate?)"))
    if idle is None:
        said.append("nothing received")
    elif idle >= QUIET_AFTER_S:
        said.append(f"silent {fmt_age(idle)}")
    return "  " + ", ".join(said) if said else ""


def silence_text(res: dict[str, Any]) -> str:
    """`; ...`: what the port did while the command of a /cmd timeout went unanswered.

    webui/cmdbar.js silenceText says the same.
    """
    lines, count = res.get("rx_lines"), res.get("rx_bytes")
    if not isinstance(lines, int) or not isinstance(count, int):
        return ""
    if not count:
        return "; the port sent nothing meanwhile"
    if not lines:
        return (f"; it sent {count} byte{'s' if count != 1 else ''} with no line ending "
                "(wrong baud rate?)")
    text = f"; it sent {lines} other line{'s' if lines != 1 else ''}"
    if res.get("ever_answered") is False:
        text += (", but has not answered as a monitor since the daemon started; for a "
                 "plain console use 'mcu send'")
    return text


def cmd_err_text(res: dict[str, Any]) -> str:
    """`ERR <code> <name> <detail>` for a /cmd result that answered err."""
    detail = res.get("err_detail") or ""
    return one_line(f"ERR {res.get('err_code')} {res.get('err_name')} {detail}".rstrip())
