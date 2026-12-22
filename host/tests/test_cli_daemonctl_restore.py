"""`mcu daemon restart` puts the attached ports back (cli_daemonctl.PortRestore)."""

from __future__ import annotations

import json
import subprocess

import httpx
import pytest

from mcuscope import cli, cli_daemonctl, daemon
from mcuscope.cli_client import Settings
from mcuscope.config import PortConfig
from tests.support import Stack, free_port, recorder
from tests.test_cli import run_mcu


def _settings(url: str) -> Settings:
    return Settings(url=url, json_out=False, port=None, token=None)


def _ports(url: str) -> dict[str, dict]:
    return {pt["alias"]: pt for pt in httpx.get(f"{url}/ports").json()["ports"]}


_KEPT = ("device", "serial_number", "baud", "eol", "identify", "held")


def test_every_kind_of_port_comes_back_as_it_was(stack: Stack) -> None:
    url = stack.base_url
    for body in (
        {"alias": "plain", "device": "sim://p", "baud": 9600, "eol": "crlf", "identify": False},
        {"alias": "sn", "serial_number": "NO-SUCH-SN"},
        {"alias": "lent", "device": "sim://l"},
    ):
        assert httpx.post(f"{url}/ports", json=body).status_code == 200
    httpx.post(f"{url}/ports/lent/disconnect")
    before = _ports(url)
    restore = cli_daemonctl.PortRestore(_settings(url))
    assert json.loads(restore.held_env())["aliases"] == ["lent"]
    for alias in ("plain", "sn", "lent"):       # a new daemon, whose config attached `board`
        httpx.delete(f"{url}/ports/{alias}")
    results = restore.run(_settings(url))
    assert {r["alias"]: r["result"] for r in results} == \
        {"board": "config", "plain": "attached", "sn": "attached", "lent": "released"}
    assert restore.ports == [] and not restore.failed
    after = _ports(url)
    for alias, pt in before.items():
        assert {k: after[alias][k] for k in _KEPT} == {k: pt[k] for k in _KEPT}, alias


def _canned_restore(monkeypatch, old: list[dict], new: list[dict] | None, post=None):
    listed = [{"ports": old}, {"ports": new}]
    seen = recorder(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/devices":
            return httpx.Response(200, json={"devices": _DEVICES})
        if request.method == "GET":
            return httpx.Response(200, json=listed.pop(0) if len(listed) > 1 else listed[0])
        return post or httpx.Response(200, json={"port": {}})

    from tests.support import canned
    canned(monkeypatch, handler)
    s = _settings("http://127.0.0.1:1")
    restore = cli_daemonctl.PortRestore(s)
    return restore, [cli_daemonctl.port_restore_line(r) for r in restore.run(s)], seen


_OLD = {"alias": "b", "device": "/dev/x", "serial_number": None, "baud": 9600, "eol": "lf",
        "held": False}


def test_a_config_entry_that_differs_wins_and_is_named(monkeypatch) -> None:
    _, lines, seen = _canned_restore(
        monkeypatch, [_OLD], [{**_OLD, "baud": 115200, "identify": True}])
    assert lines == ["b -> /dev/x: attached from the config, as /dev/x --baud 115200 "
                     "(was /dev/x --baud 9600)"]
    assert [r.method for r in seen] == ["GET", "GET", "GET"], "nothing is attached over the config"


def test_an_older_daemon_that_lists_no_identify_is_not_a_difference(monkeypatch) -> None:
    _, lines, _ = _canned_restore(monkeypatch, [_OLD], [{**_OLD, "identify": False}])
    assert lines == ["b -> /dev/x: attached from the config"]


_SN = {"device": "SN1", "serial_number": "SN1"}
_DEVICES = [{"device": "/dev/x", "by_id": "/dev/by-id/x", "serial_number": "SN1"},
            {"device": "/dev/p", "by_id": None, "serial_number": "0001"},
            {"device": "/dev/q", "by_id": None, "serial_number": "0001"}]


@pytest.mark.parametrize(("old", "new"), [
    ({}, {}),
    ({"device": "/dev/by-id/x"}, {}),
    (_SN, {"device": "/dev/y", "serial_number": "SN1"}),
    ({}, _SN),
    (_SN, {}),
])
def test_a_port_the_config_renamed_is_not_opened_twice(monkeypatch, old, new) -> None:
    """Attached under both names, two readers took each other's bytes."""
    restore, lines, seen = _canned_restore(
        monkeypatch, [{**_OLD, **old, "held": True}], [{**_OLD, **new, "alias": "c", "held": True}])
    assert len(lines) == 1 and lines[0].endswith(": the config attached it as c, still released")
    assert {r.method for r in seen} == {"GET"} and not restore.failed


def test_an_alias_the_config_moved_onto_the_device_is_a_rename_too(monkeypatch) -> None:
    c = {**_OLD, "alias": "c", "device": "/dev/y"}
    _, lines, seen = _canned_restore(monkeypatch, [c, _OLD], [{**c, "device": "/dev/x"}])
    assert lines[1] == "b -> /dev/x: the config attached it as c"
    assert {r.method for r in seen} == {"GET"}


@pytest.mark.parametrize(("old", "new"), [
    # Unplugged since; another board has the name it last had.
    ({**_SN, "resolved_device": "/dev/ttyUSB0"}, {"device": "/dev/ttyUSB0"}),
    # One serial number on both adapters.
    ({"device": "/dev/p"}, {"device": "/dev/q"}),
])
def test_another_boards_port_is_not_taken_for_a_rename(monkeypatch, old, new) -> None:
    _, lines, seen = _canned_restore(
        monkeypatch, [{**_OLD, **old}], [{**_OLD, **new, "alias": "c"}])
    assert lines[0].endswith(": attached again") and "attached by the new daemon" in lines[1]
    assert [r.method for r in seen].count("POST") == 1


def test_two_aliases_that_shared_a_device_both_come_back(monkeypatch) -> None:
    c = {**_OLD, "alias": "c"}
    _, lines, _ = _canned_restore(monkeypatch, [c, _OLD], [c])
    assert lines == ["c -> /dev/x: attached from the config", "b -> /dev/x: attached again"]


@pytest.mark.parametrize(("pc", "held"), [
    (PortConfig("lent", "/dev/elsewhere"), True),
    (PortConfig("new", "/dev/x"), True),
    (PortConfig("new", None, serial_number="SN1"), True),
    (PortConfig("live", "/dev/x"), False),
    (PortConfig("new", "/dev/p"), False),
])
def test_the_new_daemon_holds_what_was_released_and_nothing_else(monkeypatch, pc, held) -> None:
    recorder(monkeypatch, devices={"devices": _DEVICES}, ports={"ports": [
        {**_OLD, "alias": "lent", "held": True}, {**_OLD, "alias": "live"}]})
    monkeypatch.setenv("MCUSCOPED_HELD_PORTS",
                       cli_daemonctl.PortRestore(_settings("http://127.0.0.1:1")).held_env())
    assert (pc in daemon._held_ports()) is held


@pytest.mark.parametrize("raw", ["", "lent", "[1]", '{"names": 3}'])
def test_an_unreadable_held_list_holds_nothing(monkeypatch, raw) -> None:
    monkeypatch.setenv("MCUSCOPED_HELD_PORTS", raw)
    assert PortConfig("lent", "/dev/x") not in daemon._held_ports()


def test_a_port_the_new_daemon_refuses_is_named(monkeypatch, capsys) -> None:
    restore, lines, _ = _canned_restore(
        monkeypatch, [_OLD], [], httpx.Response(400, json={"error": "too many ports"}))
    assert restore.failed
    assert lines == ["b -> /dev/x: NOT attached again: too many ports"]
    restore.report_unfinished()
    assert "  mcu attach /dev/x --baud 9600 --alias b\n" in capsys.readouterr().err


def test_an_interrupted_restore_names_the_port_that_had_failed_too(monkeypatch, capsys) -> None:
    recorder(monkeypatch, ports={"ports": [_OLD, {**_OLD, "alias": "d", "device": "/dev/z"}]})
    restore = cli_daemonctl.PortRestore(_settings("http://127.0.0.1:1"))
    answers = [(400, {"error": "no"}, {})]

    def probe(self, *a, **kw):
        if not answers:
            raise KeyboardInterrupt
        return answers.pop()

    monkeypatch.setattr(cli_daemonctl.Client, "probe_status", probe)
    monkeypatch.setattr(cli_daemonctl, "_listed_ports", lambda s: [])
    with pytest.raises(KeyboardInterrupt):
        restore.run(_settings("http://127.0.0.1:1"))
    restore.report_unfinished()
    said = capsys.readouterr().err
    assert "--alias b\n" in said and "--alias d\n" in said


def test_a_start_that_fails_names_the_ports_it_lost(monkeypatch, capsys) -> None:
    recorder(monkeypatch, ports={"ports": [{**_OLD, "identify": False}]})
    monkeypatch.setattr(cli, "_stop_daemon", lambda s, restarting=False: None)

    def fail(*args, **kw):
        cli.die_daemon("mcuscoped exited with status 1")

    monkeypatch.setattr(cli, "_start_daemon", fail)
    assert cli.main(["--url", "http://127.0.0.1:1", "daemon", "restart"]) == 1
    assert "  mcu attach /dev/x --baud 9600 --no-identify --alias b\n" in capsys.readouterr().err


def test_an_interrupted_stop_names_the_ports(monkeypatch, capsys) -> None:
    recorder(monkeypatch, ports={"ports": [
        {**_OLD, "serial_number": "SN1", "eol": "crlf", "held": True}]})

    def interrupted(s, restarting=False):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_stop_daemon", interrupted)
    assert cli.main(["--url", "http://127.0.0.1:1", "daemon", "restart"]) == 1
    assert ("  mcu attach --serial SN1 --baud 9600 --eol crlf --alias b   (was released)\n"
            in capsys.readouterr().err)


def test_a_new_daemon_that_lists_nothing_is_not_attached_to_blind(monkeypatch, capsys) -> None:
    """Read as "no ports", every old port was posted over the config's own entry."""
    monkeypatch.setattr(cli_daemonctl.time, "sleep", lambda s: None)
    restore, lines, seen = _canned_restore(monkeypatch, [_OLD], None)
    assert restore.failed and lines == [
        "b -> /dev/x: NOT attached again: the new daemon did not list its ports"]
    assert {r.method for r in seen} == {"GET"}


def test_one_unanswered_listing_is_asked_again(monkeypatch) -> None:
    monkeypatch.setattr(cli_daemonctl.time, "sleep", lambda s: None)
    answers = [None, {"ports": [_OLD]}]
    monkeypatch.setattr(cli_daemonctl.Client, "probe",
                        lambda self, m, p: answers.pop(0) if p == "/ports" else None)
    assert cli_daemonctl.PortRestore(_settings("http://127.0.0.1:1")).ports == [_OLD]


def test_a_port_only_the_new_daemon_has_is_named(monkeypatch) -> None:
    """Detached by hand, say to flash it, a configured port is opened again by a restart."""
    _, lines, _ = _canned_restore(monkeypatch, [], [_OLD])
    assert lines == ["b -> /dev/x: attached by the new daemon; it was not attached before the "
                     "restart"]


@pytest.mark.parametrize("as_json", [False, True])
def test_a_real_restart_keeps_runtime_and_released_ports(tmp_path, as_json) -> None:
    """The whole path in processes: a port attached by hand, a configured one that was
    released, and one configured and left alone."""
    port, gone = free_port(), f"socket://127.0.0.1:{free_port()}"
    url = f"http://127.0.0.1:{port}"
    cfg = tmp_path / "c.toml"
    lent = f"socket://127.0.0.1:{free_port()}"
    entry = '[[ports]]\nalias = "{}"\ndevice = "{}"\n'
    cfg.write_text(f'[server]\nport = {port}\n[storage]\n'
                   f'db_path = "{(tmp_path / "c.db").as_posix()}"\n'
                   + entry.format("conf", gone) + entry.format("lent", lent),
                   encoding="utf-8", newline="\n")

    def mcu(*args: str) -> subprocess.CompletedProcess:
        r = run_mcu(None, *args, url=url, timeout=60)
        assert r.returncode == 0, r.stderr + r.stdout
        return r

    try:
        mcu("daemon", "start", "-c", str(cfg))
        mcu("attach", gone, "--alias", "hand", "--baud", "9600")
        mcu("release", "lent")
        flag = ["--json"] if as_json else []
        out = mcu(*flag, "daemon", "restart").stdout
        ports = _ports(url)
        assert set(ports) == {"conf", "lent", "hand"}
        assert ports["lent"]["held"] and not ports["conf"]["held"] and not ports["hand"]["held"]
        assert ports["hand"]["baud"] == 9600
        if as_json:
            assert {pt["alias"]: pt["result"] for pt in json.loads(out)["ports"]} == \
                {"conf": "config", "lent": "released", "hand": "attached"}
        else:
            assert f"  hand -> {gone}: attached again\n" in out
            assert "lent" in out and "still released ('mcu reconnect lent' opens it)" in out
        rows = [r["raw"] for r in httpx.get(
            f"{url}/lines", params={"chan": "sys", "port": "lent", "order": "asc"}).json()["lines"]]
        last = rows.index(next(r for r in reversed(rows) if "attached, still" in r))
        assert not any("failed" in r for r in rows[last:]), "the released port was not opened"
    finally:
        run_mcu(None, "daemon", "stop", url=url, timeout=60)


def test_a_released_port_renamed_in_the_config_is_not_opened(tmp_path) -> None:
    port, gone = free_port(), f"socket://127.0.0.1:{free_port()}"
    url, cfg = f"http://127.0.0.1:{port}", tmp_path / "c.toml"

    def configure(alias: str) -> None:
        cfg.write_text(f'[server]\nport = {port}\n[storage]\n'
                       f'db_path = "{(tmp_path / "c.db").as_posix()}"\n'
                       f'[[ports]]\nalias = "{alias}"\ndevice = "{gone}"\n',
                       encoding="utf-8", newline="\n")

    configure("old")
    try:
        assert run_mcu(None, "daemon", "start", "-c", str(cfg), url=url, timeout=60).returncode == 0
        run_mcu(None, "release", "old", url=url, timeout=60)
        configure("new")
        r = run_mcu(None, "daemon", "restart", url=url, timeout=60)
        assert r.returncode == 0, r.stderr
        assert f"  old -> {gone}: the config attached it as new, still released\n" in r.stdout
        ports = _ports(url)
        assert set(ports) == {"new"} and ports["new"]["held"]
    finally:
        run_mcu(None, "daemon", "stop", url=url, timeout=60)
