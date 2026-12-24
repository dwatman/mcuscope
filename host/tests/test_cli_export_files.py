"""The files and streams `mcu` exports write: `-o` targets, newline translation, and what
a refused or dying export leaves behind (SPEC 4)."""

from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import sys

import httpx
import pytest

from mcuscope import cli
from mcuscope.cli_output import AtomicOut
from tests.support import UNREACHABLE, canned, paths, recorder, symlink_or_skip
from tests.test_cli import run_mcu

# -- C4 / C9: the session export output path -------------------------------------------


@pytest.mark.parametrize("name", ["run.db", "run.DB", "run.Db"])
def test_bundle_refuses_a_db_name_whatever_its_case(capsys, tmp_path, name) -> None:
    """On Windows run.DB and run.db are one file, so a case-sensitive guard is none."""
    rc = cli.main(["session", "export", "1", "--bundle", "-o", str(tmp_path / name),
                   *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "not a .db" in err, err
    assert not (tmp_path / name).exists()


EXPORTS = [
    ["session", "export", "1", "--bundle"],
    ["session", "export", "1"],
    ["log", "export"],
    ["plot", "export", "--names", "vbat"],
    ["can", "dump"],
]


def test_the_export_list_is_every_command_taking_the_option() -> None:
    """The --from list's twin is test_cli_export.py's WINDOWED."""
    from tests.test_cli_contract import command_of, commands_with

    derived = commands_with("-o")
    assert len(derived) >= 4, derived
    assert {command_of(argv) for argv in EXPORTS} == derived


@pytest.mark.parametrize("argv", EXPORTS)
def test_every_export_refuses_the_stdout_token(capsys, tmp_path, monkeypatch, argv) -> None:
    """`-o -` opened a file called "-" (and "-.zip" from the bundle branch), on all of them.

    One message, so the answer does not depend on which export was asked for, and it says
    where stdout actually is.
    """
    monkeypatch.chdir(tmp_path)
    rc = cli.main([*argv, "-o", "-", *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "error: -o - is not stdout; omit -o for stdout, or give a file path" in err, err
    assert list(tmp_path.iterdir()) == [], "and no file named - is left behind"


# -- C6 / C10: line endings, on the file and on stdout ----------------------------------


def _temp_beside(out, calls) -> list[object]:
    """The newline= of each open of `out`'s temp file (AtomicOut writes there, then moves it)."""
    return [nl for path, nl in calls
            if os.path.dirname(path) == str(out.parent)
            and os.path.basename(path).startswith(".mcu-")]


def _no_temp_left(directory) -> bool:
    return not [p.name for p in directory.iterdir() if p.name.endswith(".partial")]


def open_spy(monkeypatch) -> list[tuple[str, object]]:
    """Record (path, newline=) for every open, so the kwarg is asserted on Linux too."""
    calls: list[tuple[str, object]] = []
    real = builtins.open

    def spy(file, mode="r", *args, **kw):
        calls.append((str(file), kw.get("newline", "MISSING")))
        return real(file, mode, *args, **kw)

    monkeypatch.setattr(builtins, "open", spy)
    return calls


def test_the_streamed_export_file_is_opened_untranslated(monkeypatch, tmp_path,
                                                         capsys) -> None:
    """newline="" or the body stops reaching the file byte for byte on Windows."""
    recorder(monkeypatch, lines_export="a,b\nc,d\n")
    out = tmp_path / "run.csv"
    calls = open_spy(monkeypatch)
    rc = cli.main(["log", "export", "--csv", "-o", str(out), *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    assert _temp_beside(out, calls) == [""], calls


def test_the_paged_export_file_is_opened_lf_only(monkeypatch, tmp_path, capsys) -> None:
    """The sibling path writes its own rows, so it pins LF rather than no translation."""
    recorder(monkeypatch, lines={"lines": [{"id": 1, "ts": 0.0, "chan": "debug",
                                            "raw": "hi"}], "truncated": False})
    out = tmp_path / "run.txt"
    calls = open_spy(monkeypatch)
    rc = cli.main(["log", "export", "--limit", "5", "-o", str(out), *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    assert _temp_beside(out, calls) == ["\n"], calls


@pytest.mark.parametrize("argv", [
    ["log", "export", "--csv"],
    ["can", "dump", "--csv"],
    ["plot", "export", "--names", "vbat"],
])
def test_a_streamed_export_to_stdout_is_not_newline_translated(monkeypatch, argv) -> None:
    """`> run.csv` and `-o run.csv` must write the same bytes (CRLF on Windows, else LF).

    Driven through a TextIOWrapper that translates to CRLF: on Linux the platform default
    hides the defect, and this makes the arm that never pinned `newline=` fail anywhere.
    """
    recorder(monkeypatch, lines_export="a,b\nc,d\n", can_frames="ts,id\n1,100\n",
             plot_export="ts,name,value\n1,vbat,2\n")
    buf = io.BytesIO()
    wrapper = io.TextIOWrapper(buf, encoding="utf-8", newline="\r\n")
    monkeypatch.setattr(sys, "stdout", wrapper)
    rc = cli.main([*argv, *UNREACHABLE])
    wrapper.flush()
    assert rc == 0
    assert b"\r\n" not in buf.getvalue(), buf.getvalue()
    assert b"\n" in buf.getvalue()


# -- C7: a refusal from /lines/export reaches the user ---------------------------------


def test_a_400_from_the_export_endpoint_is_an_error_with_exit_1(monkeypatch,
                                                                capsys) -> None:
    """An unknown session is refused daemon-side; the CLI must not swallow the body."""
    recorder(monkeypatch, lines_export=(400, {"error": "no such session: nope"}))
    rc = cli.main(["log", "export", "--csv", "--session", "nope", *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "error: no such session: nope" in err, err


def dying_body(*chunks: bytes):
    """A response body that sends `chunks` and then loses the connection."""
    def gen():
        yield from chunks
        raise httpx.ReadError("peer died")
    return gen()


# -- B-4: a refused export leaves -o alone -------------------------------------------------


REFUSAL = (400, {"error": "bad regex"})


@pytest.mark.parametrize("argv", [
    ["log", "export", "--match", "("],
    ["log", "export", "--match", "(", "--limit", "5"],
    ["log", "export", "--match", "(", "--decode"],
    ["plot", "export", "--names", "nosuch"],
    ["can", "dump", "--csv"],
    ["session", "export", "run"],
])
def test_a_refused_export_keeps_the_file_and_the_link(monkeypatch, capsys, tmp_path,
                                                      argv) -> None:
    recorder(monkeypatch, lines_export=REFUSAL, lines=REFUSAL, plot_export=REFUSAL,
             can_frames=REFUSAL, sessions={"sessions": [{"id": 1, "name": "run"}]},
             **{"sessions_id:1_export": REFUSAL})
    target = tmp_path / "target.txt"
    target.write_text("data\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    symlink_or_skip(link, target)
    plain = tmp_path / "plain.txt"
    plain.write_text("keep\n", encoding="utf-8")
    for out in (link, plain):
        rc = cli.main([*argv, "-o", str(out), *UNREACHABLE])
        assert rc == 1, capsys.readouterr().err
    assert link.is_symlink(), "the refusal removed the link"
    assert target.read_text(encoding="utf-8") == "data\n", "the refusal truncated the target"
    assert plain.read_text(encoding="utf-8") == "keep\n"


def test_a_stream_dying_mid_export_leaves_no_file_and_keeps_a_link(monkeypatch, capsys,
                                                                   tmp_path) -> None:
    canned(monkeypatch, lambda request: httpx.Response(
        200, content=dying_body(b"a line\n")))
    target = tmp_path / "target.txt"
    target.write_text("data\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    symlink_or_skip(link, target)
    plain = tmp_path / "plain.txt"
    for out in (link, plain):
        rc = cli.main(["log", "export", "-o", str(out), *UNREACHABLE])
        assert rc == 3, capsys.readouterr().err
    assert link.is_symlink(), "a link is not the partial file"
    assert target.read_text(encoding="utf-8") == "data\n", "the target was replaced"
    assert not plain.exists(), "a short export reads exactly like a whole one"
    assert _no_temp_left(tmp_path)


def test_a_session_download_dying_mid_stream_keeps_a_link(monkeypatch, capsys,
                                                          tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"sessions": [{"id": 1, "name": "run"}]})
        return httpx.Response(200, content=dying_body(b"SQLite format 3"))

    canned(monkeypatch, handler)
    target = tmp_path / "target.db"
    target.write_bytes(b"old")
    link = tmp_path / "link.db"
    symlink_or_skip(link, target)
    plain = tmp_path / "plain.db"
    for out in (link, plain):
        rc = cli.main(["session", "export", "run", "-o", str(out), *UNREACHABLE])
        assert rc == 3, capsys.readouterr().err
    assert link.is_symlink() and target.read_bytes() == b"old"
    assert not plain.exists(), "a truncated .db reads like a whole one"
    assert _no_temp_left(tmp_path)


def test_an_empty_accepted_export_still_writes_an_empty_file(monkeypatch, capsys,
                                                            tmp_path) -> None:
    """Opening at the first chunk must not lose the file of a window with nothing in it."""
    recorder(monkeypatch, lines_export="", lines={"lines": [], "truncated": False})
    for extra in ([], ["--limit", "5"]):
        out = tmp_path / f"empty{len(extra)}.txt"
        rc = cli.main(["log", "export", *extra, "-o", str(out), *UNREACHABLE])
        assert rc == 0, capsys.readouterr().err
        assert out.read_bytes() == b""


# -- B-5: the in-band error is its own JSONL line -------------------------------------------


def test_a_mid_row_failure_leaves_every_stdout_line_parseable(monkeypatch, capsys) -> None:
    canned(monkeypatch, lambda request: httpx.Response(
        200, content=dying_body(b'{"id": 1}\n{"id": 2, "se')))
    rc = cli.main(["--json", "log", "export", *UNREACHABLE])
    out = capsys.readouterr().out
    assert rc == 3
    rows = [json.loads(line) for line in out.splitlines()]
    assert rows[0] == {"id": 1}
    assert rows[-1]["exit_code"] == 3 and len(rows) == 2, out


def test_a_body_without_a_final_newline_is_still_written_whole(monkeypatch, capsys) -> None:
    canned(monkeypatch, lambda request: httpx.Response(200, text="one\ntwo"))
    assert cli.main(["log", "export", *UNREACHABLE]) == 0
    assert capsys.readouterr().out == "one\ntwo"


# -- B-7: the paged export does not translate stdout ---------------------------------------


@pytest.mark.parametrize("extra", [["--limit", "1"], ["--decode"]])
def test_the_paged_export_to_stdout_is_not_newline_translated(monkeypatch, extra) -> None:
    row = {"id": 5, "ts": 0.0, "port": "a", "chan": "debug", "raw": "hi"}
    recorder(monkeypatch, lines={"lines": [row], "truncated": False})
    buf = io.BytesIO()
    wrapper = io.TextIOWrapper(buf, encoding="utf-8", newline="\r\n")
    monkeypatch.setattr(sys, "stdout", wrapper)
    rc = cli.main(["log", "export", *extra, *UNREACHABLE])
    wrapper.flush()
    assert rc == 0
    assert b"hi" in buf.getvalue() and b"\r\n" not in buf.getvalue(), buf.getvalue()


# -- FP-5: -o NAME beside a NAME/ directory writes NAME.zip -----------------------------


def test_bundle_beside_a_directory_of_the_same_name_writes_the_zip(monkeypatch, capsys,
                                                                    tmp_path) -> None:
    (tmp_path / "run-3").mkdir()
    seen = recorder(monkeypatch, sessions={"sessions": [{"id": 1, "name": "run-3"}]},
                    **{"sessions_id:1_bundle": "PK"})
    monkeypatch.chdir(tmp_path)
    rc = cli.main(["session", "export", "run-3", "--bundle", "-o", "run-3", *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    assert paths(seen) == ["/sessions", "/sessions/id:1/bundle"], paths(seen)
    assert (tmp_path / "run-3.zip").read_bytes() == b"PK"
    assert (tmp_path / "run-3").is_dir() and not list((tmp_path / "run-3").iterdir())


def test_a_bundle_target_ending_in_a_separator_is_refused_before_the_suffix(
    monkeypatch, capsys, tmp_path
) -> None:
    seen = recorder(monkeypatch)
    rc = cli.main(["session", "export", "1", "--bundle", "-o", str(tmp_path / "x") + os.sep,
                   *UNREACHABLE])
    assert rc == 1
    assert "is a directory" in capsys.readouterr().err
    assert seen == [] and list(tmp_path.iterdir()) == []


# -- FP-7: a failed export through a symlink leaves no partial bytes behind it -----------


def _dying(*chunks: bytes):
    def gen():
        yield from chunks
        raise httpx.ReadError("peer died")
    return gen()


@pytest.mark.parametrize("argv", [["log", "export", "--csv"], ["session", "export", "run"]])
def test_a_dead_stream_through_a_symlink_keeps_the_file_it_resolves_to(
    monkeypatch, capsys, tmp_path, argv
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"sessions": [{"id": 1, "name": "run"}]})
        return httpx.Response(200, content=_dying(b"id,ts\n1,2\n"))
    canned(monkeypatch, handler)
    target = tmp_path / "target.csv"
    target.write_text("yesterday's complete export\n", encoding="utf-8")
    hop = tmp_path / "hop.csv"
    symlink_or_skip(hop, target)
    link = tmp_path / "latest.csv"
    symlink_or_skip(link, hop)             # a chain resolves to the same regular file
    rc = cli.main([*argv, "-o", str(link), *UNREACHABLE])
    assert rc == 3, capsys.readouterr().err
    assert link.is_symlink() and hop.is_symlink(), "a link is not the partial file"
    assert target.read_text(encoding="utf-8") == "yesterday's complete export\n", \
        "the partial bytes replaced a whole export"
    assert _no_temp_left(tmp_path)


@pytest.mark.skipif(not os.path.exists("/dev/stdout"), reason="needs /dev/stdout")
def test_dev_stdout_goes_where_stdout_goes(tmp_path) -> None:
    """The realpath of one that is a pipe is "/proc/N/fd/pipe:[..]", which names no file."""
    code = ("from mcuscope.cli_output import AtomicOut\n"
            "out = AtomicOut('/dev/stdout', 'w'); out.fh.write('a,b\\n'); out.commit()\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)
    assert (r.returncode, r.stdout) == (0, b"a,b\n"), r.stderr
    log = tmp_path / "log.txt"
    log.write_bytes(b"earlier\n")
    with open(log, "ab") as fh:     # the shell's `>> log.txt`: the file is not replaced
        r = subprocess.run([sys.executable, "-c", code], stdout=fh, timeout=60)
    assert r.returncode == 0 and log.read_bytes() == b"earlier\na,b\n"


@pytest.mark.skipif(not os.path.exists("/dev/stdout"), reason="needs /dev/stdout")
@pytest.mark.parametrize("as_json", [False, True])
def test_an_export_to_dev_stdout_holds_only_the_export(stack, as_json) -> None:
    assert run_mcu(stack, "mark", "here").returncode == 0     # rows no later event adds to
    argv = ["log", "export", "--csv", "--chan", "marker"]
    plain = run_mcu(stack, *argv)
    assert plain.returncode == 0 and plain.stdout.startswith("time,id")
    flags = ["--json"] if as_json else []
    if as_json:
        argv = ["plot", "export", "--last-ms", "0"]
        plain = run_mcu(stack, *argv)
    r = run_mcu(stack, *flags, *argv, "-o", "/dev/stdout")
    assert (r.returncode, r.stdout) == (0, plain.stdout), r.stderr
    assert "wrote " in r.stderr


@pytest.mark.skipif(not os.path.exists("/dev/null") or os.name != "posix", reason="POSIX")
def test_a_symlink_to_a_device_is_written_in_place_and_both_kept(tmp_path) -> None:
    link = tmp_path / "link"
    link.symlink_to("/dev/null")
    out = AtomicOut(str(link), "w", newline="")
    out.fh.write("gone\n")
    out.commit()
    assert link.is_symlink() and os.path.realpath(link) == "/dev/null"
    assert _no_temp_left(tmp_path)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "gone")
    out = AtomicOut(str(dangling), "w", newline="")   # creates the file the link names
    out.fh.write("x")
    out.commit()
    assert dangling.is_symlink() and (tmp_path / "gone").read_text(encoding="utf-8") == "x"


OUT_COMMANDS = [["log", "export"], ["log", "export", "--decode"], ["can", "dump"],
                ["plot", "export"], ["session", "export", "run"]]


@pytest.mark.parametrize("argv", OUT_COMMANDS, ids=" ".join)
def test_an_out_path_that_names_no_file_is_refused_before_any_request(
        tmp_path, capsys, argv) -> None:
    """`-o DIR/` with no such directory wrote a file called DIR; `-o ''` is an unset variable."""
    missing = f"{tmp_path / 'nosuch'}/"
    for out, said in ((missing, "is a directory"), (str(tmp_path), "is a directory"),
                      ("", "-o is empty")):
        assert cli.main([*UNREACHABLE, *argv, "-o", out]) == 1, out
        assert said in capsys.readouterr().err, out
    assert list(tmp_path.iterdir()) == []
