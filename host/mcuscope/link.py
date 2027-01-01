"""The transport a port talks over: opening one, reading bursts from it, closing it.

One place answers "what kind of device is this?", because the answer decides four things
at once: the drain strategy, whether presence can be tested, which URL schemes are
allowed, and whether the handle can cancel a blocked read.

Three adapters: a native pyserial port and a `socket://` one (`in_waiting` is a byte count
on the first and a 0/1 readability poll on the second), and `SourceLink`, which takes its
bytes from the simulator or a script instead of a port.
"""

from __future__ import annotations

import abc
import contextlib
import errno
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import serial

log = logging.getLogger(__name__)

READ_TIMEOUT = 0.2      # seconds; lets the reader thread notice the stop event
WRITE_TIMEOUT = 2.0     # seconds; a blocked write raises SerialTimeoutException instead
READ_CHUNK = 8192       # max bytes drained from the port in one burst

# serial_for_url dispatches on the URL scheme, and pyserial ships handlers that can write
# files (`spy://...?file=`) or open arbitrary sockets. Only bare device paths and these
# schemes are ever legitimate here. `sim://` is served by SourceLink, not by pyserial, and
# is allowed here so that a sim device validates and reads as a remote transport (nothing
# to stat, so the backoff stays in charge) like the loopback socket it replaces. Reaching
# the default opener it fails closed, the way any unknown scheme does: attaching `sim://`
# to a daemon that was not given the simulator's opener is refused, not quietly served.
ALLOWED_URL_SCHEMES = frozenset({"socket", "rfc2217", "sim"})


def validate_device(device: str | None) -> None:
    """Reject device strings that could turn serial_for_url into a file-write/SSRF gadget.

    `None` (the serial_number path) is fine; it resolves to a real device later. Bare paths
    are allowed (pyserial simply fails to open a non-tty, which is not a vulnerability). URL
    forms are restricted to the allowlisted schemes, and query options (`?file=` and friends)
    are refused outright.
    """
    if device is None:
        return
    if not device or "\n" in device or "\r" in device:
        raise ValueError("invalid device string")
    if "?" in device:
        raise ValueError("device query options are not allowed")
    if "://" in device:
        scheme = device.split("://", 1)[0].lower()
        if scheme not in ALLOWED_URL_SCHEMES:
            raise ValueError(f"device scheme not allowed: {scheme}://")


def is_url_device(device: str | None) -> bool:
    """True if `device` names a URL transport rather than a filesystem/COM device.

    A URL transport has nothing to test for presence: there is no node to stat, and
    connecting is the only way to find out. The presence-gated backoff uses this to know
    when it must fall back to plain exponential retry.
    """
    return device is None or "://" in device


class Link(abc.ABC):
    """One open transport. Everything the reader thread needs and nothing else."""

    device: str

    @abc.abstractmethod
    def read(self, n: int) -> bytes:
        """Block for up to READ_TIMEOUT for at most `n` bytes. Empty means timeout."""

    @abc.abstractmethod
    def drain(self, buf: bytearray) -> None:
        """Append everything already received to `buf`, without blocking.

        Called once per burst, after `read(1)` has anchored the timestamp.
        """

    @abc.abstractmethod
    def write(self, data: bytes) -> None: ...

    @abc.abstractmethod
    def close(self) -> None: ...

    def cancel_read(self) -> bool:
        """Unblock a read in progress. False if this transport cannot.

        Returning a bool rather than raising is what replaces `hasattr(ser, ...)` at the
        call site: pyserial's URL handlers genuinely do not implement it, and a suppressed
        AttributeError made the call look effective when it never was.
        """
        return False

    def cancel_write(self) -> bool:
        """Unblock a write in progress. False if this transport cannot.

        Same contract as `cancel_read`, for the same reason: the URL handlers do not
        implement it, and silence about that is what made a suppressed AttributeError
        look like a cancelled write.
        """
        return False

    def send_break(self, seconds: float) -> bool:
        """Hold the TX line in break for `seconds`. False if this transport cannot.

        Blocks for the duration, like pyserial's own. Same bool-not-raise contract as
        `cancel_read`: a break over `socket://` has nowhere to go, and answering False
        is what lets the caller say so instead of pretending it landed.
        """
        return False


class SerialLink(Link):
    """A pyserial handle, with the drain strategy its transport needs."""

    def __init__(self, ser: serial.SerialBase, device: str) -> None:
        self._ser = ser
        self.device = device
        self._locked = False        # open_link locked the port, so close() has to undo it
        # Lowercased: the URL grammar is case-insensitive, so SOCKET:// is the same port.
        self._socket_drain = device.lower().startswith("socket://")

    def read(self, n: int) -> bytes:
        return self._ser.read(n)

    def drain(self, buf: bytearray) -> None:
        """Append everything already received, without blocking.

        The two branches exist because `in_waiting` does not mean the same thing on every
        transport:

        - Native serial ports (and `rfc2217://`) report a true byte count, so one sized
          read empties the driver buffer in a single syscall.
        - The `socket://` handler implements `in_waiting` as a readability poll answering
          0 or 1, so `read(in_waiting)` degenerates into one select+recv per byte -
          measured at 0.2 MB/s, with one `call_soon_threadsafe` hop per two bytes. Setting
          the timeout to 0 turns `read(n)` into a single non-blocking read of whatever is
          buffered instead (measured: 600 MB/s). The flip is free there because that
          handler's `_reconfigure_port` ignores every setting; it is deliberately NOT used
          for `rfc2217://`, where changing a port setting renegotiates over the network.
        """
        ser = self._ser
        if self._socket_drain:
            try:
                ser.timeout = 0
                while len(buf) < READ_CHUNK:
                    chunk = ser.read(READ_CHUNK - len(buf))
                    if not chunk:
                        break
                    buf += chunk
            finally:
                ser.timeout = READ_TIMEOUT
            return
        waiting = ser.in_waiting
        if waiting:
            buf += ser.read(min(waiting, READ_CHUNK))

    def write(self, data: bytes) -> None:
        # pyserial reports a write cut off by cancel_write (which the reader sends on a
        # disconnect) or, on Windows, by any aborted I/O as a short count, not an error.
        n = self._ser.write(data)
        if n != len(data):
            raise serial.SerialException(
                f"write cut short ({n} of {len(data)} bytes reported written)")

    def cancel_read(self) -> bool:
        if not hasattr(self._ser, "cancel_read"):
            return False
        with contextlib.suppress(Exception):
            self._ser.cancel_read()
        return True

    def cancel_write(self) -> bool:
        if not hasattr(self._ser, "cancel_write"):
            return False
        with contextlib.suppress(Exception):
            self._ser.cancel_write()
        return True

    def send_break(self, seconds: float) -> bool:
        if self._socket_drain:
            # socket:// inherits send_break from SerialBase, but its _update_break_state
            # only logs, so the break never leaves the host. rfc2217:// is not in scope:
            # it sends SET_CONTROL_BREAK for real.
            return False
        if not hasattr(self._ser, "send_break"):
            return False   # a URL handler without the method; say so rather than raise
        if _is_win32_serial(self._ser):
            _win32_break(self._ser, seconds)
            return True
        if _is_posix_serial(self._ser):
            _posix_break(self._ser, seconds)
            return True
        self._ser.send_break(seconds)
        return True

    def lock_tty(self) -> None:
        """Make the kernel refuse any further open of this tty (EBUSY, except to root).

        pyserial's `exclusive` is an advisory flock, which only programs that ask see.
        """
        import fcntl
        import termios

        self._locked = True         # pyserial's flock, at least
        if not _can_lock_tty(self.device):
            return
        try:
            fcntl.ioctl(self._ser.fd, termios.TIOCEXCL)
        except OSError as exc:
            # Capturing without the lock beats not capturing.
            log.warning("%s: cannot lock the port against other programs: %s", self.device, exc)

    def _unlock_tty(self) -> None:
        """Undo open_link's locks by hand. TIOCEXCL belongs to the tty and the flock to the
        open file, so our close alone would leave the first set while anything else has the
        port open, and the second held by a forked child's copy."""
        import fcntl
        import termios

        self._locked = False
        with contextlib.suppress(Exception):   # an unplugged device refuses, and has no flag
            fcntl.ioctl(self._ser.fd, termios.TIOCNXCL)
        with contextlib.suppress(Exception):
            fcntl.flock(self._ser.fd, fcntl.LOCK_UN)

    def close(self) -> None:
        if self._locked:
            self._unlock_tty()
        self._ser.close()


def _is_win32_serial(ser: object) -> bool:
    if sys.platform != "win32":
        return False
    from serial import serialwin32

    return isinstance(ser, serialwin32.Serial)


def _is_posix_serial(ser: object) -> bool:
    if os.name != "posix":
        return False
    from serial import serialposix

    return isinstance(ser, serialposix.Serial)


def _posix_break(ser: Any, seconds: float) -> None:
    """A break of `seconds`, which pyserial's send_break is not: it goes through tcsendbreak,
    whose duration Linux reads in units of 100 ms, so 250 and 1000 ms were both 100 ms."""
    if not ser.is_open:                 # the setter below would do nothing, and say nothing
        raise serial.SerialException("the port is closed")
    try:
        ser.break_condition = True
        time.sleep(seconds)
    finally:
        ser.break_condition = False     # a line left in break is a held reset


def _win32_break(ser: Any, seconds: float) -> None:
    """pyserial's send_break with the Win32 results checked.

    pyserial ignores what SetCommBreak/ClearCommBreak return, so a break on a USB adapter
    unplugged before the reader noticed answered 200 (measured: both return 0, error 5).
    A closed port has `_port_handle` None, which SetCommBreak fails like a dead handle.
    """
    import ctypes
    from ctypes import wintypes

    # Not pyserial's WinDLL: without use_last_error the error code is read after other
    # Python code has run, and may be someone else's.
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetCommBreak.argtypes = k32.ClearCommBreak.argtypes = [wintypes.HANDLE]
    handle = ser._port_handle
    try:
        if not k32.SetCommBreak(handle):
            # Built before the finally: ClearCommBreak overwrites the saved error.
            raise serial.SerialException(
                f"SetCommBreak failed ({ctypes.WinError(ctypes.get_last_error())})")
        time.sleep(seconds)
    finally:
        # Always released, even after a failed set: a line left in break is a held reset.
        cleared = k32.ClearCommBreak(handle)
    if not cleared:
        raise serial.SerialException(
            f"ClearCommBreak failed ({ctypes.WinError(ctypes.get_last_error())})")


_CONSOLES = "/sys/class/tty/console/active"     # the ttys the kernel logs to


def _kept_open(path: str) -> bool:
    """Whether whatever serves this tty may keep it open itself: a pty's server (socat,
    `mcu-sim --pty`), or `rfcomm connect` for a Bluetooth port."""
    return path.startswith(("/dev/pts/", "/dev/rfcomm"))


def _can_lock_tty(device: str) -> bool:
    """Whether TIOCEXCL can go on `device` without outliving a killed daemon.

    The kernel drops the flag at the tty's last close, so it must not be set on a tty that
    something else keeps open for good: a pty lives as long as its master, and a serial
    console is held by the kernel. Killed there, the daemon left the port busy to everyone,
    itself included (measured on both). Those get pyserial's flock alone, which always dies
    with the process.
    """
    if sys.platform != "linux":
        return False
    real = os.path.realpath(device)
    if _kept_open(real):
        return False
    try:
        with open(_CONSOLES, encoding="ascii") as fh:
            return os.path.basename(real) not in fh.read().split()
    except OSError:
        return True     # no console driver


def _program_holding(device: str, ours: bool = False) -> str | None:
    """`name (pid N)` of another process that has `device` open, None if none is visible.
    With `ours`, this process counts too.

    From /proc, so on Linux only, and blind to other users' processes unless we are root.
    readlink, never stat: a stat through an fd can block on a dead network mount.
    """
    if sys.platform != "linux":
        return None
    real = os.path.realpath(device)
    me = str(os.getpid())
    try:
        pids = os.listdir("/proc")
    except OSError:
        return None         # not mounted: the locks still work
    for pid in pids:
        if not pid.isdigit() or (pid == me and not ours):
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue        # not ours to read, or gone
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") != real:
                    continue
                if pid == me:
                    return "this MCUscope, under another alias"
                with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
                    return f"{fh.read().strip()} (pid {pid})"
            except OSError:
                continue
    return None


def _busy(device: str, holder: str | None) -> serial.SerialException:
    holder = holder or "another program (not visible to MCUscope)"
    return serial.SerialException(errno.EBUSY, f"{device} is already open in {holder}")


def open_link(device: str, baud: int) -> Link:
    """Open `device` and wrap it. Raises whatever pyserial raises.

    A local port is opened for this process alone, as Windows does by itself: two readers
    of one tty each get part of the bytes, and neither can tell.
    """
    def opened(**extra: Any) -> SerialLink:
        return SerialLink(serial.serial_for_url(
            device, baudrate=baud, timeout=READ_TIMEOUT, write_timeout=WRITE_TIMEOUT, **extra
        ), device)

    if os.name != "posix" or is_url_device(device):
        return opened()
    # Asked before the open, which would raise DTR and so reset some boards.
    scan = not _kept_open(os.path.realpath(device))
    if scan and (holder := _program_holding(device)):
        raise _busy(device, holder)
    try:
        link = opened(exclusive=True)
    except serial.SerialException as exc:
        # EAGAIN: the flock is taken. EBUSY: the kernel's lock.
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY):
            raise _busy(device, _program_holding(device, ours=True)) from exc
        raise
    link.lock_tty()
    # Again, for an open that came between: with the lock on, no later one can. Sharing the
    # port would lose bytes, and the kernel's lock would outlive a killed daemon.
    if scan and (holder := _program_holding(device)):
        link.close()
        raise _busy(device, holder)
    return link


# -- a link whose bytes come from somewhere other than a port ----------------------------


class SourceLink(Link):
    """A Link fed by a `source` object instead of a transport.

    The source answers two questions and nothing else:

        feed(data: bytes) -> bytes    what the far end replies to bytes we sent
        poll() -> bytes               what the far end emits unprompted, right now

    `poll` returning `b""` is "nothing yet", which becomes a read timeout. Either method
    may raise to model the link failing, and `poll` may return a `BurstThenError` to fail
    *during the drain* with complete lines already buffered.

    A source rather than another Link subclass, so the read/drain contract is implemented
    once: two implementations of it disagreed about EOF.
    """

    def __init__(
        self,
        source: Any,
        device: str = "sim://",
        idle: float = 0.01,
        on_break: Callable[[float], None] | None = None,
    ) -> None:
        self.device = device
        self._source = source
        self._idle = idle
        # A source has no line to hold low, so a break is otherwise unobservable and a
        # break that never reached the transport would pass every test.
        self._on_break = on_break
        # read() is on the reader thread and write() on a write-pool thread; both reach the
        # source, which a socket transport never had to survive. Unlocked, poll_events swaps
        # the simulator's async_lines out from under handle_line, and a reply lands in
        # _inbox between the read and the clear.
        self._lock = threading.Lock()
        self._inbox = bytearray()             # replies from feed(), delivered before poll()
        self._buf = bytearray()               # received, not yet handed to read/drain
        self._drain_error: Exception | None = None
        self.closed = False

    def read(self, n: int) -> bytes:
        with self._lock:
            if not self._buf:
                # Anything already received stays buffered for the next read, the way bytes
                # sit in a transport: only an empty buffer asks the source for more.
                self._drain_error = None
                if self._inbox:
                    self._buf += self._inbox
                    self._inbox.clear()
                else:
                    item = self._source.poll()
                    if isinstance(item, BurstThenError):
                        self._buf += item.data
                        self._drain_error = item.error
                    else:
                        self._buf += item
            if self._buf:
                head = bytes(self._buf[:n])
                del self._buf[:n]
                return head
        # A read timeout, and the sleep is outside the lock so a write is not held up by it.
        # It keeps the reader thread off a spin: a socket blocks in recv for READ_TIMEOUT,
        # an in-process source answers instantly.
        time.sleep(self._idle)
        return b""

    def drain(self, buf: bytearray) -> None:
        with self._lock:
            take = max(0, READ_CHUNK - len(buf))
            buf += self._buf[:take]
            del self._buf[:take]        # a burst past READ_CHUNK arrives on the next read
            if self._drain_error is not None:
                error, self._drain_error = self._drain_error, None
                raise error

    def write(self, data: bytes) -> None:
        with self._lock:
            if self.closed:
                raise serial.SerialException("write to a closed link")
            self._inbox += self._source.feed(data)

    # cancel_read / cancel_write are Link's, answering False: this stands in for a URL
    # transport, whose pyserial handlers do not implement them either.

    def send_break(self, seconds: float) -> bool:
        """Accept the break and do nothing: a source has no line to hold low.

        True rather than Link's False, so the sim exercises the success path end to end.
        Deliberately does not sleep: the duration is the wire's, not the harness's.
        """
        with self._lock:
            if self.closed:
                raise serial.SerialException("break on a closed link")
            if self._on_break is not None:
                self._on_break(seconds)
        return True

    def close(self) -> None:
        # Only write() checks `closed`. A read after close means stop() took the handle
        # from a reader that outlived its join, and that reader is already on its way out;
        # refusing the read would only add a read-error sys row to that teardown.
        with self._lock:
            self.closed = True


@dataclass
class BurstThenError:
    """A burst that arrives and then the link fails *during the drain*.

    The case that costs a real response if it is handled wrongly: at EOF a `socket://`
    port reports readable and pyserial raises from inside the drain with complete lines
    already sitting in the buffer, so a reader that posts only on success throws that
    burst away (SPEC 3.2 requires the logging half).
    """

    data: bytes
    error: Exception
