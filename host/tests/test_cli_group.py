"""What holds for every `mcu` command at once: repeated options, hints, help (cli_group)."""

from __future__ import annotations

import json
import re
import subprocess

import pytest
import typer

from mcuscope import cli, cli_group
from tests.support import CHILD_TEXT, UNREACHABLE, child_env, recorder
from tests.test_cli import MCU


def _commands():
    """Every visible (path, command) of the built tree, groups included."""
    todo = [("", typer.main.get_command(cli.app))]
    while todo:
        path, cmd = todo.pop()
        yield path, cmd
        todo += [(f"{path} {name}".strip(), sub)
                 for name, sub in getattr(cmd, "commands", {}).items() if not sub.hidden]


# -- item 6: an option given twice --------------------------------------------------------


REPEATABLE = {
    ("lines", "--chan"), ("tail", "--chan"), ("log export", "--chan"),
    ("lines", "--names"), ("tail", "--names"), ("log export", "--names"),
    ("lines", "--deadband"), ("tail", "--deadband"), ("log export", "--deadband"),
    ("plot export", "--names"), ("plot export", "--deadband"),
    ("assert", "--expect"), ("assert", "--forbid"), ("can dump", "--id"),
}


def _value_options():
    for path, cmd in _commands():
        for prm in cmd.params:
            if prm.param_type_name == "option" and not prm.is_flag:
                yield path, max(prm.opts, key=len), prm


def test_the_repeatable_options_are_the_ones_spec_4_names() -> None:
    assert {(path, opt) for path, opt, prm in _value_options() if prm.multiple} == REPEATABLE


# A value each option would take on its own, so the repeat is the only thing wrong.
VALUES = {"--from": "10:00", "--to": "11:00", "--eol": "lf", "--order": "asc",
          "--url": "http://127.0.0.1:1"}


@pytest.mark.parametrize(("path", "opt"), sorted(
    (path, opt) for path, opt, prm in _value_options() if not prm.multiple))
def test_every_single_value_option_refuses_a_repeat(monkeypatch, capsys, path, opt) -> None:
    seen = recorder(monkeypatch)
    pair = [opt, VALUES.get(opt, "1")]
    rc = cli.main([*path.split(), *pair, *pair])
    err = capsys.readouterr().err
    assert rc == 1 and opt in err and "more than once" in err, err
    assert not seen, "refused before any request"


@pytest.mark.parametrize("argv", [
    ["-p", "a", "lines", "--port", "b"],            # hoisted from both sides of the command
    ["lines", "-n", "5", "--limit", "6"],           # two spellings of one option
])
def test_a_repeat_across_spellings_is_refused(monkeypatch, capsys, argv) -> None:
    seen = recorder(monkeypatch)
    assert cli.main([*argv, *UNREACHABLE]) == 1
    assert "more than once" in capsys.readouterr().err and not seen


def test_a_repeat_is_one_json_error_object(monkeypatch, capsys) -> None:
    recorder(monkeypatch)
    rc = cli.main(["--json", "wait", "--match", "a", "--match", "b", *UNREACHABLE])
    obj = json.loads(capsys.readouterr().out)
    assert rc == 1 and obj["kind"] == "usage" and "--match" in obj["error"], obj


def test_a_repeated_flag_is_harmless(monkeypatch, capsys) -> None:
    recorder(monkeypatch, lines={"lines": [], "truncated": False})
    assert cli.main(["--json", "lines", "--decode", "--decode", "--json", *UNREACHABLE]) == 0


def test_an_options_value_that_looks_like_the_option_is_not_a_repeat(monkeypatch, capsys) -> None:
    seen = recorder(monkeypatch, lines={"lines": [], "truncated": False})
    assert cli.main(["lines", "--match", "--match", *UNREACHABLE]) == 0, capsys.readouterr().err
    assert seen[0].url.params["match"] == "--match"


@pytest.mark.parametrize(("argv", "path"), [
    (["lines"], "/lines"), (["tail"], "/lines"), (["log", "export"], "/lines/export"),
    (["log", "export", "-n", "5"], "/lines"),
])
def test_repeated_chan_reaches_the_daemon_as_both(monkeypatch, capsys, argv, path) -> None:
    seen = recorder(monkeypatch, lines={"lines": [], "truncated": False}, lines_export="")
    assert cli.main([*argv, "--chan", "debug", "--chan", "sys", *UNREACHABLE]) == 0
    sent = [r for r in seen if r.url.path == path]
    assert sent[0].url.params.get_list("chan") == ["debug", "sys"]


def test_repeated_names_and_deadbands_are_one_list(monkeypatch, capsys) -> None:
    seen = recorder(monkeypatch, plot_export="ts,tick_ms,sid,name,value\n")
    assert cli.main(["plot", "export", "--names", "a", "--names", "b,c", "--decode", "--changes",
                     "--deadband", "a=1", "--deadband", "b=2", *UNREACHABLE]) == 0
    assert seen[0].url.params["names"] == "a,b,c"
    assert seen[0].url.params["deadband"] == "a=1,b=2"


def test_repeated_names_all_render(monkeypatch, capsys) -> None:
    rows = [{"id": 1, "ts": 1.0, "port": "b", "chan": "event", "raw": "!p 5 x=1 y=2 z=3"}]
    recorder(monkeypatch, lines={"lines": rows, "truncated": False})
    assert cli.main(["lines", "--names", "x", "--names", "z", *UNREACHABLE]) == 0
    out = capsys.readouterr().out
    assert "x=1 z=3" in out and "y=" not in out, out


# -- item 27: hints and the help page -----------------------------------------------------


@pytest.mark.parametrize("name", sorted(cli_group.COMMAND_HINTS))
def test_a_guessed_command_is_answered_with_the_one_to_use(capsys, name) -> None:
    assert cli.main([name, "x"]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert f"No such command '{name}'. Use {cli_group.COMMAND_HINTS[name]}." in err, err


def test_hints_name_no_real_command_and_point_only_at_real_ones() -> None:
    paths = {path for path, _ in _commands()}
    assert not paths & set(cli_group.COMMAND_HINTS)
    for hint in [*cli_group.COMMAND_HINTS.values(), *cli_group.OPTION_HINTS.values()]:
        for words in re.findall(r"'mcu ([a-z]+(?: [a-z]+)?)", hint):
            assert words in paths or words.split()[0] in paths, hint


@pytest.mark.parametrize("opt", sorted(o for c, o in cli_group.OPTION_HINTS if c == "tail"))
def test_tail_points_at_what_has_the_option(capsys, opt) -> None:
    assert cli.main(["tail", opt, "5"]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert f"No such option: {opt}; {cli_group.OPTION_HINTS[('tail', opt)]}" in err, err


def test_an_ordinary_typo_keeps_clicks_own_suggestion(capsys) -> None:
    assert cli.main(["statsu"]) == 1
    assert "Did you mean 'status'" in capsys.readouterr().err


def test_every_visible_command_has_a_panel() -> None:
    root = typer.main.get_command(cli.app)
    visible = [n for n, c in root.commands.items() if not c.hidden]
    assert visible == [n for names in cli_group.PANELS.values() for n in names]


def test_every_parameter_has_help() -> None:
    bare = [(path, prm.name) for path, cmd in _commands() for prm in cmd.params if not prm.help]
    assert not bare


@pytest.mark.parametrize("path", sorted(path for path, _ in _commands()))
def test_help_carries_no_internal_notes(monkeypatch, capsys, path) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    assert cli.main([*path.split(), "--help"]) == 0
    # typer forces colour on GitHub Actions, and a style change can fall inside a word.
    out = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert "--help" in out
    for word in ("SPEC", "<bool>", "BOOLEAN", "/lines/export", "used to"):
        assert word not in out, f"{word!r} in:\n{out}"


# -- item 24: -n --------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["lines"], ["log", "export"]])
def test_n_is_limit_on_lines_and_log_export(monkeypatch, capsys, argv) -> None:
    seen = recorder(monkeypatch, lines={"lines": [], "truncated": False})
    assert cli.main([*argv, "-n", "5", *UNREACHABLE]) == 0
    assert [r.url.params["limit"] for r in seen if r.url.path == "/lines"] == ["5"]


@pytest.mark.parametrize(("argv", "noted"), [
    (["tail", "-n", "1"], False), (["--json", "tail", "-n", "1"], True),
    (["lines", "-n", "1"], True),
])
def test_only_a_json_tail_notes_the_cut(monkeypatch, capsys, argv, noted) -> None:
    rows = [{"id": 9, "ts": 1.0, "port": "b", "chan": "debug", "raw": "hi"}]
    recorder(monkeypatch, lines={"lines": rows, "truncated": True})
    assert cli.main([*argv, *UNREACHABLE]) == 0
    assert ("results truncated" in capsys.readouterr().err) is noted


# -- item 4: --decode with a --match that finds nothing -------------------------------------


@pytest.mark.parametrize("argv", [["lines"], ["tail"], ["log", "export"],
                                  ["log", "export", "-n", "5"]])
@pytest.mark.parametrize("decode", [["--decode"], ["--changes"], ["--names", "state"]])
def test_an_empty_decoded_match_says_what_match_reads(monkeypatch, capsys, argv, decode) -> None:
    recorder(monkeypatch, lines={"lines": [], "truncated": False})
    assert cli.main([*argv, *decode, "--match", "state=RUN", *UNREACHABLE]) == 0
    assert "note: no line matched 'state=RUN'" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["lines", "--match", "x"], ["lines", "--decode"],
    ["lines", "--decode", "--match", "x", "-n", "0"],
])
def test_the_match_note_needs_both_and_a_real_query(monkeypatch, capsys, argv) -> None:
    recorder(monkeypatch, lines={"lines": [], "truncated": False})
    assert cli.main([*argv, *UNREACHABLE]) == 0
    assert "no line matched" not in capsys.readouterr().err


def test_a_match_that_found_rows_gets_no_note(monkeypatch, capsys) -> None:
    """--names then hides the row, but the pattern did its job."""
    rows = [{"id": 1, "ts": 1.0, "port": "b", "chan": "event", "raw": "!p 5 x=1"}]
    recorder(monkeypatch, lines={"lines": rows, "truncated": False})
    assert cli.main(["log", "export", "--match", "x=", "--names", "y", *UNREACHABLE]) == 0
    assert "no line matched" not in capsys.readouterr().err


# -- item 28: data bytes with spaces --------------------------------------------------------


@pytest.mark.parametrize(("argv", "sent"), [
    (["can", "tx", "123", "01", "02"], "can tx 123 0102"),
    (["can", "tx", "123", "0102", "ff", "--ext"], "can tx 123 0102ff x"),
    (["can", "tx", "123"], "can tx 123 -"),
    (["can", "tx", "123", "-"], "can tx 123 -"),
    (["can", "tx", "123", ""], "can tx 123 -"),
    (["i2c", "wr", "50", "00", "01", "02"], "i2c wr 50 000102"),
    (["i2c", "wr", "50", "000102"], "i2c wr 50 000102"),
    (["spi", "xfer", "imu", "9F", "0000"], "spi xfer imu 9F0000"),
])
def test_data_bytes_are_joined(monkeypatch, capsys, argv, sent) -> None:
    seen = recorder(monkeypatch, cmd={"status": "ok", "data": ""})
    assert cli.main([*argv, *UNREACHABLE]) == 0, capsys.readouterr().err
    assert json.loads(seen[0].content)["cmd"] == sent


@pytest.mark.parametrize("data", [["1", "2"], ["0102", "3"], ["0x01"], ["zz"], ["01", "-"]])
@pytest.mark.parametrize("head", [["can", "tx", "123"], ["i2c", "wr", "50"],
                                  ["spi", "xfer", "imu"]])
def test_data_that_is_not_whole_bytes_is_refused(monkeypatch, capsys, head, data) -> None:
    seen = recorder(monkeypatch)
    assert cli.main([*head, *data, *UNREACHABLE]) == 1
    assert "not whole hex bytes" in " ".join(capsys.readouterr().err.split())
    assert not seen


@pytest.mark.parametrize("argv", [["lines"], ["tail"], ["log", "export", "-n", "5"],
                                  ["log", "export"]])
def test_an_empty_chan_is_no_filter(monkeypatch, capsys, argv) -> None:
    """`--chan "$CHAN"` with the variable unset."""
    seen = recorder(monkeypatch, lines={"lines": [], "truncated": False}, lines_export="")
    assert cli.main([*argv, "--chan", "", *UNREACHABLE]) == 0
    assert not [r for r in seen if "chan" in r.url.params]


# -- shell completion parses a half-typed line, so nothing above may refuse one -------------


@pytest.mark.parametrize("words", ["mcu grep ", "mcu lines --match a --match b --"])
def test_completion_prints_no_refusal(words) -> None:
    r = subprocess.run(MCU, capture_output=True, **CHILD_TEXT, timeout=60, env=child_env(
        _MCU_COMPLETE="complete_bash", COMP_WORDS=words, COMP_CWORD=str(words.count(" "))))
    assert r.returncode == 0 and r.stderr == "", r.stderr
    assert r.stdout.strip(), "it still offers something"
