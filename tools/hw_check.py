#!/usr/bin/env python3
"""Guided test of MCUscope with a real board: plug it in and follow the prompts.

    cd host
    uv run python ../tools/hw_check.py                       # asks what to test
    uv run python ../tools/hw_check.py --board               # a board on a serial port
    uv run python ../tools/hw_check.py --pc                  # this computer, no board needed
    uv run python ../tools/hw_check.py --rehearse adapter    # the same steps, simulated board
    uv run python ../tools/hw_check.py --resume              # go on with the newest run

Everything runs on a daemon of its own, with its own port number, config and capture, so the
user's daemon and capture are not touched. To the board it sends `ping` and `info` only:
never a command that drives a pin or a bus. Opening the port can reset a board all the same.

Results go to ~/mcuscope-hw-check/<date>-<what>/, after every check: report.md to read or hand
over, results.json for --resume, and the daemon's capture and logs. docs/HARDWARE_CHECK.md
says what each check is for. The simulated board is hw_check_sim.py.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import filecmp
import http.client
import importlib.util
import json
import os
import platform
import re
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hw_check_sim

REPO = Path(__file__).resolve().parent.parent
HOST = REPO / "host"
RESULTS = Path.home() / "mcuscope-hw-check"
ALIAS = "board"
WINDOWS = sys.platform == "win32"
TEXT = {"encoding": "utf-8", "errors": "replace"}
DATA_LINE = re.compile(r"^!(p|pd|ps|can\d?) ")
TICK_LINE = re.compile(r"^!(p|ps|can\d?) |^!m @")

# The second program of the port lock checks. It holds the port until its stdin closes.
OPENER = """
import sys, serial
try:
    s = serial.Serial(sys.argv[1], int(sys.argv[2]), timeout=1)
except Exception as exc:
    print("refused:", exc, flush=True)
    raise SystemExit(1)
print("opened", flush=True)
sys.stdin.read()
s.close()
"""


class Skip(Exception):
    """This check does not apply, or the user skipped it."""


class Failed(Exception):
    """This check cannot go on."""


class Quit(Exception):
    """The user stops here; --resume goes on."""


# ---- talking to the user --------------------------------------------------------------------


class Ui:
    """Prompts and output. `auto` answers every question with its default (a rehearsal)."""

    def __init__(self, auto: bool = False) -> None:
        self.auto = auto

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def ask(self, prompt: str, default: str = "") -> str:
        if self.auto:
            self.say(f"{prompt} {default}")
            return default
        try:
            return input(f"{prompt} ").strip() or default
        except EOFError:
            raise Quit from None

    def choose(self, prompt: str, options: dict[str, str], default: str) -> str:
        """One of `options` (key: meaning) by its first letter or key."""
        listed = ", ".join(f"{k} = {v}" for k, v in options.items())
        while True:
            answer = self.ask(f"{prompt} [{listed}; Enter = {default}]", default).lower()
            if answer in options:
                return answer
            self.say(f"  Please answer one of: {', '.join(options)}")

    def yes(self, prompt: str, default: str = "y") -> bool:
        """A yes or no question; s skips the check, q quits."""
        answer = self.choose(prompt, {"y": "yes", "n": "no", "s": "skip", "q": "quit"}, default)
        if answer == "s":
            raise Skip("skipped by the user")
        if answer == "q":
            raise Quit
        return answer == "y"


# ---- the daemon under test ------------------------------------------------------------------


@dataclass
class Ran:
    code: int
    out: str
    err: str

    @property
    def json(self) -> dict[str, Any]:
        try:
            found = json.loads(self.out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {}
        return found if isinstance(found, dict) else {}

    @property
    def why(self) -> str:
        """The error for a report, on one line."""
        text = self.json.get("error") or self.err.strip() or self.out.strip()
        return f"exit {self.code}: " + " ".join(str(text).split())[:300]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Daemon:
    """The daemon this script starts: its own port, config, capture and logs under `home`."""

    def __init__(self, home: Path) -> None:
        self.home = home
        home.mkdir(parents=True, exist_ok=True)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("MCUSCOPE_", "MCUSCOPED_"))}
        self.env |= {"MCUSCOPE_CONFIG_DIR": str(home), "MCUSCOPE_DATA_DIR": str(home),
                     "MCUSCOPE_CACHE_DIR": str(home), "MCUSCOPE_UPDATE_CHECK": "0",
                     "MCUSCOPE_URL": self.url, "PYTHONIOENCODING": "utf-8"}

    def mcu(self, *args: str, json_out: bool = True) -> Ran:
        """Run the real command line, as a user would."""
        flag = ["--json"] if json_out else []
        done = subprocess.run([sys.executable, "-m", "mcuscope.cli", *flag, *args],
                              env=self.env, capture_output=True, timeout=120,
                              stdin=subprocess.DEVNULL, check=False, **TEXT)
        return Ran(done.returncode, done.stdout, done.stderr)

    def status(self) -> dict[str, Any] | None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"{self.url}/status", timeout=5) as answer:
                return json.load(answer)
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def board(self) -> dict[str, Any]:
        """The board's entry in /status; {} when there is none."""
        ports = (self.status() or {}).get("ports", [])
        return next((p for p in ports if p["alias"] == ALIAS), {})

    def start(self, *args: str) -> None:
        if self.status() is None:
            ran = self.mcu("daemon", "start", *args)
            if ran.code:
                raise Failed(f"the daemon did not start: {ran.why}")

    def stop(self) -> None:
        if self.status() is not None:
            self.mcu("daemon", "stop")

    def mark(self, text: str) -> int:
        ran = self.mcu("mark", text)
        if "line_id" not in ran.json:
            raise Failed(f"`mcu mark` failed: {ran.why}")
        return ran.json["line_id"]

    def lines(self, since: int, *args: str) -> list[dict[str, Any]]:
        """Stored lines after `since`, oldest first."""
        ran = self.mcu("lines", "--since-id", str(since), "--limit", "5000", "--order", "asc",
                       *args)
        if ran.code:
            raise Failed(f"`mcu lines` failed: {ran.why}")
        return ran.json.get("lines", [])


# ---- a run ----------------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    title: str
    run: Callable[[Run], None]
    where: str          # board, or pc
    kind: str = ""      # adapter or native: only for that kind of board


class Run:
    """One pass over the checks for one board, or for one computer."""

    def __init__(self, ui: Ui, folder: Path, facts: dict[str, Any],
                 sim: hw_check_sim.Board | None = None) -> None:
        self.ui = ui
        self.folder = folder
        self.facts = facts
        self.sim = sim
        self.results: dict[str, dict[str, Any]] = {}
        self.daemon = Daemon(folder / "daemon")
        self.bad: list[str] = []
        self.notes: list[str] = []
        self.patience = 180.0       # seconds given to a person before asking again
        self.notice_wait = 25.0     # a txdrop notice waits up to 16 s after the one before it

    # -- recording

    def expect(self, ok: Any, text: str, detail: str = "") -> bool:
        """One thing that has to hold. The check goes on either way."""
        self.ui.say(f"  {'ok  ' if ok else 'FAIL'}  {text}" + (f" ({detail})" if detail else ""))
        if not ok:
            self.bad.append(text + (f" ({detail})" if detail else ""))
        return bool(ok)

    def need(self, ok: Any, text: str, detail: str = "") -> None:
        """As expect, for something the rest of the check stands on."""
        if not self.expect(ok, text, detail):
            raise Failed("")

    def note(self, text: str) -> None:
        self.ui.say(f"  note  {text}")
        self.notes.append(text)

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        data = {"facts": self.facts, "results": self.results}
        for name, text in (("results.json", json.dumps(data, indent=1) + "\n"),
                           ("report.md", report(self.facts, self.results))):
            part = self.folder / (name + ".part")
            part.write_text(text, encoding="utf-8", newline="\n")
            part.replace(self.folder / name)

    # -- waiting

    def until(self, found: Callable[[], Any], timeout: float) -> Any:
        """The first true answer of `found`, or its last one after `timeout` seconds."""
        end = time.monotonic() + timeout
        while not (got := found()) and time.monotonic() < end:
            time.sleep(0.1)
        return got

    def person(self, do: str, found: Callable[[], Any], act: Callable[[], None] | None = None,
               ) -> Any:
        """Ask for something to be done to the board, and see it happen without a keypress."""
        self.ui.say(f"\n  >>> {do}")
        if self.sim is not None and act is not None:
            self.ui.say("      (rehearsal: the simulated board does it)")
            act()
        else:
            self.ui.say("      I am watching for it. Ctrl-C if you cannot.")
        while not (got := self.until(found, self.patience)):
            if self.ui.auto:
                raise Failed(f"not seen: {do}")
            answer = self.ui.choose("  I have not seen it yet.", {
                "w": "keep waiting", "f": "I did it: count this as a failure", "s": "skip",
                "q": "quit"}, "w")
            if answer == "f":
                raise Failed(f"MCUscope did not notice: {do}")
            if answer == "s":
                raise Skip("skipped by the user")
            if answer == "q":
                raise Quit
        return got

    # -- the board

    @property
    def device(self) -> str:
        return self.facts["device"]

    @property
    def real(self) -> bool:
        """A serial port of this computer, not a rehearsal's socket."""
        return "://" not in self.device

    def connected(self) -> bool:
        return bool(self.daemon.board().get("connected"))

    def attach(self, *args: str) -> Ran:
        where = args or (self.device,)
        return self.daemon.mcu("attach", *where, "--alias", ALIAS, "--baud",
                               str(self.facts["baud"]))

    def attach_saved(self) -> Ran:
        return self.attach(self.device, "--save")

    def ready(self) -> None:
        """The daemon runs and the board is connected, whatever the last check left behind."""
        self.daemon.start()
        if not self.connected():
            ran = self.attach()
            if ran.code:
                raise Failed(f"cannot attach {self.device}: {ran.why}")
        if not self.until(self.connected, 15):
            why = self.daemon.board().get("disconnect_detail") or "no reason given"
            raise Failed(f"{self.device} does not open: {why}")

    def answers(self, within: float = 10.0) -> bool:
        """Whether the board answers a ping within `within` seconds, as one that boots does."""
        if not self.facts.get("monitor"):
            return bool(self.until(lambda: self.daemon.board().get("lines_rx"), within))
        return bool(self.until(lambda: self.daemon.mcu("cmd", "ping").code == 0, within))

    def alive(self, when: str) -> None:
        what = "answers a ping" if self.facts.get("monitor") else "sends lines"
        self.expect(self.answers(), f"the board {what} {when}")

    def info(self) -> dict[str, str]:
        ran = self.daemon.mcu("cmd", "info")
        if ran.code:
            raise Failed(f"`mcu cmd info` failed: {ran.why}")
        words = str(ran.json.get("data", "")).split()
        return dict(w.split("=", 1) for w in words if "=" in w)

    @contextlib.contextmanager
    def other_program(self):
        """Another program opens the port, and keeps it if it can: yields (opened, pid, text)."""
        path = self.daemon.board().get("resolved_device") or self.device
        child = subprocess.Popen([sys.executable, "-c", OPENER, path, str(self.facts["baud"])],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, **TEXT)
        try:
            text = child.stdout.readline().strip()
            yield text == "opened", child.pid, text
        finally:
            with contextlib.suppress(OSError):
                child.stdin.close()
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            child.stdout.close()

    def port_is_free(self, when: str) -> None:
        if not self.real:
            return
        with self.other_program() as (opened, _pid, text):
            self.expect(opened, f"another program can open the port {when}", text)

    def port_is_locked(self, when: str) -> None:
        if not self.real:
            return
        if not WINDOWS and os.geteuid() == 0:
            self.note("the lock was not tried: root gets past it. Run this as a normal user.")
            return
        with self.other_program() as (opened, _pid, text):
            self.expect(not opened, f"another program cannot open the port {when}", text)

    def reset_seen(self, do: str, act: Callable[[], None] | None) -> None:
        """A reset behind an adapter: found by the ticks, or told by the user without them."""
        since = self.daemon.mark("hw-check reset")
        resets = self.daemon.board()["resets"]
        if self.facts.get("ticks"):
            pivot = self.person(do, lambda: tick_rows(self, since), act)[0]["id"]
            self.expect(self.until(lambda: self.daemon.board()["resets"] > resets, 5),
                        "`mcu status` counts the reset")
        else:
            self.ui.say(f"\n  >>> {do}")
            self.ui.ask("      Press Enter when the board has started again.")
            pivot = self.daemon.mark("hw-check reset done")
        time.sleep(2)
        self.alive("after the reset")
        self.expect(self.connected(), "the port stayed connected")
        down = [r["raw"] for r in self.daemon.lines(since, "--chan", "sys")
                if "disconnected" in r["raw"]]
        self.expect(not down, "with no disconnect meanwhile", "; ".join(down[:2]))
        show_boot(self, since, pivot)

    # -- the simulator, for the checks of this computer

    def sim_daemon(self) -> None:
        self.daemon.start("--sim")

    def sim_session(self) -> None:
        """An ended session called `run`, with a few seconds of lines."""
        names = [s["name"] for s in self.daemon.mcu("session", "list").json.get("sessions", [])]
        if "run" not in names:
            self.daemon.mcu("session", "start", "run")
            time.sleep(3)
            self.daemon.mcu("session", "stop", "run")

    # -- running

    def one(self, check: Check) -> None:
        """Run one check, let the user repeat it, and record how it went."""
        while True:
            self.bad, self.notes = [], []
            self.ui.say(f"\n=== {check.name}: {check.title}")
            began = time.monotonic()
            status, reason = "pass", ""
            try:
                if check.where == "board":
                    self.ready()
                check.run(self)
            except Skip as exc:
                status, reason = "skip", str(exc)
            except Failed as exc:
                reason = str(exc)
                if reason:
                    self.expect(False, reason)
            except KeyboardInterrupt:
                answer = self.ui.choose("\n  Interrupted.", {
                    "s": "skip this check", "r": "run it again", "q": "quit"}, "s")
                if answer == "q":
                    raise Quit from None
                if answer == "r":
                    continue
                status, reason = "skip", "skipped by the user"
            except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError,
                    KeyError) as exc:
                self.expect(False, f"the check broke off: {type(exc).__name__}: {exc}")
            if self.bad:
                status = "fail"
            self.results[check.name] = {
                "title": check.title, "status": status, "reason": reason, "failed": self.bad,
                "notes": self.notes, "seconds": round(time.monotonic() - began, 1),
                "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            self.save()
            self.ui.say(f"  {status.upper()}" + (f": {reason}" if status == "skip" else ""))
            if status != "fail":
                return
            answer = self.ui.choose("  Next?", {
                "c": "go on", "r": "run this check again", "q": "quit"}, "c")
            if answer == "q":
                raise Quit
            if answer == "c":
                return


# ---- checks with a board --------------------------------------------------------------------


def check_connect(run: Run) -> None:
    """Lines arrive, the monitor answers, and which monitor it is."""
    port = run.until(lambda: (p := run.daemon.board()).get("rx_bytes") and p, 10)
    run.expect(port, "bytes arrive from the board",
               "" if port else "nothing in 10 s: check the wiring, or press its reset button")
    ran = run.daemon.mcu("cmd", "ping")
    run.facts["monitor"] = ran.code == 0
    if ran.code:
        run.note(f"no monitor answers, so only the plain text checks run: {ran.why}")
    else:
        info = run.info()
        run.facts["mon"] = info.get("mon", "")
        want = shipped_monitor()
        run.expect(info.get("mon") == want, f"the board runs the monitor files of {want}",
                   f"it says mon={info.get('mon', '(none, so older than 0.6.0)')}")
        run.note("mon= cannot tell apart two copies of one version: build from fresh files")
    time.sleep(3)
    port = run.daemon.board()
    run.expect(not port.get("rx_replaced"), "no unreadable bytes",
               f"rx_replaced={port.get('rx_replaced')}: wrong baud rate?")
    if port.get("rx_pending"):
        run.note(f"the port holds text with no line ending: {port['rx_pending']}")
    recent = [r["raw"] for r in run.daemon.mcu("lines", "--last-ms", "8000", "--limit",
                                               "5000").json.get("lines", [])
              if r["dir"] == "rx"]
    run.facts["ticks"] = any(TICK_LINE.match(raw) for raw in recent)
    run.facts["streams"] = any(DATA_LINE.match(raw) for raw in recent)
    if not run.facts["ticks"]:
        run.note("no plot or CAN lines seen, so resets cannot be told from the board's ticks")


def check_traffic(run: Run) -> None:
    """A minute of normal use: nothing dropped, every command answered."""
    before = run.daemon.board()
    since = run.daemon.mark("hw-check traffic")
    seconds = 5 if run.sim else 60
    run.ui.say(f"  Leave the board alone for {seconds} s.")
    end, waits, lost = time.monotonic() + seconds, [], []
    while time.monotonic() < end:
        if run.facts.get("monitor"):
            ran = run.daemon.mcu("cmd", "ping")
            if ran.code:
                lost.append(ran.why)
            else:
                waits.append(ran.json["latency_ms"])
        time.sleep(0.5)
    after = run.daemon.board()
    if run.facts.get("monitor"):
        run.expect(not lost, f"all {len(waits) + len(lost)} pings are answered",
                   f"{len(lost)} lost, the first with {lost[0]}" if lost else
                   f"median {statistics.median(waits):.1f} ms, slowest {max(waits):.1f} ms")
    grown = after["lines_rx"] - before["lines_rx"]
    run.expect(grown > 0, "lines arrived", f"{grown} in {seconds} s")
    for field in ("rx_dropped", "rx_replaced", "plot_undecodable", "can_undecodable",
                  "write_failures", "resets"):
        delta = after[field] - before[field]
        run.expect(delta == 0, f"{field} did not grow", f"by {delta}" if delta else "")
    down = [r["raw"] for r in run.daemon.lines(since, "--chan", "sys")
            if "disconnected" in r["raw"]]
    run.expect(not down, "the port stayed connected", "; ".join(down[:2]))


def check_lock(run: Run) -> None:
    """The port belongs to MCUscope while attached, and is lent by release."""
    if not run.real:
        raise Skip("a rehearsal has no serial port to lock")
    run.port_is_locked("while MCUscope has it")
    second = run.daemon.mcu("attach", run.device, "--alias", "second", "--baud",
                            str(run.facts["baud"]))
    if not run.expect(second.code == 1 and "already attached" in second.why,
                      "the same device under a second alias is refused", second.why):
        run.daemon.mcu("detach", "second")
    run.need(run.daemon.mcu("release", ALIAS).code == 0, "`mcu release` lets go of the port")
    with run.other_program() as (opened, pid, text):
        run.expect(opened, "another program can open the released port", text)
        run.daemon.mcu("reconnect", ALIAS)
        port = run.daemon.board()
        detail = port.get("disconnect_detail") or "no reason given"
        run.expect(not port.get("connected"),
                   "`mcu reconnect` does not open it while the other program has it", detail)
        if sys.platform == "linux":
            run.expect(f"pid {pid}" in detail, "and names the program that has it", detail)
    run.daemon.mcu("reconnect", ALIAS)
    run.expect(run.until(run.connected, 15), "`mcu reconnect` opens it once it is free")
    run.alive("after the reconnect")
    run.port_is_locked("after the reconnect")


def check_restart(run: Run) -> None:
    """A daemon restart keeps the port, and keeps a released one released."""
    def restarted() -> str:
        ran = run.daemon.mcu("daemon", "restart")
        run.need(ran.code == 0, "`mcu daemon restart` succeeds", "" if not ran.code else ran.why)
        return next((p["result"] for p in ran.json.get("ports", []) if p["alias"] == ALIAS),
                    "missing")

    result = restarted()
    run.expect(result in ("attached", "config"), "the port is attached again", result)
    run.expect(run.until(run.connected, 15), "and connected")
    run.alive("after the restart")
    run.daemon.mcu("release", ALIAS)
    result = restarted()
    run.expect(result == "released", "a released port is still released", result)
    run.port_is_free("while it is released")
    run.daemon.mcu("reconnect", ALIAS)
    run.expect(run.until(run.connected, 15), "`mcu reconnect` takes it back")


def check_kill(run: Run) -> None:
    """A daemon that dies leaves the port free, and a saved port comes back by itself."""
    saved = run.attach_saved()
    run.need(saved.code == 0 and saved.json.get("saved"), "`mcu attach --save` saves the port",
             "" if not saved.code else saved.why)
    run.need(run.until(run.connected, 15), "the port is connected")
    kept = run.daemon.mark("hw-check before the kill")
    pid = run.daemon.status()["pid"]
    # Ours: started by this run, and /status has just named it. SIGTERM ends it at once on
    # Windows; elsewhere it would be a clean stop.
    os.kill(pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)
    run.need(run.until(lambda: run.daemon.status() is None, 10), "the daemon is killed")
    run.port_is_free("after the daemon was killed")
    run.daemon.start()
    run.expect(run.until(run.connected, 15), "the next start opens the saved port by itself")
    run.alive("after the kill")
    rows = run.daemon.lines(kept - 1, "--chan", "marker")
    run.expect(any(r["id"] == kept for r in rows), "the lines from before the kill are kept")


def check_locked_stop(run: Run) -> None:
    """The daemon stops, and lets go of the port, while another program blocks the capture."""
    capture = sqlite3.connect(run.daemon.status()["db_path"], isolation_level=None, timeout=10)
    try:
        capture.execute("BEGIN IMMEDIATE")
        try:
            blocked = run.until(lambda: (run.daemon.status() or {}).get("db_locked_since"), 20)
            run.expect(blocked, "`mcu status` says that the capture is blocked")
            began = time.monotonic()
            ran = run.daemon.mcu("daemon", "stop")
            took = f"{time.monotonic() - began:.1f} s"
            run.expect(ran.code == 0, "`mcu daemon stop` works all the same",
                       took if not ran.code else f"{took}, {ran.why}")
            run.expect(run.until(lambda: run.daemon.status() is None, 5), "the daemon is gone")
            run.port_is_free("after that stop")
        finally:
            capture.execute("ROLLBACK")
        run.daemon.start()
        run.ready()
        run.alive("after the next start")
        state = capture.execute("PRAGMA quick_check").fetchone()[0]
        run.expect(state == "ok", "the capture is intact", state)
    finally:
        capture.close()


def check_unplug(run: Run) -> None:
    """USB cable out and in again, twice."""
    for turn in ("once", "a second time"):
        since = run.daemon.mark(f"hw-check unplug {turn}")
        run.person(f"Unplug the USB cable of the serial port ({turn}).",
                   lambda: not run.connected(), run.sim and run.sim.unplug)
        reason = run.daemon.board().get("disconnect_reason")
        run.expect(reason in ("read_error", "no_device", "open_failed", "connecting"),
                   "MCUscope noticed", str(reason))
        run.person("Plug it into the same USB socket again.", run.connected,
                   run.sim and run.sim.plug)
        run.expect(True, "the port is open again")
        run.alive("after the replug")
        run.port_is_locked("after the replug")
        rows = [r["raw"] for r in run.daemon.lines(since, "--chan", "sys")]
        run.expect(any("disconnected" in r for r in rows), "the capture says when it was away")


def check_socket(run: Run) -> None:
    """A port attached by USB serial number is found in another USB socket."""
    serial_number = run.facts.get("serial_number")
    if not serial_number:
        raise Skip("the port has no USB serial number")
    ran = run.attach("--serial", serial_number)
    run.need(ran.code == 0, "`mcu attach --serial` attaches it", "" if not ran.code else ran.why)
    try:
        run.need(run.until(run.connected, 15), "the port is connected")
        was = run.daemon.board().get("resolved_device")
        run.person("Unplug the USB cable of the serial port.", lambda: not run.connected())
        run.person("Plug it into a different USB socket.", run.connected)
        now = run.daemon.board().get("resolved_device")
        run.expect(True, "the port is open again", f"{was}, now {now}")
        run.alive("in the other socket")
    finally:
        run.daemon.mcu("detach", ALIAS)
    if not WINDOWS or was == now:
        return
    if run.ui.yes("  Windows gave it another COM number. Back in the first socket now?"):
        return
    run.facts["device"] = now


def show_boot(run: Run, since: int, pivot: int) -> None:
    """Let the user find the firmware's first boot line among the lines around a reset, then
    look for it the way a flash script does."""
    rows = [r for r in run.daemon.lines(since, "--no-data") if r["dir"] == "rx"]
    before = [r for r in rows if r["id"] < pivot][-12:]
    shown = before + [r for r in rows if r["id"] > pivot][:20 - min(len(before), 12)]
    if not shown:
        run.note("the board printed no text around the reset, so early lines were not judged")
        return
    run.ui.say("\n  What the board said around the reset:")
    for number, row in enumerate(shown, 1):
        text = "".join(c if c.isprintable() else "?" for c in row["raw"])[:90]
        run.ui.say(f"   {number:3}  {text}")
    default = "0"
    if run.sim:
        default = str(next((i for i, r in enumerate(shown, 1)
                            if r["raw"] == hw_check_sim.FIRST_LINE), 0))
    while True:
        answer = run.ui.ask("  Which number is the very first line your firmware prints at boot?\n"
                            "  (0 = it is missing or cut, Enter = it prints none)",
                            default if run.sim else "none")
        if answer == "none":
            run.note("the firmware prints nothing at boot, so early lines were not judged")
            return
        if answer.isdigit() and int(answer) <= len(shown):
            break
    if answer == "0":
        if run.facts["kind"] == "native":
            run.note("the first boot line was lost. That is expected on a board's own USB unless "
                     "the firmware waits for the port to be opened (docs/FIRMWARE.md)")
        else:
            run.expect(False, "the first boot line is in the capture")
        return
    run.expect(True, "the first boot line is in the capture")
    # The longest plain run of it: an argument cannot hold every byte a board can send.
    plain = max(re.findall(r"[ -~]+", shown[int(answer) - 1]["raw"]), key=len, default="")
    if not plain.strip():
        return
    pattern = re.escape(plain)
    ran = run.daemon.mcu("wait", "--since-id", str(since), "--match", pattern, "--timeout", "2000")
    run.expect(ran.code == 0, "`mcu wait --since-id` finds it after the fact",
               "" if not ran.code else ran.why)


def tick_rows(run: Run, since: int) -> list[dict[str, Any]]:
    return [r for r in run.daemon.lines(since, "--chan", "sys") if "target reset" in r["raw"]]


def check_reset(run: Run) -> None:
    """A reset of a board behind an adapter: the port stays, the ticks go back."""
    run.reset_seen("Press the board's reset button once.", run.sim and run.sim.reset)


def check_power(run: Run) -> None:
    """Power off and on behind an adapter that stays plugged in."""
    run.reset_seen("Switch the board's power off for 2 s and on again, with the USB cable of the "
                   "serial port left in. (Ctrl-C to skip if the USB cable powers the board.)",
                   run.sim and run.sim.reset)


def check_native_reset(run: Run) -> None:
    """A reset of a board that is its own serial port: one planned disconnect is accepted."""
    since = run.daemon.mark("hw-check native reset")
    began = time.time()

    def back() -> int:
        """The id of the row that says the port came back; 0 before that."""
        rows = run.daemon.lines(since, "--chan", "sys")
        gone = next((r["id"] for r in rows if "disconnected" in r["raw"]), None)
        return next((r["id"] for r in rows if gone and r["id"] > gone
                     and re.search(r"\bconnected\b", r["raw"])), 0)

    pivot = run.person("Press the board's reset button once, and wait.", back,
                       run.sim and run.sim.reset)
    run.alive("after the reset")
    time.sleep(2)
    window = ("assert", "--since-id", str(since), "--forbid", "hw-check never printed")
    ran = run.daemon.mcu(*window)
    run.expect(ran.code == 1 and ran.json.get("status") == "incomplete",
               "`mcu assert` alone calls the window incomplete", ran.json.get("status") or ran.why)
    ran = run.daemon.mcu(*window, "--expect-reset")
    run.expect(ran.code == 0 and ran.json.get("status") == "pass",
               "`mcu assert --expect-reset` accepts the reset",
               ran.json.get("reason") or ran.json.get("status") or ran.why)
    for gap in ran.json.get("disconnects", []):
        if gap.get("seconds") is not None:
            run.note(f"the port was away for {gap['seconds']:.2f} s")
    if run.facts.get("ticks"):
        run.expect(run.until(lambda: tick_rows(run, since), 5), "the ticks show the reset too")
    show_boot(run, since, pivot)

    # The same, judged while it happens.
    live = subprocess.Popen(
        [sys.executable, "-m", "mcuscope.cli", "--json", "assert", "--since-id",
         str(run.daemon.mark("hw-check live reset")), "--forbid", "hw-check never printed",
         "--expect-reset", "--timeout", "8000" if run.sim else "30000"],
        env=run.daemon.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, **TEXT)
    try:
        since = run.daemon.mark("hw-check second reset")
        run.person("Press reset once more, within 15 s.", back, run.sim and run.sim.reset)
        run.ui.say("  Waiting for the verdict (up to 30 s). Do not touch the board.")
        out = live.communicate(timeout=60)[0]
        got = Ran(live.returncode, out, "")
        run.expect(got.code == 0, "a live `mcu assert --expect-reset` passes over a reset",
                   got.json.get("reason") or got.json.get("status") or got.why)
    finally:
        if live.poll() is None:
            live.kill()
            live.communicate()
    run.note(f"two resets took {time.time() - began:.0f} s")


def check_txdrop(run: Run) -> None:
    """Fill the board's transmit buffer, and see it say how many lines it lost."""
    if not run.facts.get("monitor"):
        raise Skip("needs the monitor")
    if not run.facts.get("mon"):
        raise Skip("the board's monitor is older than 0.6.0, which has no txdrop notice")
    before = run.info()
    lost_before = int(before.get("txdrop", 0))
    since = run.daemon.mark("hw-check txdrop")
    if run.facts["kind"] == "native":
        run.ui.say("  Leaving the port closed for 5 s: the board's lines have nowhere to go.")
        run.daemon.mcu("release", ALIAS)
        time.sleep(5)
        run.daemon.mcu("reconnect", ALIAS)
        run.need(run.until(run.connected, 15), "the port is open again")
    # `info` changes nothing and its reply is several times as long as the command, so asking
    # faster than the line can carry the replies fills the buffer behind the plot and CAN lines.
    reply = len(" ".join(f"{k}={v}" for k, v in before.items())) + 10
    rate = 2 * run.facts["baud"] / 10 / reply
    sent = flood(run.daemon, rate, 1.5)
    run.expect(run.answers(), "the board still answers after the burst", f"{sent} commands")
    after = run.info()
    run.expect(int(after["up"]) >= int(before["up"]), "and did not restart")
    replies = [r for r in run.daemon.lines(since, "--chan", "resp")
               if r["raw"].startswith(f"<{BURST_SEQ} ")]
    run.note(f"{len(replies)} of {sent} burst commands were answered (the board's receive "
             "buffer may lose some at this rate)")

    def told() -> int:
        return sum(int(r["raw"].split()[2]) for r in run.daemon.lines(since, "--match",
                                                                     r"^!e txdrop \d+$"))

    def agrees() -> bool:
        return told() == int(run.info().get("txdrop", 0)) - lost_before

    same = run.until(agrees, run.notice_wait)
    lost = int(run.info().get("txdrop", 0)) - lost_before
    if not lost:
        raise Skip("no line was lost, so there was nothing to announce: the board sends too few "
                   "plot or CAN lines, or its USB is faster than the burst")
    run.expect(same, "`!e txdrop` announced every lost line", f"{told()} announced, {lost} lost")


BURST_SEQ = 60001       # far above what the daemon has reached; it counts from 1


def flood(daemon: Daemon, rate: float, seconds: float) -> int:
    """Send `info` without waiting for answers, at `rate` a second. Returns how many went out."""
    link = http.client.HTTPConnection("127.0.0.1", daemon.port, timeout=10)
    body = json.dumps({"port": ALIAS, "line": f">{BURST_SEQ} info"})
    began, sent = time.monotonic(), 0
    try:
        while (now := time.monotonic() - began) < seconds:
            if sent > now * rate:
                time.sleep(0.001)
                continue
            link.request("POST", "/send", body, {"Content-Type": "application/json"})
            answer = link.getresponse()
            text = answer.read()
            if answer.status != 200:
                raise Failed(f"/send answered {answer.status}: {text[:200]!r}")
            sent += 1
    finally:
        link.close()
    return sent


# ---- checks of this computer ----------------------------------------------------------------


def check_pc_tests(run: Run) -> None:
    """The capture lock's own tests, on this computer."""
    tests = HOST / "tests"
    if not tests.is_dir() or importlib.util.find_spec("pytest") is None:
        raise Skip("needs a source checkout with the test dependencies: uv pip install -e .[dev]")
    run.ui.say("  Running the capture lock tests (up to a minute).")
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_capture_lock.py",
                           "tests/test_lockfile_identity.py"], cwd=HOST, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=600, check=False, **TEXT)
    (run.folder / "pytest.txt").write_text(done.stdout + done.stderr, encoding="utf-8",
                                           newline="\n")
    last = next((x for x in reversed(done.stdout.splitlines()) if x.strip()), "no output")
    run.expect(done.returncode == 0, "the capture lock tests pass", last.strip("= "))


def check_pc_second(run: Run) -> None:
    """A second daemon on the same capture is refused."""
    run.sim_daemon()
    pid = run.daemon.status()["pid"]
    child = subprocess.Popen([sys.executable, "-m", "mcuscope.daemon", "--port",
                              str(free_port()), "--sim"], env=run.daemon.env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, **TEXT)
    try:
        said = " ".join(child.communicate(timeout=30)[0].split())
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        raise Failed("the second daemon went on running") from None
    run.expect(child.returncode != 0 and "already in use" in said,
               "a second daemon on the same capture stops at once", said[-300:])
    run.expect(re.search(rf"\b{pid}\b", said), "and names the first one's pid", f"pid {pid}")
    run.expect(run.daemon.status(), "the first one still runs")


def check_pc_export(run: Run) -> None:
    """An export sent to a file by the shell has the bytes of one written with -o."""
    run.sim_daemon()
    run.sim_session()
    shell, written = run.folder / "shell.csv", run.folder / "written.csv"
    command = [sys.executable, "-m", "mcuscope.cli", "log", "export", "--session", "run", "--csv"]
    with shell.open("wb") as out:
        done = subprocess.run(command, env=run.daemon.env, stdout=out, stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, timeout=120, check=False)
    run.need(done.returncode == 0, "the export to the shell's file succeeds")
    ran = run.daemon.mcu("log", "export", "--session", "run", "--csv", "-o", str(written),
                         json_out=False)
    run.need(ran.code == 0, "the export with -o succeeds", "" if not ran.code else ran.why)
    size = f"{shell.stat().st_size} and {written.stat().st_size} bytes"
    run.expect(shell.stat().st_size > 200 and filecmp.cmp(shell, written, shallow=False),
               "the two files are the same", size)


def check_pc_stalled(run: Run) -> None:
    """A browser that stops reading makes the daemon drop and count, not grow."""
    home = Daemon(run.folder / "stalled")
    port = free_port()
    board = subprocess.Popen([sys.executable, "-m", "mcuscope.sim", "--tcp-port", str(port),
                              "--flood", "20000"], env=home.env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        home.start()
        ran = home.mcu("attach", f"socket://127.0.0.1:{port}", "--alias", ALIAS)
        run.need(ran.code == 0 and run.until(lambda: home.board().get("connected"), 15),
                 "a simulated board floods a second daemon")
        run.ui.say("  Stalling a client for 20 s.")
        with stalled_client(home.port) as client:
            pid = home.status()["pid"]
            base = memory_mb(pid)
            time.sleep(20)
            dropped, grown = home.status()["ws_dropped"], memory_mb(pid) - base
            run.expect(dropped > 0, "the daemon drops lines for it and counts them", f"{dropped}")
            run.expect(grown < 400, "its memory stays bounded", f"{grown:+.0f} MB in 20 s")
            run.expect(hears_gap(client), "the client is told of the gap when it reads again")
        run.expect(home.board().get("connected"), "the capture went on")
    finally:
        home.stop()
        board.kill()
        board.wait()


@contextlib.contextmanager
def stalled_client(port: int):
    """A WebSocket client of the daemon that does not read."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        key = base64.b64encode(os.urandom(16)).decode()
        client.sendall((f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        first = client.recv(12)
        if not first.endswith(b"101"):
            raise Failed(f"the daemon refused a WebSocket: {first!r}")
        yield client


def hears_gap(client: socket.socket) -> bool:
    tail, end = b"", time.monotonic() + 20
    while time.monotonic() < end:
        try:
            part = client.recv(65536)
        except OSError:
            return False
        if not part:
            return False
        tail = tail[-16:] + part
        if b'"gap"' in tail:
            return True
    return False


def memory_mb(pid: int) -> float:
    if WINDOWS:
        shell = ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid}).WorkingSet64"]
        return int(subprocess.check_output(shell, timeout=30)) / 1e6
    with open(f"/proc/{pid}/statm", encoding="ascii") as fh:
        return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6


def look(run: Run, steps: str, question: str) -> None:
    """Open the web UI and ask about something only a person can judge."""
    run.sim_daemon()
    run.sim_session()
    page = f"{run.daemon.url}/ui/"
    run.ui.say(f"\n  The web UI is at {page}")
    if not run.ui.auto:
        webbrowser.open(page)
    for line in steps.strip().splitlines():
        run.ui.say(f"  {line.strip()}")
    run.expect(run.ui.yes(f"\n  {question}"), question)


def check_pc_names(run: Run) -> None:
    look(run, """
        Do this in Chrome or Edge, then again in Firefox (paste the address):
        1. Open Settings, find `run` under Sessions, click delete, read the question, Cancel.
        2. Click export on the terminal pane and open its session list.
        """, "Is `run` shown with nothing around it, no small boxes or symbols?")


def check_pc_toolbar(run: Run) -> None:
    run.sim_daemon()
    ran = run.daemon.mcu("can", "tx", "1ABCDEF0", "--ext", "--rtr", "4")
    run.need(ran.code == 0, "the simulator takes a long CAN id", "" if not ran.code else ran.why)
    look(run, """
        1. Click `+ pane` once and make the window about 1530 px wide.
        2. Type in a pane's regex box, and look at the CAN table.
        """, "Does each toolbar stay on one row, and does the row with EXT and RTR fit with no "
             "sideways scrollbar?")


def check_pc_scaling(run: Run) -> None:
    look(run, """
        1. Set the display scaling to 125 % (Windows: Settings, System, Display).
        2. Look at a chart with the time base on `host`, then on `tick`, each at 5s and at 30s.
        """, "Are all time labels whole, at both ends of the axis?")


BOARD_CHECKS = [
    Check("connect", "Lines arrive and the monitor answers", check_connect, "board"),
    Check("traffic", "A minute of normal use", check_traffic, "board"),
    Check("lock", "Only one program has the port", check_lock, "board"),
    Check("restart", "The port survives a daemon restart", check_restart, "board"),
    Check("kill", "The port survives a killed daemon", check_kill, "board"),
    Check("locked-stop", "The daemon stops while the capture is blocked", check_locked_stop,
          "board"),
    Check("txdrop", "The board announces lines it had no room for", check_txdrop, "board"),
    Check("reset", "The reset button", check_reset, "board", "adapter"),
    Check("power", "Power off and on", check_power, "board", "adapter"),
    Check("native-reset", "The reset button, on the board's own USB", check_native_reset, "board",
          "native"),
    Check("unplug", "USB cable out and in", check_unplug, "board"),
    Check("socket", "Another USB socket", check_socket, "board"),
]
PC_CHECKS = [
    Check("pc-tests", "The capture lock's tests", check_pc_tests, "pc"),
    Check("pc-second", "A second daemon is refused", check_pc_second, "pc"),
    Check("pc-export", "A redirected export", check_pc_export, "pc"),
    Check("pc-stalled", "A client that stops reading", check_pc_stalled, "pc"),
    Check("pc-names", "Names in the web UI", check_pc_names, "pc"),
    Check("pc-toolbar", "Toolbar and CAN table with this computer's fonts", check_pc_toolbar,
          "pc"),
    Check("pc-scaling", "Chart labels at 125 % scaling", check_pc_scaling, "pc"),
]


# ---- report ---------------------------------------------------------------------------------


def shipped_monitor() -> str:
    text = (REPO / "firmware" / "monitor" / "monitor.h").read_text(encoding="utf-8")
    return re.search(r'define\s+MONITOR_VERSION\s+"([^"]+)"', text)[1]


def checks_for(facts: dict[str, Any]) -> list[Check]:
    checks = PC_CHECKS if facts["what"] == "pc" else BOARD_CHECKS
    return [c for c in checks if c.kind in ("", facts.get("kind"))]


def report(facts: dict[str, Any], results: dict[str, dict[str, Any]]) -> str:
    out = ["# MCUscope hardware check" + (" (rehearsal, no board)" if facts["rehearsal"] else ""),
           ""]
    out += [f"- {key}: {value}" for key, value in facts.items() if value not in (None, "")]
    out += ["", "| Check | Result | Time |", "|---|---|---|"]
    for check in checks_for(facts):
        got = results.get(check.name)
        out.append(f"| {check.name}: {check.title} | {got['status'] if got else 'not run'} | "
                   f"{str(got['seconds']) + ' s' if got else ''} |")
    for name, got in results.items():
        said = [f"- failed: {x}" for x in got["failed"]]
        said += [f"- skipped: {got['reason']}"] if got["status"] == "skip" else []
        said += [f"- {x}" for x in got["notes"]]
        if said:
            out += ["", f"## {name}", "", *said]
    return "\n".join(out) + "\n"


# What a full round covers: on both systems a board behind an adapter, a board on its own USB
# on either, and the checks of a Windows computer.
ROUND = [("a board behind a USB adapter or debug probe, on Linux", "board", "adapter", "Linux"),
         ("a board behind a USB adapter or debug probe, on Windows", "board", "adapter",
          "Windows"),
         ("a board on its own USB, on Linux or Windows", "board", "native", ""),
         ("the checks of a Windows computer (--pc)", "pc", "", "Windows")]


def saved_runs(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Every readable run under `root`, oldest first."""
    found = []
    for path in sorted(root.glob("*/results.json"), key=lambda p: p.stat().st_mtime):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and {"facts", "results"} <= data.keys():
                found.append((path.parent, data))
    return found


def finished(data: dict[str, Any]) -> bool:
    return all(c.name in data["results"] for c in checks_for(data["facts"]))


def coverage(runs: list[tuple[Path, dict[str, Any]]]) -> list[str]:
    """One line per part of a round: done, done with failures, or still owed."""
    lines = []
    for text, what, kind, system in ROUND:
        state = "still to do"
        for _path, data in runs:
            facts = data["facts"]
            if (facts["rehearsal"] or facts["what"] != what or facts.get("kind", "") != kind
                    or system not in ("", facts["system"])):
                continue
            if not finished(data):
                state = "started"
            else:
                bad = sum(r["status"] == "fail" for r in data["results"].values())
                state = f"done, {bad} failed" if bad else "done"
        lines.append(f"  [{'x' if state.startswith('done') else ' '}] {text}: {state}")
    return lines


# ---- setting up -----------------------------------------------------------------------------


def commit() -> str:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        done = subprocess.run(["git", "describe", "--always", "--dirty", "--exclude", "*"],
                              cwd=REPO, capture_output=True, timeout=10, check=False, **TEXT)
        return done.stdout.strip()
    return ""


def base_facts(what: str, rehearsal: bool) -> dict[str, Any]:
    from mcuscope import __version__
    return {"what": what, "rehearsal": rehearsal, "system": platform.system(),
            "release": platform.platform(), "python": platform.python_version(),
            "mcuscope": __version__, "commit": commit(),
            "started": time.strftime("%Y-%m-%d %H:%M:%S")}


def ask_board(ui: Ui, daemon: Daemon) -> dict[str, Any]:
    """Which port, which baud rate, and how the board hangs on it."""
    while True:
        found = daemon.mcu("devices").json.get("devices", [])
        ui.say("\nSerial ports of this computer:")
        for number, dev in enumerate(found, 1):
            ui.say(f"  {number}  {dev['device']}  {dev.get('description') or ''}  "
                   f"{dev.get('serial_number') or ''}")
        if not found:
            ui.say("  none")
        answer = ui.ask("Plug the board in. Which number is it? (Enter = look again, q = quit)")
        if answer.lower() == "q":
            raise Quit
        if answer.isdigit() and 0 < int(answer) <= len(found):
            break
    dev = found[int(answer) - 1]
    while not (baud := ui.ask("Baud rate? (Enter = 115200)", "115200")).isdigit():
        ui.say("  A number, please.")
    kind = ui.choose("When the board resets, does this serial port stay connected?", {
        "y": "yes, it is a USB adapter or a debug probe",
        "n": "no, it is the board's own USB"}, "y")
    return {"device": dev.get("by_id") or dev["device"], "baud": int(baud),
            "serial_number": dev.get("serial_number"),
            "kind": "adapter" if kind == "y" else "native"}


def warn_user(ui: Ui) -> None:
    ui.say("""
These checks open and close the port many times, kill and restart their own daemon, and ask you
to reset, power off and unplug the board. MCUscope sends it only `ping` and `info`, but opening
the port resets some boards. Disconnect anything that must not switch or lose power meanwhile
(loads, motors, batteries).""")
    if ui.choose("Is the board safe to reset at any moment?", {"y": "yes", "n": "no, stop here"},
                 "n") == "n":
        raise Quit


def other_daemon(ui: Ui) -> None:
    """The user's own daemon would hold the port: say so before the first check fails on it."""
    done = subprocess.run([sys.executable, "-m", "mcuscope.cli", "--json", "ports"],
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=False,
                          **TEXT)
    open_ports = [p for p in Ran(done.returncode, done.stdout, "").json.get("ports", [])
                  if p.get("connected")]
    if open_ports:
        names = ", ".join(f"{p['alias']} ({p['device']})" for p in open_ports)
        ui.say(f"\nYour own MCUscope daemon has these ports open: {names}")
        ui.ask("If the board is one of them, run `mcu release NAME` in another terminal. "
               "Then press Enter.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Guided test of MCUscope with a real board: plug it in, follow the prompts.")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--board", action="store_true", help="test a board on a serial port")
    what.add_argument("--pc", action="store_true", help="test this computer; no board needed")
    what.add_argument("--rehearse", choices=("adapter", "native"),
                      help="the board checks with a simulated board, to see how it goes")
    what.add_argument("--resume", action="store_true",
                      help="go on with the newest unfinished run; with --only, repeat those "
                           "checks in the newest run")
    what.add_argument("--list", action="store_true", help="list the checks and what is still owed")
    parser.add_argument("--only", metavar="NAMES", default="",
                        help="only these checks, by name, with commas")
    parser.add_argument("--auto", action="store_true",
                        help="with --rehearse: answer every question with its default")
    parser.add_argument("--results", type=Path, default=RESULTS, metavar="DIR",
                        help=f"where results go (default {RESULTS})")
    args = parser.parse_args(argv)
    if args.auto and not args.rehearse:
        parser.error("--auto goes with --rehearse: a real board needs a person")
    only = [x.strip() for x in args.only.split(",") if x.strip()]
    if unknown := set(only) - {c.name for c in BOARD_CHECKS + PC_CHECKS}:
        parser.error(f"no such check: {', '.join(sorted(unknown))} (see --list)")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")    # a device name outside the console's code page

    ui = Ui(args.auto)
    if args.list:
        for check in BOARD_CHECKS + PC_CHECKS:
            kind = f" ({check.kind} only)" if check.kind else ""
            ui.say(f"  {check.name:13} {check.title}{kind}")
        ui.say("\nA full round:\n" + "\n".join(coverage(saved_runs(args.results))))
        return 0
    try:
        return guided(ui, args, only)
    except (Quit, KeyboardInterrupt):
        ui.say("\nStopped before the first check.")
        return 1
    except Failed as exc:
        ui.say(f"\n{exc}")
        return 1


def guided(ui: Ui, args: argparse.Namespace, only: list[str]) -> int:
    results: dict[str, Any] = {}
    sim = None
    if args.resume:
        left = [(p, d) for p, d in saved_runs(args.results)
                if (only or not finished(d)) and not d["facts"]["rehearsal"]]
        if not left:
            ui.say("There is no run to go on with.")
            return 1
        folder, data = left[-1]
        facts, results = data["facts"], data["results"]
        ui.say(f"Going on with {folder.name}: {len(results)} checks done.")
    else:
        what = "board"
        if args.pc or not (args.board or args.rehearse) and ui.choose(
                "What do you want to test?", {"b": "a board", "p": "this computer, no board"},
                "b") == "p":
            what = "pc"
        facts = base_facts(what, bool(args.rehearse))
        label = f"rehearsal-{args.rehearse}" if args.rehearse else what
        folder = args.results / f"{time.strftime('%Y%m%d-%H%M%S')}-{label}"
        if args.rehearse:
            facts |= {"kind": args.rehearse, "baud": 115200, "serial_number": None}
    if facts["what"] == "board" and not facts["rehearsal"]:
        warn_user(ui)
        other_daemon(ui)
    run = Run(ui, folder, facts)
    try:
        if facts["rehearsal"]:
            sim = run.sim = hw_check_sim.Board(facts["kind"])
            facts["device"] = sim.device
        elif facts["what"] == "board" and "device" not in facts:
            facts |= ask_board(ui, run.daemon)
        run.results = results
        run.save()
        # The others go by what connect finds out about the board.
        first = {"connect"} - results.keys()
        todo = [c for c in checks_for(facts)
                if (c.name in {*only, *first} if only else c.name not in results)]
        stopped = False
        try:
            for check in todo:
                run.one(check)
        except (Quit, KeyboardInterrupt):
            stopped = True
    finally:
        run.daemon.stop()
        if sim is not None:
            sim.close()
    failed = [n for n, r in run.results.items() if r["status"] == "fail"]
    ui.say("\n" + ("Stopped. Go on later with --resume." if stopped else "All checks were run."))
    ui.say(f"{sum(r['status'] == 'pass' for r in run.results.values())} passed, "
           f"{len(failed)} failed, "
           f"{sum(r['status'] == 'skip' for r in run.results.values())} skipped.")
    for name in failed:
        for text in run.results[name]["failed"]:
            ui.say(f"  {name}: {text}")
    ui.say(f"Report: {folder / 'report.md'}")
    if not facts["rehearsal"]:
        ui.say("\nA full round:\n" + "\n".join(coverage(saved_runs(args.results))))
    return 1 if failed or stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
