"""The PlotJuggler stream is sent from the loop the capture runs on, so its socket may never
wait: a full send buffer has to cost a datagram, not the capture."""

from __future__ import annotations

from mcuscope.pjstream import PlotJugglerStreamer


def test_the_datagram_socket_never_blocks() -> None:
    pj = PlotJugglerStreamer()
    pj.configure(True, "127.0.0.1:9870")
    try:
        sock, _addr = pj._target
        assert sock.getblocking() is False
    finally:
        pj.close()
