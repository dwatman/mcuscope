"""A channel name two streams share is described by the newest definition (SPEC 2.5), also
after a decoder has taken over the definitions a live one learned."""

from __future__ import annotations

from mcuscope import protocol as p


def test_an_adopted_definition_counts_as_the_newest() -> None:
    primed, live = p.PlotDecoder(), p.PlotDecoder()
    primed.learn("!pd 0 temp:u1:C")
    primed.learn("!pd 1 temp:u1:F")
    assert primed.channel_meta()["temp"]["sid"] == "1"
    live.learn("!pd 0 temp:u1:K")
    primed.adopt(live)
    assert primed.channel_meta()["temp"]["sid"] == "0"
