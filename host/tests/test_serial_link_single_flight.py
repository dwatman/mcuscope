"""One command, and one raw write or break, at a time per port (SPEC 3.2, 3.4)."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from mcuscope import serial_link
from tests.support import attach_quiet, on_loop
from tests.test_serial_link_tx import _port, _RowStore, _Wire


async def test_a_second_command_is_not_written_until_the_first_has_ended() -> None:
    """A monitor with one receive buffer loses the first command when the second lands on it,
    and both callers would then read a timeout."""
    port, wire = _port(_RowStore())
    waiting: list[int] = []

    def write(data: bytes) -> None:
        waiting.append(len(port._pending))

    wire.write = write
    results = await asyncio.gather(*(port.send_command(f"ping {i}", 100) for i in range(3)))
    assert [r["status"] for r in results] == ["timeout"] * 3
    assert waiting == [1, 1, 1], "a command went out while another was unanswered"


async def test_breaks_queued_on_one_port_do_not_hold_up_another(monkeypatch) -> None:
    """Every port writes through one pool of threads: with each break waiting in a thread of
    its own, a script that repeats them stops the writes of every other port."""
    let_go = threading.Event()

    class HeldBreak(_Wire):
        def send_break(self, seconds: float) -> bool:
            return let_go.wait(30)

    pool = ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(serial_link, "_write_pool", pool)
    busy, _ = _port(_RowStore())
    busy._link = HeldBreak()
    other, wire = _port(_RowStore())
    breaks = [asyncio.ensure_future(busy.send_break(1)) for _ in range(3)]
    try:
        send = asyncio.ensure_future(other.send_raw("hello"))   # after every break has queued
        await asyncio.wait_for(send, timeout=5.0)
        assert len(wire.write_entered) == 1
        assert not any(b.done() for b in breaks)
    finally:
        let_go.set()
        await asyncio.gather(*breaks, return_exceptions=True)
        pool.shutdown()


def test_an_unanswered_command_counts_only_the_lines_received_meanwhile(client) -> None:
    """`rx_lines` tells a silent board from one that talks and has no monitor; the lines from
    before the command say nothing about either."""
    attach_quiet(client, "b")
    port = client.app.state.ports.get("b")

    async def receive(data: bytes) -> None:
        port._on_bytes(time.time(), data)
        while port._rx_out < port._rx_in:
            await asyncio.sleep(0.005)

    on_loop(client, receive(b"one\ntwo\nthree\n"))
    out = client.post("/cmd", json={"port": "b", "cmd": "ping", "timeout_ms": 50}).json()
    assert (out["status"], out["rx_lines"], out["rx_bytes"]) == ("timeout", 0, 0), out
