"""The TCP transport, deliberately: the listener, and one whole-stack run over socket://.

Encodes the phase 1 acceptance - send `>1 ping` over a TCP connection to the sim and get
back `<1 OK monitor 1 sim` - and, since the harness moved to an in-process link, the only
end-to-end exercise of pyserial's `socket://` handler and `SerialLink`'s socket drain.
Both remain production paths for a user attaching a remote port, so they keep a test that
uses them for real rather than a stand-in. Runs on both Linux and Windows.
"""

from __future__ import annotations

import asyncio
import errno
import socket
import subprocess
import threading
import time

import httpx
import pytest

from mcuscope import sim as mcu_sim
from mcuscope.config import Config, PortConfig, ServerConfig, StorageConfig
from mcuscope.link import SerialLink, validate_device
from mcuscope.server import create_app
from tests.support import CHILD_TEXT, child_env
from tests.test_scaffold import _console_script, _console_scripts_declared

# Windows answers a refused bind with WSAEADDRINUSE, which is not defined on POSIX.
_ADDR_IN_USE = frozenset(
    getattr(errno, name) for name in ("EADDRINUSE", "WSAEADDRINUSE") if hasattr(errno, name)
)


def _read_line_matching(conn: socket.socket, prefix: str, timeout: float = 2.0) -> str:
    """Read newline-terminated lines until one starts with `prefix`, or time out."""
    conn.settimeout(timeout)
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = conn.recv(4096)
        except TimeoutError:
            break
        if not chunk:
            break
        buf.extend(chunk)
        while b"\n" in buf:
            raw, _, remainder = buf.partition(b"\n")
            del buf[:]
            buf.extend(remainder)
            line = raw.decode("ascii", "replace")
            if line.startswith(prefix):
                return line
    raise AssertionError(f"no line starting with {prefix!r} received")


def test_tcp_ping_round_trip() -> None:
    sim = mcu_sim.spawn()
    port = sim.port
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as conn:
            conn.sendall(b">1 ping\n")
            assert _read_line_matching(conn, "<1 ") == "<1 OK monitor 1 sim"
            # A second command on the same connection also works.
            conn.sendall(b">2 i2c scan\n")
            assert _read_line_matching(conn, "<2 ") == "<2 OK 48 50"
    finally:
        sim.stop()


def test_tcp_reconnect_serves_next_client() -> None:
    # The listener serves one client at a time and accepts a fresh one after a drop,
    # which is what the phase 2 reconnect test relies on.
    sim = mcu_sim.spawn()
    port = sim.port
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as conn:
            conn.sendall(b">1 ping\n")
            assert _read_line_matching(conn, "<1 ") == "<1 OK monitor 1 sim"
        # First connection closed; a new one must be accepted and served.
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as conn2:
            conn2.sendall(b">1 ping\n")
            assert _read_line_matching(conn2, "<1 ") == "<1 OK monitor 1 sim"
    finally:
        sim.stop()


def test_spawn_closes_the_listener_when_its_serving_thread_ends() -> None:
    """A bound listener with no thread behind it is worse than a closed one.

    The kernel keeps completing handshakes out of the backlog, so a client connects, sees
    a healthy port and never exchanges a byte. Only the daemon's copy of the embedding
    dance closed the socket in a finally; the harness the reconnect test runs on did not.
    Reaches for the stop event directly to model the thread ending on its own, which is
    the case the finally exists for - `stop()` would close the socket itself.
    """
    sim = mcu_sim.spawn()
    port = sim.port
    sim._stop.set()
    sim._thread.join(timeout=3.0)
    assert not sim._thread.is_alive(), "the serving thread did not end"
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1.0).close()


def test_spawn_stop_is_idempotent() -> None:
    """close() and stop_sim() can both run in one teardown."""
    sim = mcu_sim.spawn()
    sim.stop()
    sim.stop()


def test_a_stop_before_the_serving_thread_runs_ends_it_quietly() -> None:
    """SimHandle.stop() can close the socket before the thread's first line."""
    srv = mcu_sim.open_tcp_listener(0)
    stop = threading.Event()
    stop.set()
    srv.close()
    mcu_sim.serve_listener(mcu_sim.build_parser().parse_args([]), srv, stop)   # raised EBADF


def test_a_listener_wakes_to_look_at_stop() -> None:
    """The accept timeout: with none, a stop event alone never ends the loop."""
    srv = mcu_sim.open_tcp_listener(0)
    try:
        assert srv.gettimeout() == 0.5
    finally:
        srv.close()


def test_spawn_reports_a_device_string_a_port_can_use() -> None:
    sim = mcu_sim.spawn()
    try:
        assert sim.device == f"socket://127.0.0.1:{sim.port}"
        validate_device(sim.device)      # and it survives the scheme allowlist
    finally:
        sim.stop()


def test_each_tcp_connection_gets_a_fresh_simulator() -> None:
    """A reconnecting daemon must find a far end that restarted clean, the way a power
    cycle would leave a board. Pinned for `sim://` in test_source_link.py; over TCP the
    per-connection `Simulator(args)` was only reached by two pings that share no state."""
    sim = mcu_sim.spawn()
    try:
        with socket.create_connection(("127.0.0.1", sim.port), timeout=2.0) as conn:
            conn.sendall(b">1 gpio set led 1\n>2 gpio get led\n")
            assert _read_line_matching(conn, "<2 ") == "<2 OK 1"
        with socket.create_connection(("127.0.0.1", sim.port), timeout=2.0) as conn2:
            conn2.sendall(b">1 gpio get led\n")
            assert _read_line_matching(conn2, "<1 ") == "<1 OK 0", "the sim kept the old state"
    finally:
        sim.stop()


def test_a_second_listener_on_a_live_port_is_refused() -> None:
    """SPEC 7 gives the sim one listener per port, and a second `mcu-sim` that binds over a
    live one starts silently and is never connected to (the healthy-while-dead shape).

    The invariant holds on both platforms; only the mechanism differs, and that is where
    the discriminating power sits. On Windows the refusal comes from SO_EXCLUSIVEADDRUSE
    and mutating that option away makes this test fail; on POSIX a plain bind already
    refuses, so here it pins that the option choice does not break the ordinary case.
    """
    srv = mcu_sim.open_tcp_listener(0)
    try:
        with pytest.raises(OSError) as excinfo:
            mcu_sim.open_tcp_listener(srv.getsockname()[1]).close()
        # Not bare OSError: any wrong-reason failure (a bad address, an exhausted fd table)
        # would satisfy that while proving nothing about exclusivity.
        assert excinfo.value.errno in _ADDR_IN_USE, excinfo.value
    finally:
        srv.close()


def test_a_slow_reader_gets_back_pressure_not_a_dropped_session() -> None:
    """A full kernel send buffer is a slow reader, not a dead peer.

    The sim's socket is nonblocking, so a send into a full buffer answers BlockingIOError
    and a send can accept only part of its buffer. Treating either as a dead peer ended the
    session, and the next accept handed the daemon a simulator with every bit of state
    reset; the partial write also left a torn line on the wire. Real back-pressure is the
    only way to reach it: a tiny SO_SNDBUF on the listener (accepted sockets inherit it), a
    tiny SO_RCVBUF on this end, `--flood` filling both, and a receiver that reads nothing
    until they are full. Nothing here asserts on timing (class 21): the assertions are that
    the session survives and that the drained bytes are unbroken.
    """
    args = mcu_sim.build_parser().parse_args(["--flood", "20000"])
    srv = mcu_sim.open_tcp_listener(0)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    stop = threading.Event()
    thread = threading.Thread(
        target=mcu_sim.serve_listener, args=(args, srv, stop), name="sim-backpressure",
        daemon=True,
    )
    thread.start()
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # Before connect: Windows only honours a receive-buffer size set on an unconnected
        # socket, and the point is to have the window small from the first byte.
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        conn.connect(("127.0.0.1", srv.getsockname()[1]))
        # Read nothing at all while the sim floods, so both buffers fill and its send has to
        # block. Well under the sim's stall budget, which is not what is under test here.
        time.sleep(0.5)

        conn.sendall(b">1 ping\n")
        conn.settimeout(1.0)
        buf = bytearray()
        deadline = time.monotonic() + 20.0
        answered = False
        while not answered and time.monotonic() < deadline:
            try:
                chunk = conn.recv(4096)
            except TimeoutError:
                continue
            except OSError as exc:
                raise AssertionError(f"the sim dropped a slow reader: {exc!r}") from exc
            assert chunk, "the sim closed the connection on a slow reader"
            buf.extend(chunk)
            answered = b"\n<1 " in b"\n" + bytes(buf)
        assert answered, "the sim never answered after the back-pressure cleared"

        # Every complete line is intact, and the flood sequence has no gap and no repeat:
        # a send that resumed at the wrong offset would tear or duplicate one.
        lines = bytes(buf).split(b"\n")[:-1]
        seqs = []
        for raw in lines:
            line = raw.decode("ascii")
            if line.startswith("flood line "):
                parts = line.split()
                assert len(parts) == 4 and parts[3] == "payload=0123456789ABCDEF", line
                seqs.append(int(parts[2]))
            else:
                ok = line == "<1 OK monitor 1 sim" or line.startswith(
                    ("!can", "!m ", "state: ", "vbat=", "WARN ", "ERR "))
                assert ok, line
        assert seqs, "no flood lines arrived, so nothing was under back-pressure"
        assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), "the flood stream is broken"
    finally:
        conn.close()
        stop.set()
        thread.join(timeout=10.0)
        srv.close()
        assert not thread.is_alive(), "the serving thread did not stop"


def test_flap_drops_the_client_and_serves_the_next() -> None:
    """`--flap S` ends each session after S seconds: the client sees a clean drop (recv
    answers b"") and a reconnect is served by a fresh simulator. Gpio state proves the
    restart: it is retained within a session and gone after the flap."""
    args = mcu_sim.build_parser().parse_args(["--flap", "0.5"])
    sim = mcu_sim.spawn(args)
    try:
        with socket.create_connection(("127.0.0.1", sim.port), timeout=2.0) as conn:
            conn.sendall(b">1 gpio set led 1\n>2 gpio get led\n")
            assert _read_line_matching(conn, "<2 ") == "<2 OK 1"
            conn.settimeout(5.0)
            deadline = time.monotonic() + 5.0
            dropped = False
            while time.monotonic() < deadline:
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    break
                except OSError:
                    dropped = True
                    break
                if not chunk:
                    dropped = True
                    break
            assert dropped, "the sim never dropped the connection after the flap interval"
        with socket.create_connection(("127.0.0.1", sim.port), timeout=2.0) as conn2:
            conn2.sendall(b">1 gpio get led\n")
            assert _read_line_matching(conn2, "<1 ") == "<1 OK 0", "the sim kept the old state"
    finally:
        sim.stop()


def test_flap_off_by_default() -> None:
    args = mcu_sim.build_parser().parse_args([])
    assert args.flap == 0.0


# -- the shipped standalone entry point --------------------------------------------------


def test_the_installed_mcu_sim_serves_over_tcp() -> None:
    """Class 15: the artifact the user runs, not a stand-in for it.

    TCP is the standalone default and the transport CLAUDE.md tells everything to prefer,
    yet nothing ran its serving path in shipped form: every other TCP test goes through
    `spawn()`, which bypasses `serve_tcp` and its printed device string entirely, and
    test_scaffold stops at `--help`. This is the pty test's shape over TCP.
    """
    script = _console_script("mcu-sim")
    if script is None:
        if _console_scripts_declared():
            pytest.fail("mcuscope declares the mcu-sim console script but none is installed")
        pytest.skip("mcu-sim is not installed (no editable/wheel install in this env)")
    proc = subprocess.Popen(
        [script, "--tcp-port", "0"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **CHILD_TEXT,
        env=child_env(),
    )
    try:
        assert proc.stdout is not None
        device = proc.stdout.readline().strip()
        if not device:
            err = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(f"mcu-sim printed no device string; stderr: {err}")
        # SPEC 7: the line it prints is the `device` a daemon attaches with, verbatim.
        assert device.startswith("socket://127.0.0.1:"), device
        validate_device(device)
        with socket.create_connection(("127.0.0.1", int(device.rsplit(":", 1)[1])),
                                      timeout=5.0) as conn:
            conn.sendall(b">1 ping\n")
            assert _read_line_matching(conn, "<1 ", timeout=5.0) == "<1 OK monitor 1 sim"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


# -- the socket:// link, end to end ------------------------------------------------------


async def test_a_port_captures_over_a_real_socket_connection(tmp_path) -> None:
    """The one whole-stack test still on TCP, and the reason it is here.

    Every other stack test reaches the simulator through `link.SourceLink`, in process.
    That leaves two production paths with no end-to-end cover: pyserial's `socket://` URL
    handler, and `SerialLink`'s socket drain branch - the one that sets `timeout = 0`
    because `in_waiting` on that handler is a 0/1 readability poll rather than a byte
    count, worth 0.2 MB/s against 600. Both are what a user attaching a remote port gets,
    so one test drives them for real: a spawned listener, pyserial, the reader thread, the
    store, and a command round trip.
    """
    sim = mcu_sim.spawn()
    try:
        config = Config(
            server=ServerConfig(host="127.0.0.1", port=0),
            storage=StorageConfig(db_path=str(tmp_path / "capture.db"), retention_days=7),
            ports=[PortConfig(alias="tcp", device=sim.device, baud=115200, autoconnect=True)],
        )
        app = create_app(config)     # the default opener: serial_for_url, no injection
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client,
        ):
            # Until connected, under a hang guard: 200 polls was ~4 s, short for a real
            # socket connect on a loaded runner (class 21).
            deadline = time.monotonic() + 30.0
            while True:
                port = (await client.get("/status")).json()["ports"][0]
                if port["connected"] and port["lines_rx"] or time.monotonic() > deadline:
                    break
                await asyncio.sleep(0.02)
            assert port["connected"], "the port never connected over socket://"

            live = app.state.ports.get("tcp")._link
            assert isinstance(live, SerialLink), f"not the real transport: {type(live)}"
            assert live._socket_drain, "the socket drain branch was not selected"

            resp = await client.post("/cmd", json={"cmd": "ping", "timeout_ms": 4000})
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"] == "monitor 1 sim"
    finally:
        sim.stop()
