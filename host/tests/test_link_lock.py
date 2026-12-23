"""A local port is opened for this process alone (`link.open_link`, SPEC 3.2), and no way
the daemon can end leaves it locked.

A pty stands in for the port. The kernel's lock is deliberately not used on one, so the
tests of that lock lift the exemption (`as_a_real_tty`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import struct
import subprocess
import sys

import pytest
import serial

if sys.platform != "linux":
    pytest.skip("the port lock is Linux behaviour", allow_module_level=True)

import fcntl

from mcuscope import link as link_mod
from mcuscope.link import open_link
from mcuscope.serial_link import PortManager
from mcuscope.store import Store
from tests.support import CHILD_TEXT, child_env, until

TIOCGEXCL = 0x80045440      # termios does not export it; this value is x86 and arm


@pytest.fixture
def tty_path():
    """The slave end of a pty nobody else has open. Its master stays open throughout, which
    is what keeps a flag set on it alive."""
    master, slave = os.openpty()
    path = os.ttyname(slave)
    os.close(slave)
    try:
        yield path
    finally:
        os.close(master)


@pytest.fixture
def as_a_real_tty(monkeypatch) -> None:
    monkeypatch.setattr(link_mod, "_kept_open", lambda path: False)


def _flag(fd: int) -> bool:
    """The lock itself: an open would be refused by it, but never to root."""
    return bool(struct.unpack("i", fcntl.ioctl(fd, TIOCGEXCL, b"\0" * 4))[0])


@contextlib.contextmanager
def _child(code: str, *args: str):
    """Run `code`, which prints one line once it is set up, then wait to be killed."""
    proc = subprocess.Popen(
        [sys.executable, "-c", code + "\nprint('up', flush=True)\nimport time\ntime.sleep(60)",
         *args],
        stdout=subprocess.PIPE, env=child_env(), **CHILD_TEXT)
    try:
        assert proc.stdout.readline().strip() == "up"
        yield proc
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


PLAIN_OPEN = "import os, sys\nfd = os.open(sys.argv[1], os.O_RDWR | os.O_NOCTTY)"
MCUSCOPE_OPEN = ("import sys\nfrom mcuscope.link import open_link\n"
                 "link = open_link(sys.argv[1], 115200)")


# -- the kernel's lock -----------------------------------------------------------------


def test_an_open_port_is_locked_and_a_close_unlocks_it(tty_path, as_a_real_tty) -> None:
    link = open_link(tty_path, 115200)
    fd = os.dup(link._ser.fd)       # a second holder, so the close is not the last one
    try:
        assert _flag(fd), "nothing stops another program opening the port"
        link.close()
        assert not _flag(fd), "the port stays locked while anything else has it open"
        link.close()                # stop() and the reader can both close one link
    finally:
        os.close(fd)
    open_link(tty_path, 115200).close()


def test_a_forked_child_does_not_keep_a_closed_port_locked(tty_path, as_a_real_tty) -> None:
    link = open_link(tty_path, 115200)
    fd = os.dup(link._ser.fd)       # shares the open file, as a fork's copy does
    try:
        link.close()
        open_link(tty_path, 115200).close()
    finally:
        os.close(fd)


def test_a_pty_is_never_given_the_kernel_lock(tty_path) -> None:
    link = open_link(tty_path, 115200)
    try:
        assert not _flag(link._ser.fd)
    finally:
        link.close()


def test_a_serial_console_is_never_given_the_kernel_lock(tmp_path, monkeypatch) -> None:
    active = tmp_path / "active"
    active.write_text("tty0 ttyS0\n", encoding="ascii")
    monkeypatch.setattr(link_mod, "_CONSOLES", str(active))
    assert not link_mod._can_lock_tty("/dev/ttyS0")
    assert link_mod._can_lock_tty("/dev/ttyS1")
    assert not link_mod._can_lock_tty("/dev/rfcomm0")
    monkeypatch.setattr(link_mod, "_CONSOLES", str(tmp_path / "missing"))
    assert link_mod._can_lock_tty("/dev/ttyS0")


def test_a_port_that_cannot_be_locked_still_opens(tty_path, as_a_real_tty, monkeypatch,
                                                  caplog) -> None:
    import termios

    monkeypatch.setattr(termios, "TIOCEXCL", 0x5400 + 0xFE)     # no such ioctl
    link = open_link(tty_path, 115200)
    link.close()
    assert "cannot lock the port" in caplog.text


# -- a daemon that is killed -----------------------------------------------------------


def test_a_killed_daemon_leaves_the_port_free(tty_path) -> None:
    """SIGKILL runs none of our code, so only what the kernel undoes itself counts. On a pty
    TIOCEXCL is not undone, which is why it is never set on one."""
    with _child(MCUSCOPE_OPEN, tty_path) as proc:
        with pytest.raises(serial.SerialException):
            open_link(tty_path, 115200)
        proc.kill()
        proc.wait()
        open_link(tty_path, 115200).close()


# -- a port something else has ---------------------------------------------------------


def test_a_second_mcuscope_is_refused_and_told_who_has_the_port(tty_path) -> None:
    with _child(MCUSCOPE_OPEN, tty_path) as proc, \
            pytest.raises(serial.SerialException) as refused:
        open_link(tty_path, 115200)
    # [Errno 16] is what `mcu attach` reads its hint from.
    assert str(refused.value).startswith(f"[Errno 16] {tty_path} is already open in ")
    assert f"(pid {proc.pid})" in str(refused.value)


def test_a_second_open_by_this_process_says_so(tty_path) -> None:
    """Two aliases can still meet on one device: a serial number resolves on each open."""
    link = open_link(tty_path, 115200)
    try:
        with pytest.raises(serial.SerialException, match="this MCUscope, under another alias"):
            open_link(tty_path, 115200)
    finally:
        link.close()


def test_a_port_another_program_has_is_refused_without_opening_it(
        tty_path, as_a_real_tty, monkeypatch) -> None:
    """An open raises DTR, which resets some boards. A plain open takes no lock of any kind,
    so only looking for it finds it."""
    with _child(PLAIN_OPEN, tty_path) as proc:
        with monkeypatch.context() as m:
            m.setattr(serial, "serial_for_url",
                      lambda *a, **k: pytest.fail("opened a port that is in use"))
            with pytest.raises(serial.SerialException, match=rf"\(pid {proc.pid}\)"):
                open_link(tty_path, 115200)
        proc.kill()
        proc.wait()
        open_link(tty_path, 115200).close()


def test_a_program_that_opens_the_port_during_our_open_is_noticed(
        tty_path, as_a_real_tty, monkeypatch) -> None:
    """Left shared, both lose bytes, and the lock outlives the daemon if that is killed."""
    looks = iter([None, "cat (pid 7)"])
    monkeypatch.setattr(link_mod, "_program_holding", lambda device: next(looks))
    watch = os.open(tty_path, os.O_RDWR | os.O_NOCTTY)
    try:
        with pytest.raises(serial.SerialException, match=r"already open in cat \(pid 7\)"):
            open_link(tty_path, 115200)
        assert not _flag(watch), "refused, and still locked"
    finally:
        os.close(watch)


def test_a_host_without_proc_can_still_open_a_port(tty_path, as_a_real_tty, monkeypatch) -> None:
    def gone(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(link_mod.os, "listdir", gone)
    open_link(tty_path, 115200).close()


def test_a_pty_its_own_server_holds_open_still_attaches(tty_path) -> None:
    """`mcu-sim --pty` and socat keep the slave open themselves."""
    with _child(PLAIN_OPEN, tty_path):
        open_link(tty_path, 115200).close()


# -- through the daemon ----------------------------------------------------------------


async def test_release_and_detach_unlock_the_port(tty_path, as_a_real_tty) -> None:
    store = Store(":memory:")
    await store.start()
    mgr = PortManager(store, asyncio.get_running_loop())
    watch = os.open(tty_path, os.O_RDWR | os.O_NOCTTY)      # this process is not looked at
    try:
        port = await mgr.attach("a", tty_path, identify=False)
        await until(lambda: port.connected)
        assert _flag(watch)
        await mgr.hold("a")
        assert not _flag(watch), "released, and still locked"

        port = await mgr.attach("a", tty_path, identify=False, replaces=port)
        await until(lambda: port.connected)
        assert _flag(watch)
        await mgr.detach("a")
        assert not _flag(watch), "detached, and still locked"

        port = await mgr.attach("a", tty_path, identify=False)
        await until(lambda: port.connected)
        await mgr.stop_all()
        assert not _flag(watch), "the daemon stopped, and the port is still locked"
    finally:
        os.close(watch)
        await mgr.stop_all()
        await store.stop()
