"""Saving the ports list keeps what the model does not carry (SPEC 3.3.1, REVIEW class 45):
unknown keys and comments inside a [[ports]] table survive a save of that port."""

from __future__ import annotations

import pytest
import tomlkit

from mcuscope import config as config_mod
from mcuscope.config import (
    PortConfig,
    load_config,
    save_ports,
    save_server,
    save_storage,
    save_update,
)
from tests.support import symlink_or_skip

SRC = """[server]
port = 8558

# the bench board
[[ports]]
alias = "board"   # main one
device = "/dev/ttyACM0"
# read by a newer version
future_port_key = 7
baud = 115200

[[ports]]
alias = "gone"
device = "/dev/ttyUSB9"

[[ports]]
alias = "other"
serial_number = "ABC"
baud = 9600
identify = false
"""


def _write(path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def test_a_round_trip_keeps_unknown_port_keys_and_comments(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, SRC)
    before = load_config(path).ports
    save_ports(path, before)
    text = path.read_text(encoding="utf-8")
    assert "future_port_key = 7" in text
    assert "# read by a newer version" in text and '"board"   # main one' in text
    assert "# the bench board" in text and "port = 8558" in text
    assert load_config(path).ports == before


def test_an_edit_keeps_the_table_while_removals_and_additions_apply(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, SRC)
    ports = {pc.alias: pc for pc in load_config(path).ports}
    ports["board"].baud = 9600
    ports["other"].device, ports["other"].serial_number = "/dev/ttyACM1", None
    ports["other"].identify = True
    new = PortConfig(alias="new", device="COM3", eol="crlf")
    save_ports(path, [ports["other"], ports["board"], new])
    data = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()["ports"]
    assert [t["alias"] for t in data] == ["other", "board", "new"]   # the list's order
    other, board, added = data
    assert board == {"alias": "board", "device": "/dev/ttyACM0", "future_port_key": 7,
                     "baud": 9600, "autoconnect": True}
    # A cleared field and a default the writer leaves implicit both lose their key.
    assert other == {"alias": "other", "device": "/dev/ttyACM1", "baud": 9600,
                     "autoconnect": True}
    assert added == {"alias": "new", "device": "COM3", "baud": 115200, "autoconnect": True,
                     "eol": "crlf"}


def test_a_duplicate_alias_keeps_the_table_the_loader_read(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, '[[ports]]\nalias = "b"\ndevice = "/dev/a"\nfirst = 1\n\n'
                 '[[ports]]\nalias = "b"\ndevice = "/dev/b"\nlast = 1\n')
    ports = load_config(path, warnings=[]).ports
    assert [pc.device for pc in ports] == ["/dev/b"]   # the loader keeps the last entry
    save_ports(path, ports)
    assert tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()["ports"] == [
        {"alias": "b", "device": "/dev/b", "last": 1, "baud": 115200, "autoconnect": True}
    ]


def test_an_empty_list_drops_the_key_and_a_non_table_shape_is_replaced(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, SRC)
    save_ports(path, [])
    assert "ports" not in tomlkit.parse(path.read_text(encoding="utf-8"))
    _write(path, "ports = 3\n")
    save_ports(path, [PortConfig(alias="a", device="/dev/x")])
    assert tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()["ports"] == [
        {"alias": "a", "device": "/dev/x", "baud": 115200, "autoconnect": True}
    ]


def test_an_inline_ports_array_keeps_its_unknown_keys(tmp_path) -> None:
    # The loader reads this form, so a save must not flatten it to the model.
    path = tmp_path / "config.toml"
    _write(path, 'ports = [{alias = "a", device = "/dev/x", future = 1}, '
                 '{alias = "b", device = "/dev/y", later = "k"}]\ntop = 2\n\n'
                 '[storage]\nretention_days = 3\n')
    before = load_config(path, warnings=[]).ports
    assert [p.alias for p in before] == ["a", "b"]    # positive control: the loader reads it
    save_ports(path, [before[1], PortConfig(alias="a", device="/dev/z"), PortConfig(alias="n")])
    doc = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
    assert [(p["alias"], p.get("future"), p.get("later")) for p in doc["ports"]] == [
        ("b", None, "k"), ("a", 1, None), ("n", None, None)
    ]
    assert doc["ports"][1]["device"] == "/dev/z"
    assert doc["top"] == 2 and doc["storage"] == {"retention_days": 3}   # not swallowed


# -- a config that is a link, and a write that fails -------------------------------------------


def test_a_save_writes_through_a_link(tmp_path) -> None:
    real = tmp_path / "dotfiles" / "mcuscope.toml"
    real.parent.mkdir()
    _write(real, "# mine\n[storage]\nretention_days = 30\n")
    link = tmp_path / "config.toml"
    symlink_or_skip(link, real)
    save_update(link, False)
    assert link.is_symlink()
    text = real.read_text(encoding="utf-8")
    assert "# mine" in text and "check = false" in text
    assert [p.name for p in real.parent.iterdir()] == ["mcuscope.toml"]


@pytest.mark.parametrize("step", ["write_new_file", "replace_atomic"])
def test_a_failed_save_leaves_no_temp_file(tmp_path, monkeypatch, step) -> None:
    path = tmp_path / "config.toml"
    _write(path, SRC)
    real = config_mod.write_new_file

    def full(tmp, *args, **kw):
        if step == "write_new_file":
            real(tmp, b"half", like=path)
        assert tmp.exists()   # positive control: there is something to clean up
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config_mod, step, full)
    with pytest.raises(OSError, match="No space left"):
        save_update(path, False)
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]
    assert path.read_text(encoding="utf-8") == SRC


# -- entries the loader skipped ----------------------------------------------------------------

SKIPPED = """[[ports]]
alias = "good"
device = "/dev/a"

# the bench supply, half finished
[[ports]]
alias = "my board"
device = "/dev/b"
baud = 921600

[[ports]]
alias = "fast"
device = "/dev/c"
autoconnect = "no"
"""


def _aliases(path) -> list[str]:
    doc = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
    return [t.get("alias") for t in doc.get("ports", [])]


def test_a_save_keeps_the_entries_the_loader_skipped(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, SKIPPED)
    ports = load_config(path, warnings=[]).ports
    assert [pc.alias for pc in ports] == ["good"]   # all a client can send back
    save_ports(path, [*ports, PortConfig(alias="new", device="/dev/n")])
    assert _aliases(path) == ["good", "new", "my board", "fast"]
    text = path.read_text(encoding="utf-8")
    assert SKIPPED[SKIPPED.index("# the bench supply"):] in text   # untouched, comment too
    save_ports(path, [])
    assert _aliases(path) == ["my board", "fast"]


def test_a_listed_alias_takes_over_the_entry_the_loader_skipped(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, SKIPPED)
    save_ports(path, [PortConfig(alias="fast", device="/dev/c")])
    assert _aliases(path) == ["fast", "my board"]
    assert [pc.alias for pc in load_config(path, warnings=[]).ports] == ["fast"]


def test_a_skipped_entry_does_not_stand_in_for_the_one_read(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, '[[ports]]\nalias = "b"\ndevice = "/dev/a"\nmine = 1\n\n'
                 '[[ports]]\nalias = "b"\ndevice = "/dev/b"\nbaud = 0\n')
    ports = load_config(path, warnings=[]).ports
    assert [pc.device for pc in ports] == ["/dev/a"]   # the later one is the skipped one
    save_ports(path, ports)
    data = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()["ports"]
    assert [(t["device"], t.get("mine")) for t in data] == [("/dev/a", 1), ("/dev/b", None)]


# -- comments stay above the section they head -------------------------------------------------

HEADED = """[server]
port = 8558

# ---- storage: the big SSD ----
[storage]
retention_days = 30

[[ports]]
alias = "a"
device = "/dev/a"

# [[ports]]
# alias = "spare"

# the b board
[[ports]]
alias = "b"
device = "/dev/b"

# ---- plots go to the lab PC ----
[plotjuggler]
enabled = false
"""


def _above(path, header: str, nth: int = 0) -> str:
    """The line before the nth `header`."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[[i for i, ln in enumerate(lines) if ln == header][nth] - 1]


def test_a_new_key_lands_above_the_next_sections_heading(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, HEADED)
    save_server(path, "127.0.0.1", 8558)
    save_storage(path, "x.db", 30)
    text = path.read_text(encoding="utf-8")
    assert text.startswith('[server]\nport = 8558\nhost = "127.0.0.1"\n\n# ---- storage')
    assert _above(path, "[storage]") == "# ---- storage: the big SSD ----"


@pytest.mark.parametrize("aliases", [[], ["a"], ["b"], ["b", "a"], ["a", "b", "n"], ["n"]])
def test_a_ports_save_keeps_every_comment_over_what_it_heads(tmp_path, aliases) -> None:
    path = tmp_path / "config.toml"
    _write(path, HEADED)
    save_ports(path, [PortConfig(alias=a, device=f"/dev/{a}") for a in aliases])
    text = path.read_text(encoding="utf-8")
    assert _aliases(path) == aliases
    for line in HEADED.splitlines():
        if line.startswith("#"):
            assert text.count(line) == 1, line
    assert _above(path, "[plotjuggler]") == "# ---- plots go to the lab PC ----"
    if "b" in aliases:
        assert _above(path, "[[ports]]", aliases.index("b")) == "# the b board"


def test_a_port_added_after_a_last_line_without_a_newline(tmp_path) -> None:
    path = tmp_path / "config.toml"
    _write(path, '[[ports]]\nalias = "a"\nautoconnect = true\nbaud = 9600\ndevice = "/dev/a"')
    save_ports(path, [*load_config(path).ports, PortConfig(alias="b", device="/dev/b")])
    assert [pc.alias for pc in load_config(path).ports] == ["a", "b"]
