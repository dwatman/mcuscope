"""Cross-platform tests for the simulator's I/O-free command dispatch (SPEC 7).

Here the Simulator class is driven directly, so the protocol behaviour is checked on any
platform. The serving loops around it get their end-to-end exercise elsewhere: TCP in
test_sim_tcp.py, the pty in test_sim_pty.py (POSIX only).
"""

from __future__ import annotations

import dataclasses
import errno
import os
import re
import socket
import struct
import threading
import time
import types

import pytest

from mcuscope import protocol as p
from mcuscope import sim as mcu_sim
from mcuscope import sim as sim_module


@pytest.fixture
def sim() -> mcu_sim.Simulator:
    args = mcu_sim.build_parser().parse_args([])
    return mcu_sim.Simulator(args)


def only(lines: list[str]) -> str:
    assert len(lines) == 1, f"expected one line, got {lines!r}"
    return lines[0]


def resp(sim: mcu_sim.Simulator, line: str) -> p.Response:
    return p.parse_response(only(sim.handle_line(line)))


# --- core commands -------------------------------------------------------------------


def test_ping(sim: mcu_sim.Simulator) -> None:
    assert only(sim.handle_line(">1 ping")) == "<1 OK monitor 1 sim"


def test_info_reports_uptime(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">2 info")
    assert r.ok and r.data.startswith("up=")


def test_i2c_scan_finds_two_devices(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">3 i2c scan")
    assert r.data == "48 50"


def test_i2c_temp_read_two_bytes(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">4 i2c rd 48 2")
    assert r.ok and len(p.hex_to_bytes(r.data)) == 2


def test_spi_inverts(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">5 spi xfer imu 00FF")
    assert r.data == "FF00"


def test_spi_unknown_cs_is_badarg(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">6 spi xfer nope 00")
    assert not r.ok and r.err_code == p.ERROR_CODES["badarg"]


def test_gpio_set_get_round_trip(sim: mcu_sim.Simulator) -> None:
    assert resp(sim, ">7 gpio set led 1").ok
    assert resp(sim, ">8 gpio get led").data == "1"
    assert resp(sim, ">9 gpio set led 0").ok
    assert resp(sim, ">10 gpio get led").data == "0"


def test_adc_read(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">11 adc read vbat")
    assert r.ok and "raw=" in r.data and "mv=" in r.data


def test_can_tx_ok_and_stat(sim: mcu_sim.Simulator) -> None:
    assert resp(sim, ">12 can tx 100 DEADBEEF").ok
    r = resp(sim, ">13 can stat")
    assert "tx=1" in r.data and "state=active" in r.data


def test_eeprom_write_read_round_trip(sim: mcu_sim.Simulator) -> None:
    # Offset byte 0x10, then payload; read it back via wrrd from the same offset.
    assert resp(sim, ">14 i2c wr 50 10CAFEBABE").ok
    r = resp(sim, ">15 i2c wrrd 50 10 4")
    assert r.data == "CAFEBABE"


# --- error paths ---------------------------------------------------------------------


def test_unknown_command_is_badcmd(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">16 frobnicate")
    assert not r.ok and r.err_code == p.ERROR_CODES["badcmd"]


def test_bad_gpio_name_is_badarg(sim: mcu_sim.Simulator) -> None:
    r = resp(sim, ">17 gpio set nope 1")
    assert not r.ok and r.err_code == p.ERROR_CODES["badarg"]


def test_mark_without_text_is_badarg(sim: mcu_sim.Simulator) -> None:
    # SPEC 7. Without the check the sim answered OK and then raised inside format_marker,
    # reaching badarg by accident through dispatch's outer handler.
    r = resp(sim, ">18 mark")
    assert not r.ok and r.err_code == p.ERROR_CODES["badarg"]
    assert sim.async_lines == []


def test_non_command_is_ignored(sim: mcu_sim.Simulator) -> None:
    assert sim.handle_line("sim alive n=1") == []


def test_unparseable_seq_is_silent(sim: mcu_sim.Simulator) -> None:
    assert sim.handle_line(">notaseq ping") == []


def test_seq_without_command_is_badcmd(sim: mcu_sim.Simulator) -> None:
    # SPEC 2.3: the seq parses, so it gets exactly one response. The sim used to stay
    # silent and leave the daemon waiting out its timeout; the C monitor answers badcmd.
    r = resp(sim, ">5")
    assert not r.ok and r.seq == 5 and r.err_code == p.ERROR_CODES["badcmd"]
    assert sim.handle_line(">0") == []          # seq out of range: still silent
    assert sim.handle_line(">") == []


def test_more_than_twelve_tokens_is_badarg(sim: mcu_sim.Simulator) -> None:
    # SPEC 2.3/5.4: at most 12 tokens including the seq. monitor.c rejects a longer line
    # whole; the sim used to dispatch it, so a command the target refuses "worked" here.
    # `mark` takes free text, so the only thing that can reject these is the token cap.
    twelve = ">1 mark " + " ".join("w" for _ in range(10))               # 12 with the seq
    assert len(p.parse_command(twelve).tokens) + 1 == 12
    assert resp(sim, twelve).ok                                          # dispatched
    thirteen = ">2 mark " + " ".join("w" for _ in range(11))
    r = resp(sim, thirteen)
    assert not r.ok and r.seq == 2 and r.err_code == p.ERROR_CODES["badarg"]


def test_an_over_length_command_is_answered_overflow(sim: mcu_sim.Simulator) -> None:
    # SPEC 2.1/5.4: an inbound line past 255 bytes is discarded to the next LF and
    # answered ERR 8 overflow when the seq survives. The sim used to parse it happily.
    rx = bytearray()
    out = mcu_sim._process_incoming(sim, rx, b">3 mark " + b"x" * 400 + b"\n")
    r = p.parse_response(only(out))
    assert not r.ok and r.seq == 3 and r.err_code == p.ERROR_CODES["overflow"]
    assert rx == b""
    # The discard ends at the LF: the next line is a normal command again.
    assert mcu_sim._process_incoming(sim, rx, b">4 ping\n") == ["<4 OK monitor 1 sim"]
    # No recoverable seq (not a command at all): discarded in silence, like the firmware.
    assert mcu_sim._process_incoming(sim, rx, b"noise " + b"y" * 400 + b"\n") == []
    # Spaces before the seq are skipped, as monitor.c's recover_seq() does.
    out = mcu_sim._process_incoming(sim, rx, b">  5 " + b"x" * 400 + b"\n")
    assert out == ["<5 ERR 8 overflow"]
    assert mcu_sim._process_incoming(sim, rx, b">" + b" " * 400 + b"\n") == []
    # A maximal-length line is still accepted (the cap is 255, not 254).
    maximal = ">5 mark " + "z" * (p.MAX_LINE_BYTES - len(">5 mark "))
    assert len(maximal) == p.MAX_LINE_BYTES
    assert mcu_sim._process_incoming(sim, rx, maximal.encode() + b"\n")[0].startswith("<5 OK")
    # Same line from a CRLF sender: monitor.c skips \r before the length test, so counting
    # it here made the sim answer ERR 8 where the firmware answers normally.
    crlf = ">6 mark " + "z" * (p.MAX_LINE_BYTES - len(">6 mark "))
    assert mcu_sim._process_incoming(sim, rx, crlf.encode() + b"\r\n")[0].startswith("<6 OK")


def test_a_peer_that_never_sends_a_newline_cannot_grow_the_buffer(
    sim: mcu_sim.Simulator,
) -> None:
    # A real monitor assembles into a fixed buffer; the sim grew `rx` for as long as the
    # peer kept typing, so 5 MB with no LF became 5 MB of resident memory.
    rx = bytearray()
    for _ in range(50):
        assert mcu_sim._process_incoming(sim, rx, b"a" * 100_000) == []
        assert len(rx) <= p.MAX_LINE_BYTES


def test_i2c_address_out_of_range_is_badarg(sim: mcu_sim.Simulator) -> None:
    # SPEC 2.4: 7-bit addresses only. It used to reach the device lookup and answer
    # `nack no device`, telling a user with a typo that the bus had replied.
    for line in (">19 i2c wr 999 AA", ">20 i2c rd 80 1", ">21 i2c wrrd 100 00 1"):
        r = resp(sim, line)
        assert not r.ok and r.err_code == p.ERROR_CODES["badarg"], line
    assert resp(sim, ">22 i2c rd 7F 1").err_code == p.ERROR_CODES["nack"]   # in range, absent


def test_drop_response_swallows_nth() -> None:
    args = mcu_sim.build_parser().parse_args(["--drop-response", "2"])
    s = mcu_sim.Simulator(args)
    assert s.handle_line(">1 ping") != []   # first answered
    assert s.handle_line(">2 ping") == []   # second dropped
    assert s.handle_line(">3 ping") != []   # third answered


def test_a_gpio_set_triggers_the_debug_burst(sim: mcu_sim.Simulator) -> None:
    # SPEC 7: a burst of debug lines follows any `gpio set`, to exercise interleaving.
    # Driven through _process_incoming, which is where the trigger lives; asserting on
    # burst_debug() alone left `was_gpio_set` free to be False with the suite green.
    out = mcu_sim._process_incoming(sim, bytearray(), b">7 gpio set led 1\n")
    assert out[0].startswith("<7 OK")
    burst = out[1:]
    assert burst == sim.burst_debug()
    assert all(p.classify(line) is p.LineClass.DEBUG for line in burst)


def test_a_plain_command_triggers_no_burst(sim: mcu_sim.Simulator) -> None:
    assert mcu_sim._process_incoming(sim, bytearray(), b">7 ping\n") == ["<7 OK monitor 1 sim"]


def test_only_a_real_gpio_set_command_triggers_the_burst(sim: mcu_sim.Simulator) -> None:
    """SPEC 7 puts the burst after a `gpio set` command; the trigger was a substring test.

    ` gpio set ` matched anywhere in the line, so a marker whose free-form text happens to
    mention one produced debug lines no firmware would emit there, on a command that never
    touched a pin. A `gpio set` that the sim rejects still bursts: SPEC 7 says any one.
    """
    out = mcu_sim._process_incoming(sim, bytearray(), b">7 mark gpio set led\n")
    assert not any(line.startswith("sim gpio-burst") for line in out), out
    # The marker itself is unaffected: it is still handled, and still emits its `!m`.
    assert any(line.startswith("<7 OK") for line in out), out
    assert sim.async_lines and sim.async_lines[0].startswith("!m ")

    failed = mcu_sim._process_incoming(sim, bytearray(), b">8 gpio set bogus 5\n")
    assert failed[0].startswith("<8 ERR"), failed
    assert failed[1:] == sim.burst_debug()


# --- CAN filtering (SPEC 2.4) --------------------------------------------------------


def _can_ids(lines: list[str], bus: int = 1) -> set[int]:
    """The ids of the `!can` events on one bus (SPEC 2.5: bus 1 is `!can`, bus 2 `!can2`)."""
    frames = [p.parse_can_event(line) for line in lines if line.startswith("!can")]
    assert all(f is not None for f in frames), f"the sim emitted an undecodable !can: {lines!r}"
    return {f.can_id for f in frames if f.bus == bus}


def _all_can_due(sim: mcu_sim.Simulator) -> None:
    """Make every periodic CAN emission due on the next poll. No sleeping: the schedule is
    the sim's own state, so moving it is the deterministic way to advance its clock."""
    now = time.monotonic()
    sim.next_heartbeat = now
    for cid in sim.next_can:
        sim.next_can[cid] = now


def _rx_count(sim: mcu_sim.Simulator) -> int:
    field = resp(sim, ">99 can stat").data.split()[0]
    return int(field.removeprefix("rx="))


def test_can_filter_decides_which_frames_are_streamed(sim: mcu_sim.Simulator) -> None:
    """SPEC 2.4: `all` at boot, `none` streams nothing, `<id> <mask>` streams the frames
    where `(rx_id & mask) == (id & mask)`. Only the OK response was pinned, so
    _can_passes_filter could `return True` unconditionally with the whole suite green."""
    every_id = {0x100} | {cid for cid, *_ in mcu_sim.CAN_BUS}

    _all_can_due(sim)
    assert _can_ids(sim.poll_events()) == every_id, "`all` is not the boot default"

    assert resp(sim, ">1 can filter none").ok
    _all_can_due(sim)
    before = _rx_count(sim)
    assert _can_ids(sim.poll_events()) == set()
    # The frames arrived and the filter dropped them, rather than never being generated.
    assert _rx_count(sim) > before

    assert resp(sim, ">2 can filter 100 7FF").ok
    _all_can_due(sim)
    assert _can_ids(sim.poll_events()) == {0x100}

    assert resp(sim, ">3 can filter all").ok
    _all_can_due(sim)
    assert _can_ids(sim.poll_events()) == every_id

def test_second_can_bus_is_independent(sim: mcu_sim.Simulator) -> None:
    """SPEC 2.4/7: `can2 ...` addresses bus 2, whose filter, counters, traffic and echo are
    its own; bus 1 is the single-bus simulator unchanged."""
    bus1 = {0x100} | {cid for cid, *_ in mcu_sim.CAN_BUS}
    bus2 = {cid for cid, *_ in mcu_sim.CAN_BUS2}
    assert " can=2 " in resp(sim, ">1 info").data + " "

    _all_can_due(sim)
    lines = sim.poll_events()
    assert _can_ids(lines, 1) == bus1 and _can_ids(lines, 2) == bus2
    assert any(line.startswith("!can2 ") for line in lines)
    assert not any(line.startswith("!can1 ") for line in lines), "bus 1 is unmarked on the wire"

    # Filters are per bus, in both directions.
    assert resp(sim, ">2 can2 filter none").ok
    _all_can_due(sim)
    lines = sim.poll_events()
    assert _can_ids(lines, 1) == bus1 and _can_ids(lines, 2) == set()
    assert resp(sim, ">3 can2 filter all").ok
    assert resp(sim, ">4 can filter none").ok
    _all_can_due(sim)
    lines = sim.poll_events()
    assert _can_ids(lines, 1) == set() and _can_ids(lines, 2) == bus2
    assert resp(sim, ">5 can1 filter all").ok, "`can1` is a synonym for `can`"

    # The echo of a bus-2 transmit comes back on bus 2, and only its counters move.
    tx1_before = resp(sim, ">6 can stat").data
    assert resp(sim, ">7 can2 tx 610 AABB").ok
    for due_frame in sim.pending_echoes:
        assert due_frame[1].bus == 2
    sim.pending_echoes = [(0.0, f) for _, f in sim.pending_echoes]
    for cid in sim.next_can:   # nothing periodic due, so the echo is the only event
        sim.next_can[cid] = time.monotonic() + 60
    sim.next_heartbeat = time.monotonic() + 60
    lines = sim.poll_events()
    assert [line.split()[0] + " " + line.split()[3] for line in lines] == ["!can2 611"]
    assert resp(sim, ">8 can stat").data == tx1_before
    assert "tx=1" in resp(sim, ">9 can2 stat").data.split()

    # Out of range buses are badarg, as on the reference monitor; can22 is no family.
    assert resp(sim, ">10 can3 stat").err_code == 2
    assert resp(sim, ">11 can0 tx 100 -").err_code == 2
    assert resp(sim, ">12 can22 stat").err_code == 1


# --- typed plot sample encoding (SPEC 2.5) -------------------------------------------


def test_typed_sample_matches_spec_shape() -> None:
    # -1023 s2, 512 u2, 2.0 f4  ->  big-endian fixed-width hex, comma separated.
    packed = struct.pack("<hHf", -1023, 512, 2.0)
    line = mcu_sim._format_typed_sample("0", 0x12D687, packed, ("h", "H", "f"))
    assert line == "!ps 0 12D687 FC01,0200,40000000"


def test_typed_sample_f4_bit_exact() -> None:
    packed = struct.pack("<f", 1.0)
    line = mcu_sim._format_typed_sample("0", 1, packed, ("f",))
    assert line.endswith("3F800000")  # IEEE754 1.0f big-endian


def test_sim_emits_enum_and_bits_streams(sim: mcu_sim.Simulator) -> None:
    # Drive _poll_plot directly with a synthetic clock so no real sleeping is needed;
    # a few seconds of simulated time is enough for both !pd defs and !ps samples on
    # streams 1 (enum) and 2 (bits) to appear alongside stream 0.
    lines: list[str] = []
    now = time.monotonic()
    for _i in range(60):
        now += 0.05
        lines.extend(sim._poll_plot(now))

    defs: dict[str, p.PlotDef] = {}
    got_enum = False
    got_bits = False
    for line in lines:
        if line.startswith("!pd"):
            d = p.parse_plot_def(line)
            if d:
                defs[d.sid] = d
        elif line.startswith("!ps"):
            sid = line.split()[1]
            d = defs.get(sid)
            if not d:
                continue
            s = p.decode_plot_sample(line, d)
            if s and d.channels[0].kind == "enum":
                got_enum = got_enum or any(n == "state" for n, _ in s.points)
            if s and d.channels[0].kind == "bits":
                got_bits = got_bits or any(n in ("led", "irq", "pwm_en") for n, _ in s.points)

    assert got_enum, f"expected a decodable enum sample on stream 1, lines={lines!r}"
    assert got_bits, f"expected a decodable bits sample on stream 2, lines={lines!r}"


def test_flood_meets_the_requested_rate() -> None:
    # --flood exists so the capture path and the web UI's high-rate behaviour can be
    # exercised without a board that can saturate a link, so the rate it actually
    # produces is the whole point. Driven with a synthetic clock: no real sleeping.
    rate = 5000
    args = mcu_sim.build_parser().parse_args(["--flood", str(rate)])
    sim = mcu_sim.Simulator(args)
    now = sim.next_flood
    lines: list[str] = []
    for _ in range(200):          # 200 passes at 10 ms = 2 s of simulated time
        now += 0.01
        lines.extend(sim._poll_flood(now))

    assert all(line.startswith("flood line ") for line in lines)
    # Within a couple of percent of rate * 2 s; the +1 per pass rounds slightly high.
    assert 2 * rate <= len(lines) <= 2 * rate + 250, f"got {len(lines)} lines"
    # Sequence numbers are unbroken, so a consumer can detect real capture loss.
    seqs = [int(line.split()[2]) for line in lines]
    assert seqs == list(range(1, len(lines) + 1))


def _heartbeats(lines: list[str]) -> int:
    """How many 0x100 heartbeat frames are in a pass's output."""
    frames = [p.parse_can_event(ln) for ln in lines if ln.startswith("!can")]
    return len([f for f in frames if f is not None and f.can_id == 0x100])


def test_an_unsolicited_marker_every_15_s_parses_as_a_marker(sim: mcu_sim.Simulator) -> None:
    """The sim emits `!m @<tick> sim marker N` on its own (SPEC 2.5 shape), so the marker
    path is exercised with no `mark` command; the daemon classifies it as a marker."""
    now = time.monotonic()
    sim.next_heartbeat = now + 60
    for cid in sim.next_can:
        sim.next_can[cid] = now + 60
    sim.next_alive = now + 60
    assert [ln for ln in sim.poll_events() if ln.startswith("!m")] == [], "not due yet"
    sim.next_marker = now
    lines = [ln for ln in sim.poll_events() if ln.startswith("!m")]
    assert len(lines) == 1, lines
    assert re.fullmatch(r"!m @\d+ sim marker 1", lines[0]), lines[0]
    # serial_link files an `!` line as a marker when parse_marker accepts it.
    marker = p.parse_marker(lines[0])
    assert marker is not None and marker.text == "sim marker 1"
    assert sim.next_marker == pytest.approx(now + 15.0), "one marker every 15 s"
    sim.next_marker = now
    assert any(ln.endswith("sim marker 2") for ln in sim.poll_events()), "the count must climb"


def test_a_long_stall_re_anchors_the_periodic_schedules(
    sim: mcu_sim.Simulator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled sim must not resume by dumping its whole backlog in one pass.

    The heartbeat, CAN bus and plot loops caught up beat by beat with no cap,
    so one hour of owed time yielded hundreds of thousands of lines from a single
    poll_events(), all stamped with the same tick, and the write that followed was large
    enough to fill the send buffer. Windows' monotonic clock advances through suspend, so a
    suspend/resume reached this for real. The schedule is the sim's own state, so warping it
    is the deterministic way to model the stall: no sleeping, no wall-clock threshold.
    The sim's clock is held still, or a runner that stalls between two passes makes the
    second one owe beats.
    """
    sim.args.plot = True
    now = time.monotonic()
    monkeypatch.setattr(sim_module, "time", types.SimpleNamespace(
        monotonic=lambda: now, monotonic_ns=time.monotonic_ns))
    stall = 3600.0
    sim.next_heartbeat = now - stall
    for cid in sim.next_can:
        sim.next_can[cid] = now - stall
    sim.next_reading = now - stall
    sim.next_plot = now - stall
    sim.next_plot_def = now - stall

    lines = sim.poll_events()
    cap = mcu_sim.PERIODIC_MAX_BURST
    # 5 CAN ids (heartbeat plus CAN_BUS) and 4 plot lines per beat, each capped; the !pd
    # defs are not periodic beats and ride along once, as do the narration lines.
    periodic = 1 + len(mcu_sim.CAN_BUS) + len(mcu_sim.CAN_BUS2) + 4
    assert len(lines) <= cap * periodic + 6, len(lines)
    assert _heartbeats(lines) == cap
    # The narration does not catch up at all: one owed reading, not `cap` of them.
    assert len([ln for ln in lines if ln.startswith("vbat=")]) == 1

    # Re-anchored to now, not still owing the backlog: the next pass at the same instant
    # is due nothing, and one period later exactly one beat.
    assert sim.poll_events() == []
    assert sim.next_heartbeat > now
    sim.next_heartbeat = now
    assert _heartbeats(sim.poll_events()) == 1


def test_flood_off_by_default(sim: mcu_sim.Simulator) -> None:
    assert sim.args.flood == 0
    assert sim._poll_flood(time.monotonic() + 10.0) == []


# --- the serving loops must outlive a failure ----------------------------------------


class _AcceptFailsOnce:
    """A listening socket whose first accept() raises a transient error.

    ECONNABORTED (a peer that resets between connect and accept) and EMFILE (fd
    pressure) both leave the listener perfectly usable.
    """

    def __init__(self, srv: socket.socket, err: int) -> None:
        self._srv = srv
        self._err = err
        self.failures = 0

    def accept(self):
        if self.failures == 0:
            self.failures += 1
            raise OSError(self._err, "simulated transient accept failure")
        return self._srv.accept()

    def __getattr__(self, name):
        return getattr(self._srv, name)


class _CloseFails:
    """A connection whose close() raises, as a socket with unflushed data can."""

    def __init__(self, conn: socket.socket) -> None:
        self._conn = conn
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        raise OSError(errno.EIO, "simulated close failure")

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _ClientCloseFails:
    """A listening socket handing out connections that fail to close."""

    def __init__(self, srv: socket.socket) -> None:
        self._srv = srv
        self.conns: list[_CloseFails] = []

    def accept(self):
        conn, addr = self._srv.accept()
        wrapped = _CloseFails(conn)
        self.conns.append(wrapped)
        return wrapped, addr

    def __getattr__(self, name):
        return getattr(self._srv, name)


def _ping_over_tcp(port: int, timeout: float = 5.0) -> str:
    """Send `>1 ping` and return the response line, or "" if none arrives.

    "" is the healthy-while-dead symptom: the listener is still bound, so connect()
    completes out of the kernel backlog, but no thread is behind it to answer.
    """
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
        conn.sendall(b">1 ping\n")
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            conn.settimeout(max(0.01, deadline - time.monotonic()))
            try:
                chunk = conn.recv(4096)
            except (TimeoutError, OSError):
                break
            if not chunk:
                break
            buf.extend(chunk)
            for raw in buf.split(b"\n"):
                if raw.startswith(b"<1 "):
                    return raw.decode("ascii", "replace")
    return ""


@pytest.mark.parametrize("err", [errno.ECONNABORTED, errno.EMFILE])
def test_listener_survives_a_transient_accept_error(err: int) -> None:
    """Breaking the accept loop on any OSError left the listener bound with no thread
    behind it: the daemon reconnected to a corpse, saw a healthy port, and exchanged
    nothing ever again. Only a genuine shutdown may end the loop."""
    args = mcu_sim.build_parser().parse_args([])
    srv = mcu_sim.open_tcp_listener(0)
    port = srv.getsockname()[1]
    flaky = _AcceptFailsOnce(srv, err)
    stop = threading.Event()
    thread = threading.Thread(
        target=mcu_sim.serve_listener, args=(args, flaky, stop), daemon=True
    )
    thread.start()
    try:
        assert _ping_over_tcp(port) == "<1 OK monitor 1 sim"
        assert flaky.failures == 1
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(timeout=5.0)
        srv.close()


def test_listener_survives_a_failing_client_close() -> None:
    """`with conn:` put the implicit close() outside the per-client guard, so an OSError
    from it killed the serving thread the guard had just saved."""
    args = mcu_sim.build_parser().parse_args([])
    srv = mcu_sim.open_tcp_listener(0)
    port = srv.getsockname()[1]
    listener = _ClientCloseFails(srv)
    stop = threading.Event()
    thread = threading.Thread(
        target=mcu_sim.serve_listener, args=(args, listener, stop), daemon=True
    )
    thread.start()
    try:
        assert _ping_over_tcp(port) == "<1 OK monitor 1 sim"   # first client, then closes
        assert _ping_over_tcp(port) == "<1 OK monitor 1 sim"   # served after the failed close
        assert listener.conns[0].close_calls == 1
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(timeout=5.0)
        for wrapped in listener.conns:
            wrapped._conn.close()   # the wrapper only ever raised; close the real socket
        srv.close()


class _DeadListener:
    """A listener whose accept() always fails. `fd` is what fileno() reports, so the two
    halves of the fd-dead test - a dead-descriptor errno, and a socket already closed
    underneath the loop - can be driven one at a time."""

    def __init__(self, err: int, fd: int) -> None:
        self._err = err
        self._fd = fd
        self.accepts = 0

    def fileno(self) -> int:
        return self._fd

    def accept(self):
        self.accepts += 1
        raise OSError(self._err, "simulated dead listener")


@pytest.mark.parametrize("err,fd", [(errno.EBADF, 3), (errno.ECONNABORTED, -1)])
def test_listener_stops_when_the_socket_is_gone(err: int, fd: int) -> None:
    """The mirror of test_pty_stops_when_the_master_is_gone, and the same distinction: a
    dead descriptor is not a transient accept failure. Retrying one spins at
    1/ERROR_BACKOFF_S forever printing the same line, with no client and no way to get one.

    Runs with `stop=None`, the standalone `serve_tcp` shape. Every other test reaches this
    loop with a stop event, and SimHandle.stop() sets it before closing the socket, so the
    loop exits on the event whatever the break below does."""
    args = mcu_sim.build_parser().parse_args([])
    dead = _DeadListener(err, fd)
    thread = threading.Thread(target=mcu_sim.serve_listener, args=(args, dead, None), daemon=True)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "the accept loop is retrying a listener that is gone"
    assert dead.accepts >= 1

@pytest.mark.skipif(os.name != "posix", reason="pty transport is POSIX-only")
def test_pty_session_survives_a_failing_poll(tmp_path, monkeypatch) -> None:
    """The TCP path has kept serving across a failed session since the healthy-while-dead
    fix; the pty path had no guard at all, so the same exception ended the process."""
    import serial

    symlink = tmp_path / "sim-pty"
    args = mcu_sim.build_parser().parse_args(["--pty", "--symlink", str(symlink)])
    done = threading.Event()
    real_poll = mcu_sim.Simulator.poll_events
    failed: list[bool] = []

    def flaky_poll(self):
        if not failed:
            failed.append(True)
            raise RuntimeError("simulated event-poll failure")
        if done.is_set():
            raise KeyboardInterrupt   # ends serve_pty cleanly, leaving no thread behind
        return real_poll(self)

    monkeypatch.setattr(mcu_sim.Simulator, "poll_events", flaky_poll)
    thread = threading.Thread(target=mcu_sim.serve_pty, args=(args,), daemon=True)
    thread.start()
    ser = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (failed and symlink.is_symlink()):
            time.sleep(0.02)
        assert failed, "the injected failure never ran"
        # Without the guard the exception unwinds out of serve_pty, whose finally removes
        # the symlink and closes the pty: the session is gone rather than restarted.
        assert symlink.is_symlink(), "serve_pty did not survive the failing poll"
        ser = serial.Serial(str(symlink), baudrate=115200, timeout=1.0)
        ser.write(b">1 ping\n")
        buf = bytearray()
        deadline = time.monotonic() + 5.0
        line = ""
        while time.monotonic() < deadline and not line:
            buf.extend(ser.read_until(b"\n"))
            for raw in buf.split(b"\n"):
                if raw.startswith(b"<1 "):
                    line = raw.decode("ascii", "replace")
        assert line == "<1 OK monitor 1 sim"
    finally:
        done.set()
        if ser is not None:
            ser.close()
        thread.join(timeout=5.0)


@pytest.mark.skipif(os.name != "posix", reason="pty transport is POSIX-only")
def test_pty_stops_when_the_master_is_gone(tmp_path, monkeypatch) -> None:
    """The per-session guard must make the same distinction the accept loop makes: a dead
    descriptor is not a failed session. Restarting on one spins at 10 Hz forever, printing
    the same error, with no client and no way to get one."""
    symlink = tmp_path / "sim-pty"
    args = mcu_sim.build_parser().parse_args(["--pty", "--symlink", str(symlink)])

    def dead_fd_poll(self):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(mcu_sim.Simulator, "poll_events", dead_fd_poll)
    thread = threading.Thread(target=mcu_sim.serve_pty, args=(args,), daemon=True)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "serve_pty is restarting the session on a dead master"


def test_pty_is_refused_on_windows(monkeypatch, capsys) -> None:
    """The gate `serve_pty` opens with, driven from either platform: without it the pty
    import fails at runtime instead of the user being told why. `os.name` is patched
    rather than the module's own copy because sim.py reads it off the module."""
    monkeypatch.setattr(mcu_sim.os, "name", "nt")
    args = mcu_sim.build_parser().parse_args(["--pty"])
    assert mcu_sim.serve_pty(args) == 2
    assert "Windows" in capsys.readouterr().err

# --- emitted lines stay inside the protocol limits ------------------------------------


def test_emitted_lines_are_bounded_to_the_spec_limit(capsys) -> None:
    """SPEC 2.1 caps a line at 255 bytes and a real monitor's TX buffer enforces that
    physically; the sim must not be able to hand the host a longer one."""
    encoded = mcu_sim.encode_lines(["x" * 300, ">2 short"])

    lines = encoded.decode("ascii").rstrip("\n").split("\n")
    assert lines == ["x" * p.MAX_LINE_BYTES, ">2 short"]
    assert not any(p.is_oversized(line) for line in lines)
    assert "truncating" in capsys.readouterr().err


def test_an_oversized_response_is_answered_overflow_not_truncated() -> None:
    """SPEC 2.3: a response that will not fit is `ERR 8 overflow`; a cut hex payload
    cannot be told from a short one. An event is cut at its last space, with a notice."""
    over = "<9 OK " + "AB" * 200
    assert mcu_sim.encode_lines([over]) == b"<9 ERR 8 overflow\n"
    event = "!m a " + "e" * 300
    assert mcu_sim.encode_lines([event]) == b"!m a\n!e event m overflow\n"


# --- review round 2: sanitization, filter flag, tokenizer, usage errors ---------------


def test_can_filter_kind_x_extended_plain_standard_all_both(sim: mcu_sim.Simulator) -> None:
    """SPEC 2.4: an `x` filter passes only extended frames, a plain one only standard
    frames, and `all` both, as monitor.c's filter does.

    Mask 0 matches every id, so the kind is the only thing deciding here.
    """
    every_id = {0x100} | {cid for cid, *_ in mcu_sim.CAN_BUS}
    ext_ids = {cid for cid, _period, ext, *_ in mcu_sim.CAN_BUS if ext}
    assert ext_ids and ext_ids != every_id

    assert resp(sim, ">1 can filter 0 0 x").ok
    _all_can_due(sim)
    assert _can_ids(sim.poll_events()) == ext_ids

    assert resp(sim, ">2 can filter 0 0").ok
    _all_can_due(sim)
    assert _can_ids(sim.poll_events()) == every_id - ext_ids

    assert resp(sim, ">3 can filter all").ok
    _all_can_due(sim)
    assert _can_ids(sim.poll_events()) == every_id


def test_tab_separated_command_is_one_token_and_badcmd(sim: mcu_sim.Simulator) -> None:
    """monitor.c tokenize() splits on ' ' alone, so this is one unknown command name.

    It used to drive the GPIO (and fire the SPEC 7 debug burst) on a line the reference
    firmware answers ERR 1 badcmd.
    """
    r = resp(sim, ">1 gpio\tset\tled\t1")
    assert not r.ok and r.err_name == "badcmd"
    assert resp(sim, ">2 gpio get led").data == "0", "the tab line must not have set the pin"
    # _is_gpio_set is module-private, so it is not on the tools/mcu_sim.py shim.
    assert not sim_module._is_gpio_set(">1 gpio\tset\tled\t1"), "no debug burst for a badcmd"

    r = resp(sim, ">3 ping\x0bx")
    assert not r.ok and r.err_name == "badcmd"
    assert resp(sim, ">4 ping").ok


def test_outgoing_lines_carry_no_control_bytes(sim: mcu_sim.Simulator) -> None:
    """SPEC 2.2 / monitor.c write_line(): every byte outside printable ASCII is replaced.

    The reflected payload is the reachable case: the caller chooses the bytes.
    """
    reflected = mcu_sim.encode_lines(sim.handle_line(">1 pi\x00ng"))
    assert reflected == b"<1 ERR 1 badcmd unknown pi.ng\n"

    assert resp(sim, ">2 mark a\x01b").ok
    marks = [line for line in sim.poll_events() if line.startswith("!m")]
    assert marks and "\x01" in marks[0], "the sim builds the raw mark; encode_lines cleans it"
    encoded = mcu_sim.encode_lines(marks)
    assert b"\x01" not in encoded and encoded.endswith(b" a.b\n")


def test_an_empty_pass_encodes_to_nothing() -> None:
    assert mcu_sim.encode_lines([]) == b"", "an empty pass must not emit a blank line"


def test_out_of_range_tcp_port_is_a_usage_error(capsys) -> None:
    """Out of range reached bind() and produced a crash file for a typo."""
    for bad in ("70000", "-1", "nine"):
        with pytest.raises(SystemExit) as exc:
            mcu_sim.build_parser().parse_args(["--tcp-port", bad])
        assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--tcp-port" in err and "must be 0..65535" in err
    # 0 stays legal: it is the documented "pick an ephemeral port" spelling.
    assert mcu_sim.build_parser().parse_args(["--tcp-port", "0"]).tcp_port == 0


def test_garbage_injector_bypasses_the_sanitizer() -> None:
    # --garbage exists to emit what a conformant firmware cannot (SPEC 7); the SPEC 2.2
    # sanitizer must not repair its junk into a line the daemon has no trouble with.
    args = mcu_sim.build_parser().parse_args(["--garbage"])
    s = mcu_sim.Simulator(args)
    raw = b""
    for _ in range(1000):
        raw += mcu_sim.encode_lines(s.poll_events())
    assert b"\x01\x02\x7f binary junk \x00 line" in raw


def _narrate(sim: mcu_sim.Simulator, seconds: float, step: float = 0.05) -> list[str]:
    """Drive the narration over `seconds` of simulated time, returning the lines.

    Both clocks are synthetic: `now` for the periodic beats, and `state.start_ns` shifted
    back so tick_ms (which drives the state machine) follows the same timeline. Nothing
    sleeps, and no global clock is patched.
    """
    lines: list[str] = []
    base_now = sim.next_reading - 2.0   # the simulator's construction time
    elapsed = 0.0
    while elapsed < seconds:
        elapsed += step
        sim.state.start_ns = time.monotonic_ns() - int(elapsed * 1e9)
        lines.extend(sim._poll_narration(base_now + elapsed))
    return lines


def test_narration_is_readable_and_stays_off_the_wire(sim: mcu_sim.Simulator) -> None:
    """The demo terminal is unreadable when every line is machine output, so the sim
    narrates itself. Every added line must stay plain debug text: one that parsed as an
    event, a response or a marker would be fabricated protocol traffic, not narration."""
    seconds = 70.0
    lines = _narrate(sim, seconds)

    assert any(re.fullmatch(r"state: (IDLE|ARMED|RUN) -> (IDLE|ARMED|RUN)", ln) for ln in lines), \
        f"no state transition narrated, lines={lines[:20]!r}"
    readings = [ln for ln in lines if ln.startswith("vbat=")]
    assert readings, f"no periodic reading, lines={lines[:20]!r}"
    # 0.5 Hz, so roughly `seconds / 2` of them; a catch-up bug would emit a burst.
    assert 0.8 * seconds / 2 <= len(readings) <= seconds / 2 + 1, len(readings)
    assert any(ln.startswith("WARN ") for ln in lines), "no warning-shaped line in a minute"
    assert any(ln.startswith("ERR ") for ln in lines), "no ERR-shaped line in a minute"

    # Under 2 lines/s total: the narration must not move the measured payload figures.
    assert len(lines) / seconds < 2.0, f"{len(lines)} lines in {seconds}s"

    for ln in lines:
        assert p.classify(ln) is p.LineClass.DEBUG, ln
        assert p.parse_plot_adhoc(ln) is None, ln
        assert p.parse_plot_def(ln) is None, ln
        assert p.parse_can_event(ln) is None, ln
        assert p.parse_marker(ln) is None, ln
        with pytest.raises(p.ProtocolError):
            p.parse_response(ln)


def test_narration_does_not_catch_up_after_a_stall(sim: mcu_sim.Simulator) -> None:
    """A stalled poll must narrate the present, not replay the backlog: catching up on a
    minute of readings at once is exactly the wall of text the narration replaces."""
    sim.state.start_ns = time.monotonic_ns() - 60_000_000_000
    lines = sim._poll_narration(sim.next_reading + 60.0)
    assert len(lines) <= 3, lines
    assert sum(ln.startswith("vbat=") for ln in lines) == 1, lines


def test_poll_events_narrates_with_no_command_typed(sim: mcu_sim.Simulator) -> None:
    """Through the real entry point, not just the helper: the demo narrates plain lines
    with no command typed."""
    base = time.monotonic_ns()
    lines: list[str] = []
    for step in range(20):
        sim.state.start_ns = base - int(step * 0.25 * 1e9)
        lines.extend(str(ln) for ln in sim.poll_events())
    plain = [ln for ln in lines if not ln.startswith("!")]
    assert any(ln.startswith("state: ") for ln in plain), f"nothing narrated, lines={lines!r}"
    assert not any("sim alive" in ln for ln in lines), "the bare alive beat is back"


def test_plot_defs_declare_units_on_more_than_one_channel() -> None:
    """The web UI's unit handling (legend suffix, cursor readout, the channel list) is
    only demonstrated by a channel that declares one; one unit in the whole demo left
    every other consumer of the field untested against the simulator."""
    args = mcu_sim.build_parser().parse_args(["--plot"])
    s = mcu_sim.Simulator(args)
    defs = [d for ln in s._poll_plot(time.monotonic()) if (d := p.parse_plot_def(ln))]
    assert defs, "no !pd definitions on the first plot poll"
    chans = [c for d in defs for c in d.channels]
    with_unit = sorted(c.name for c in chans if c.unit)
    with_scale = sorted(c.name for c in chans if c.scale is not None)
    assert len(with_unit) > 1, f"units on {with_unit}"
    assert len(with_scale) > 1, f"scales on {with_scale}"


def _plot_heads(flags: list[str]) -> set[str]:
    """The distinct `!p` / `!pd N` / `!ps N` heads a second of plot polling emits."""
    s = mcu_sim.Simulator(mcu_sim.build_parser().parse_args(flags))
    s.next_plot -= 1.0   # a second of samples owed, through the real gate in poll_events
    lines = [str(ln) for ln in s.poll_events()]
    return {" ".join(ln.split()[:2]) if ln.startswith(("!pd", "!ps")) else "!p"
            for ln in lines if ln.startswith("!p")}


def test_demo_drops_only_the_adhoc_stream() -> None:
    """`mcuscoped --sim` shows one analog chart (typed stream 0) beside the digital panel;
    the full --plot set, which the plot tests are written against, must not change."""
    full = {"!p", "!pd 0", "!pd 1", "!pd 2", "!ps 0", "!ps 1", "!ps 2"}
    assert _plot_heads(["--plot"]) == full
    assert _plot_heads(["--demo"]) == full - {"!p"}, "--demo must imply plotting"
    # The two together are the demo: a flag that removes a stream cannot be undone by the
    # flag that is its superset.
    assert _plot_heads(["--plot", "--demo"]) == full - {"!p"}
    assert _plot_heads([]) == set(), "no plot flag, no plot lines"


def test_demo_keeps_one_can_id_per_table_feature() -> None:
    """Four rows over two buses: a changing standard id, an extended id, a remote frame and a
    second bus. The default bus, which the CAN tests are written against, keeps all seven."""
    for flags, bus1, bus2 in ((["--demo"], {0x100, 0x18A, 0x400}, {0x610}),
                              ([], {0x100, 0x200, 0x18A, 0x321, 0x400}, {0x610, 0x611})):
        sim = mcu_sim.Simulator(mcu_sim.build_parser().parse_args(flags))
        _all_can_due(sim)
        lines = [str(ln) for ln in sim.poll_events()]
        assert _can_ids(lines, 1) == bus1, flags
        assert _can_ids(lines, 2) == bus2, flags
        frames = [p.parse_can_event(ln) for ln in lines if ln.startswith("!can")]
        assert any(f.ext for f in frames) and any(f.rtr for f in frames), flags


def test_the_daemon_demo_runs_the_demo_plot_set(tmp_path) -> None:
    from mcuscope import daemon as daemon_mod
    from mcuscope.config import Config

    config = Config()
    config.storage.db_path = str(tmp_path / "capture.db")
    link = daemon_mod._start_sim(config)("sim://demo", 115200)
    args = link._source.args
    assert args.demo, "mcuscoped --sim went back to the full plot and CAN set"


def _edges(values: list[int]) -> list[int]:
    """Sample indexes at which a sampled signal changes value."""
    return [i for i in range(1, len(values)) if values[i] != values[i - 1]]


def test_demo_plot_signals_read_at_30_s_and_move_at_5_s() -> None:
    """The web UI's default window is 30 s. The --plot signals drew tri and ftest as
    interleaved hatching, pwm_en (200 ms) as a solid block and the state enum as dense
    crossings, so under --demo every signal must be slow enough to read there and still
    visibly move in a 5 s window."""
    rate = 20  # samples per second, as _poll_plot emits them
    ticks = [i * 1000 // rate for i in range(120 * rate)]
    sig = [mcu_sim._plot_signals(t, True) for t in ticks]
    win30, win5 = 30 * rate, 5 * rate

    def windows(series: list[int], width: int) -> list[list[int]]:
        return [series[i : i + width] for i in range(0, len(series) - width, rate // 2)]

    for bit, name in enumerate(("led", "irq", "pwm_en")):
        lane = [(s[4] >> bit) & 1 for s in sig]
        for w in windows(lane, win30):
            # About 230 px of lane at the 360 px default: 30 edges is one per ~8 px.
            assert len(_edges(w)) <= 30, f"{name} is too dense to read at 30 s"
        for w in windows(lane, win5):
            assert _edges(w), f"{name} shows no edge in some 5 s window"
        widths = [b - a for a, b in zip(_edges(lane), _edges(lane)[1:], strict=False)]
        assert min(widths) >= 0.25 * rate, f"{name} has a level too short to see at 30 s"

    state = [s[3] for s in sig]
    steps = _edges(state)
    # A label like ARMED needs about 5 s of a 30 s lane to fit between its crossings.
    assert min(b - a for a, b in zip(steps, steps[1:], strict=False)) >= 5 * rate
    assert all(len(_edges(w)) >= 2 for w in windows(state, win30)), "the enum must step at 30 s"
    assert sorted(set(state)) == [0, 1, 2]

    tri, ftest = [s[0] for s in sig], [s[2] for s in sig]
    for name, series in (("tri", tri), ("ftest", ftest)):
        for w in windows(series, win5):
            assert max(w) - min(w) > 0, f"{name} is flat in some 5 s window"
        rises = [i for i in range(1, len(series)) if series[i - 1] < 0 <= series[i]]
        period = (rises[-1] - rises[0]) / (len(rises) - 1) / rate
        assert period >= 8, f"{name} repeats every {period:.1f} s: dense hatching at 30 s"
    assert tri != ftest


def test_demo_narration_follows_the_slow_enum_stream() -> None:
    """The narrated `state:` line and the typed enum are one state machine: under --demo a
    narration still stepping every second would tell a different story from the lane."""
    fast = mcu_sim.Simulator(mcu_sim.build_parser().parse_args([]))
    demo = mcu_sim.Simulator(mcu_sim.build_parser().parse_args(["--demo"]))
    count = {}
    for name, s in (("fast", fast), ("demo", demo)):
        count[name] = sum(ln.startswith("state: ") for ln in _narrate(s, 20.0, step=0.25))
    assert count["demo"] == 3, f"a 6 s step over 20 s narrates 3 transitions, got {count}"
    assert count["fast"] >= 19, f"without --demo the state machine keeps its 1 s step, got {count}"
    assert mcu_sim._plot_signals(7000, False) != mcu_sim._plot_signals(7000, True)


# -- simulator ------------------------------------------------------------------------


def _fresh_sim() -> mcu_sim.Simulator:
    return mcu_sim.Simulator(mcu_sim.build_parser().parse_args([]))


@pytest.mark.parametrize(
    ("cmd", "ext"),
    [(">1 can tx 7FF DEAD", False), (">1 can tx 1FFFFFFF DEAD x", True)],
)
def test_can_tx_at_the_top_of_the_id_range_does_not_raise(cmd: str, ext: bool) -> None:
    """`can tx 7FF` answered OK and then killed the simulator thread for good.

    The echo frame is id+1, and 0x7FF + 1 is out of range for a standard frame, so
    format_can_event raised from inside poll_events. That escaped the serving loop while
    the listening socket stayed open, so the daemon reconnected into a backlog nobody was
    accepting from and reported a healthy port that never produced another byte.
    """
    sim_module = _fresh_sim()
    assert sim_module.handle_line(cmd) == ["<1 OK"]
    # The echo is due 20 ms later; poll until it lands rather than sleeping a fixed time.
    deadline = time.monotonic() + 2.0
    echoed: list[str] = []
    while time.monotonic() < deadline and not echoed:
        echoed = [ln for ln in sim_module.poll_events() if ln.startswith("!can")]
        time.sleep(0.005)
    assert echoed, "the echo never arrived"
    # It wrapped inside its own range instead of overflowing out of it, so every frame it
    # produced is one the parser accepts.
    top = p.CAN_ID_MAX_EXT if ext else p.CAN_ID_MAX_STD
    for ln in echoed:
        frame = p.parse_can_event(ln)
        assert frame is not None, ln
        assert frame.can_id <= top


def test_can_filter_takes_the_x_flag_and_refuses_the_r_flag() -> None:
    """SPEC 2.4: `x` is accepted and passed to the port layer, `r` is refused.

    Both were refused here, which is the *stricter* mistake and so the quiet one: the sim is
    a second implementation of SPEC 5, and a firmware that follows the spec would have been
    judged wrong by the tool meant to model it. The test named only `r` and pinned both.
    """
    sim_module = _fresh_sim()
    assert sim_module.handle_line(">1 can filter 100 700") == ["<1 OK"]
    assert sim_module.handle_line(">2 can filter 100 700 x") == ["<2 OK"]
    assert sim_module.state.can[1].filter_ext is True
    for bad in (">3 can filter 100 700 r", ">3 can filter 100 700 z", ">3 can filter 1 2 x y"):
        resp = p.parse_response(sim_module.handle_line(bad)[0])
        assert not resp.ok, bad
        assert resp.err_name == "badarg", bad


def test_a_refused_can_filter_leaves_the_old_one_in_force(sim: mcu_sim.Simulator) -> None:
    """As monitor.c does: both arguments are parsed before either is stored."""
    assert resp(sim, ">1 can filter 100 7FF").ok
    before = dataclasses.replace(sim.state.can[1])
    assert resp(sim, ">2 can filter 200 zz").err_name == "badarg"
    assert sim.state.can[1] == before


# --- sim-only fault controls (SPEC 7) --------------------------------------------------


def test_sim_can_state_and_err_show_in_can_stat(sim: mcu_sim.Simulator) -> None:
    assert resp(sim, ">1 can stat").data.endswith("state=active")
    assert resp(sim, ">2 sim can state busoff").ok
    assert resp(sim, ">3 sim can err 7").ok
    assert resp(sim, ">4 can stat").data == "rx=0 tx=0 err=7 state=busoff"
    # Per bus: bus 2 is untouched, and `can2` addresses it.
    assert resp(sim, ">5 can2 stat").data.endswith("err=0 state=active")
    resp(sim, ">6 sim can2 state passive")
    assert resp(sim, ">7 can2 stat").data.endswith("state=passive")
    assert resp(sim, ">8 can stat").data.endswith("state=busoff")


@pytest.mark.parametrize("bad", [
    "sim can state sleeping", "sim can err -1", "sim can err 4294967296", "sim can3 state active",
    "sim can state", "sim nope", "sim", "sim fail", "sim fail 10", "sim fail nope",
    "sim fail 0", "sim fail buserr 0", "sim fail buserr 1001", "sim fail buserr 1 2",
])
def test_sim_controls_refuse_bad_arguments(sim: mcu_sim.Simulator, bad: str) -> None:
    r = resp(sim, f">1 {bad}")
    assert r.ok is False and r.err_name in ("badarg", "badcmd"), r
    assert resp(sim, ">2 can stat").data == "rx=0 tx=0 err=0 state=active"   # nothing changed
    assert resp(sim, ">3 ping").ok                               # no fail armed


@pytest.mark.parametrize("code", sorted(p.ERROR_NAMES))
def test_sim_fail_answers_every_error_code(sim: mcu_sim.Simulator, code: int) -> None:
    for token in (str(code), p.ERROR_NAMES[code]):
        assert resp(sim, f">1 sim fail {token}").ok
        r = resp(sim, ">2 ping")
        assert (r.ok, r.err_code, r.err_name) == (False, code, p.ERROR_NAMES[code])
        assert resp(sim, ">3 ping").ok   # one-shot by default


def test_sim_fail_counts_down_and_can_be_cancelled(sim: mcu_sim.Simulator) -> None:
    resp(sim, ">1 sim fail timeout 2")
    assert resp(sim, ">2 ping").err_name == "timeout"
    assert resp(sim, ">3 sim fail off").ok   # `sim` itself is never failed
    assert resp(sim, ">4 ping").ok
    resp(sim, ">5 sim fail busy 2")
    assert resp(sim, ">6 gpio get led").err_name == "busy"
    assert resp(sim, ">7 info").err_name == "busy"
    assert resp(sim, ">8 info").ok


def test_a_refused_sim_fail_leaves_the_armed_one(sim: mcu_sim.Simulator) -> None:
    """SPEC 7: a bad argument changes nothing."""
    assert resp(sim, ">1 sim fail timeout 2").ok
    assert resp(sim, ">2 sim fail nack 9999").err_name == "badarg"
    assert resp(sim, ">3 ping").err_name == "timeout"
    assert resp(sim, ">4 ping").err_name == "timeout"
    assert resp(sim, ">5 ping").ok
