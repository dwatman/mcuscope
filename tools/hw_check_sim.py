"""The simulated board of `hw_check.py --rehearse`: one that can be unplugged and reset.

mcu-sim answers more commands, but keeps its link through a reset and never runs out of room.
This one models what the guided checks look at: the ticks, the boot lines, and a transmit
buffer drained at the baud rate, whose losses are announced the way monitor.c does (SPEC 2.3).
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time

FIRST_LINE = "rehearsal firmware 1.0 boot"
VERSION = "0.6.1"
RING = 1024             # transmit buffer, in bytes
# Half the usual speed: a check has to send faster than this to fill the buffer, and a busy
# Windows computer manages about 250 commands a second.
BAUD = 57600
BYTES_PER_S = BAUD // 10
STEP_BYTES = 12         # what goes out in 2 ms
NATIVE_AWAY_S = 1.0     # how long a board's own USB is gone at a reset


class Board:
    """`kind` is adapter (the link outlives a reset) or native (it does not).

    `faults` breaks it on purpose, so that a test can see a check fail: silent-drop,
    no-first-line, stays-away, no-ticks, deaf-after-burst, slow-boot (3 s without a word),
    falls-silent (at the first time the link closes).
    """

    def __init__(self, kind: str, faults: tuple[str, ...] = ()) -> None:
        self.kind = kind
        self.faults = faults
        self._lock = threading.RLock()
        self._listener: socket.socket | None = None
        self._link: socket.socket | None = None
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self._port = probe.getsockname()[1]
        self.device = f"socket://127.0.0.1:{self._port}"
        self._back_at: float | None = None
        self._silent = False
        self._boot()
        self.plug()
        if "slow-boot" not in faults:
            # Up for a while: a reset within 2 s of the boot can come back with a tick no lower.
            self._t0 -= 20
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    # -- what a person does to it

    def unplug(self) -> None:
        with self._lock:
            for sock in (self._link, self._listener):
                if sock is not None:
                    sock.close()
            self._link = self._listener = None

    def plug(self) -> None:
        with self._lock:
            if self._listener is not None:
                return
            if self.kind == "native":
                self._boot()
            listener = socket.socket()
            # On Windows this option would let another program share the port instead.
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", self._port))
            listener.listen(1)
            listener.setblocking(False)
            self._listener = listener

    def reset(self) -> None:
        with self._lock:
            if self.kind == "native":
                self.unplug()
                if "stays-away" not in self.faults:
                    self._back_at = time.monotonic() + NATIVE_AWAY_S
            else:
                self._boot()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)
        self.unplug()

    # -- the firmware

    def _boot(self) -> None:
        self._t0 = time.monotonic()
        self._ring = bytearray()
        self._rx = bytearray()
        self._sent_at = self._t0
        self._next = {"plot": 0, "can": 0, "text": 1000}
        self._dropped = self._told = 0
        self._told_at = -1000
        self._reply: bytes | None = None
        self._reply_at = 0
        self._deaf = False
        # On its own USB it waits for the port to be opened before it prints, as
        # docs/FIRMWARE.md advises.
        self._opened = self.kind == "adapter"
        self._hello = [] if "no-first-line" in self.faults else [FIRST_LINE]
        self._hello += ["clock: 64 MHz", "app: ready"]

    @property
    def _ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def _put(self, line: bytes) -> bool:
        if len(self._ring) + len(line) > RING:
            return False
        self._ring += line
        return True

    def _say(self, text: str) -> None:
        """A line of the monitor's: lost and counted when it does not fit, or when a reply has
        been waiting for 50 ms."""
        waiting = self._reply is not None and self._ms - self._reply_at >= 50
        if waiting or not self._put(text.encode() + b"\n"):
            self._dropped += 1

    def _step(self) -> None:
        now = self._ms
        if not self._opened or self._silent or ("slow-boot" in self.faults and now < 3000):
            self._rx.clear()
            return
        if self._reply is not None:
            if self._put(self._reply):
                self._reply = None
            elif now - self._reply_at >= 250:
                self._reply = None
                self._dropped += 1
        news = self._dropped - self._told
        if news and now - self._told_at >= 1000 and "silent-drop" not in self.faults:
            if self._put(b"!e txdrop %d\n" % news):
                self._told, self._told_at = self._told + news, now
        while self._hello:
            self._say(self._hello.pop(0))
        for name, period in (("plot", 20), ("can", 100), ("text", 1000)):
            if now < self._next[name]:
                continue
            self._next[name] = now + period
            if name == "text":
                self._say("app: alive")
            elif "no-ticks" not in self.faults:
                self._say(f"!p {now} level={now % 500} load={now % 70}" if name == "plot"
                          else f"!can {now} - 100 {now & 0xFFFF:04X}")
        while self._reply is None and b"\n" in self._rx:
            line, _, rest = bytes(self._rx).partition(b"\n")
            self._rx = bytearray(rest)
            self._command(line.decode("ascii", "replace"))

    def _command(self, line: str) -> None:
        words = line.lstrip(">").split()
        if not line.startswith(">") or len(words) < 2 or self._deaf:
            return
        said = "ERR 1 badcmd"
        if words[1] == "ping":
            said = "OK monitor 1 rehearsal"
        elif words[1] == "info":
            lost = f" txdrop={self._dropped}" if self._dropped else ""
            said = f"OK up={self._ms} can=1 mon={VERSION}{lost}"
        reply = f"<{words[0]} {said}\n".encode()
        if not self._put(reply):
            self._reply, self._reply_at = reply, self._ms
            self._deaf = "deaf-after-burst" in self.faults

    # -- the link

    def _serve(self) -> None:
        while not self._stop.wait(0.002):
            with self._lock:
                if self._back_at is not None and time.monotonic() >= self._back_at:
                    self._back_at = None
                    self.plug()
                if self._listener is not None or self.kind == "adapter":
                    self._run()

    def _run(self) -> None:
        """Catch up with the clock in steps of 2 ms. A sleep takes 16 ms on Windows, and in one
        step of that length the buffer would drain far enough to never be full."""
        self._receive()
        now = time.monotonic()
        room = int((now - self._sent_at) * BYTES_PER_S)
        if room:
            self._sent_at = now
        while True:
            self._send(min(room, STEP_BYTES))
            self._step()
            room -= STEP_BYTES
            if room <= 0:
                return

    def _receive(self) -> None:
        if self._link is None and self._listener is not None:
            with contextlib.suppress(BlockingIOError):
                self._link = self._listener.accept()[0]
                self._link.setblocking(False)
                self._link.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._opened = True
        if self._link is None:
            return
        try:
            got = self._link.recv(4096)
            if not got:
                raise ConnectionError
            self._rx += got
        except BlockingIOError:
            pass
        except OSError:
            self._hang_up()

    def _send(self, room: int) -> None:
        if self._link is None:
            if self.kind == "adapter":
                del self._ring[:room]       # out of the pin, into nothing
            return
        try:
            if room and self._ring:
                del self._ring[:self._link.send(self._ring[:room])]
        except BlockingIOError:
            pass
        except OSError:
            self._hang_up()

    def _hang_up(self) -> None:
        self._link.close()
        self._link = None
        self._silent = "falls-silent" in self.faults
