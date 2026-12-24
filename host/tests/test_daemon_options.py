"""`mcuscoped --sim` beside a config that has a `sim` port, and the short-token warning."""

from __future__ import annotations

from mcuscope import daemon
from mcuscope.config import Config, PortConfig


def test_the_demo_port_replaces_a_configured_port_of_its_name() -> None:
    """Two ports of one alias: the second attach fails, so `--sim` would show the configured
    device in place of the demo."""
    config = Config(ports=[PortConfig(alias="sim", device="socket://127.0.0.1:9900"),
                           PortConfig(alias="board", device="COM7")])
    daemon._start_sim(config)
    assert [(pc.alias, pc.device) for pc in config.ports] == [
        ("board", "COM7"), ("sim", "sim://demo")]


def test_the_short_token_warning_ends_at_the_length_it_names(capsys) -> None:
    daemon._warn_if_exposed("0.0.0.0", "x" * 15)
    assert "shorter than 16 characters" in capsys.readouterr().out
    daemon._warn_if_exposed("0.0.0.0", "x" * 16)
    assert capsys.readouterr().out == ""
