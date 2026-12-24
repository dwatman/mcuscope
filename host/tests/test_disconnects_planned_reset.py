"""How long a disconnect may last and still be a planned reset (SPEC 3.4 `expect_reset`)."""

from __future__ import annotations

import time

import pytest

from mcuscope.disconnects import RESET_LIMIT_S, Disconnect, gap_texts, planned_reset

HINT = "if this was a planned reset, set expect_reset"


@pytest.mark.parametrize("seconds, planned", [
    (0.5, True), (RESET_LIMIT_S, True), (RESET_LIMIT_S + 5, False)])
def test_only_a_short_disconnect_is_a_planned_reset(seconds, planned) -> None:
    """A board that was gone for longer had a fault, and accepting it passes a run that was
    not watched."""
    down = Disconnect("b", 100.0, 100.0 + seconds, seconds)
    assert planned_reset([down]) is planned
    assert (HINT in gap_texts([down], expect_reset=False)[0]) is planned


def test_a_port_still_away_is_a_possible_reset_only_for_that_long() -> None:
    """The hint would otherwise send the reader to an option that cannot help."""
    now = time.time()
    lately = Disconnect("b", now - RESET_LIMIT_S / 2)
    long_ago = Disconnect("b", now - 10 * RESET_LIMIT_S)
    assert planned_reset([lately], or_lasting=True)
    assert not planned_reset([lately]), "not back yet, so not accepted as one"
    assert not planned_reset([long_ago], or_lasting=True)
    assert HINT in gap_texts([lately], expect_reset=False)[0]
    assert HINT not in gap_texts([long_ago], expect_reset=False)[0]
