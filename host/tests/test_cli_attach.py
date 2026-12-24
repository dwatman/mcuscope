"""`mcu attach` and `mcu detach`: what each posts, the refusals made before any request,
and the note a rebinding prints (SPEC 4)."""

from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import pytest

from mcuscope import cli
from mcuscope.serial_link import SerialPort
from tests.support import (
    UNREACHABLE,
    Stack,
    canned,
    dead_pid,
    record_params,
    record_requests,
    recorder,
    stack_client,
    started_store,
    symlink_or_skip,
    until,
)
from tests.test_cli import run_mcu_canned


def _ports_then_ok(listed):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=listed)
        return httpx.Response(200, json={"port": {"alias": "board", "connected": False}})

    return handler


@pytest.mark.parametrize("listed", [
    [{"alias": "board", "device": "/dev/ttyACM0"}],     # a list, not an object
    {"ports": 5},                                        # `ports` not a list
])
def test_a_malformed_ports_probe_still_attaches(monkeypatch, capsys, listed) -> None:
    rc, out, err = run_mcu_canned(monkeypatch, capsys, _ports_then_ok(listed),
                                  "attach", "/dev/ttyACM1", "--alias", "board")
    assert rc == 0, err
    assert "note:" not in err


def _attach(monkeypatch, capsys, before: dict, *args: str) -> str:
    rc, _, err = run_mcu_canned(monkeypatch, capsys,
                                _ports_then_ok({"ports": [{"alias": "board", **before}]}),
                                "attach", *args, "--alias", "board")
    assert rc == 0, err
    return err


_CONNECTED_BY_SERIAL = {"device": "/dev/ttyACM0", "serial_number": "0672FF3"}
_WAITING_FOR_SERIAL = {"device": "0672FF3", "serial_number": "0672FF3"}


def test_rebinding_a_serial_port_to_its_resolved_device_is_noted(monkeypatch, capsys) -> None:
    """The port stops following the serial although the device string is the same."""
    err = _attach(monkeypatch, capsys, _CONNECTED_BY_SERIAL, "/dev/ttyACM0")
    assert "note: board was attached to serial 0672FF3; it now names /dev/ttyACM0" in err


def test_an_unconnected_serial_port_is_named_as_a_serial(monkeypatch, capsys) -> None:
    err = _attach(monkeypatch, capsys, _WAITING_FOR_SERIAL, "--serial", "11AA22")
    assert "note: board was attached to serial 0672FF3; it now names serial 11AA22" in err


@pytest.mark.parametrize("before", [_CONNECTED_BY_SERIAL, _WAITING_FOR_SERIAL])
def test_reattaching_the_same_serial_is_quiet(monkeypatch, capsys, before) -> None:
    assert "note:" not in _attach(monkeypatch, capsys, before, "--serial", "0672FF3")


# -- improvement 10: attach by serial number -------------------------------------------


ATTACHED = {"port": {"alias": "b", "connected": False}}


def test_attach_by_serial_posts_the_serial_number_alone(monkeypatch, capsys) -> None:
    seen = recorder(monkeypatch, ports=ATTACHED)
    rc = cli.main(["attach", "--serial", "0672FF3", "--alias", "b", *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    body = json.loads(seen[-1].content)   # the POST; a GET /ports alias check precedes it
    assert body["serial_number"] == "0672FF3"
    assert "device" not in body, body


def test_attach_by_device_still_posts_the_device_alone(monkeypatch, capsys) -> None:
    seen = recorder(monkeypatch, ports=ATTACHED)
    rc = cli.main(["attach", "/dev/ttyACM0", *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    body = json.loads(seen[-1].content)
    assert body["device"] == "/dev/ttyACM0"
    assert "serial_number" not in body, body


def test_attach_refuses_a_device_and_a_serial_together(capsys) -> None:
    rc = cli.main(["attach", "/dev/ttyACM0", "--serial", "X", *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "--serial" in err and "both" in err, err


def test_attach_refuses_neither(capsys) -> None:
    rc = cli.main(["attach", *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "--serial" in err and "mcu devices" in err, err


# -- fix-diff F5: an alias derived from a serial number stays inside the grammar --------


def test_attach_derives_an_alias_inside_the_grammar_from_any_serial(monkeypatch,
                                                                    capsys) -> None:
    """A serial outside the alias grammar maps into it rather than refusing `alias`."""
    seen = recorder(monkeypatch, ports=ATTACHED)
    rc = cli.main(["attach", "--serial", "AB:CD", *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    assert json.loads(seen[-1].content)["alias"] == "AB-CD"


# -- FC-9: detach names the alias it refused ----------------------------------------------

def test_detach_says_it_refused_the_alias_rather_than_looked_it_up(monkeypatch, capsys) -> None:
    seen = record_params(monkeypatch,
                         lambda r: httpx.Response(400, json={"error": "no such port: a"}))
    rc = cli.main([*UNREACHABLE, "detach", "a/b"])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert seen == [], seen
    assert "invalid alias 'a/b'" in err
    assert "no such port" not in err, "the CLI claimed a lookup it never made"


def test_a_real_miss_still_reports_the_daemons_no_such_port(monkeypatch, capsys) -> None:
    """Positive control: the wording the refusal must not borrow does reach the user."""
    seen = record_params(monkeypatch,
                         lambda r: httpx.Response(400, json={"error": "no such port: ab"}))
    rc = cli.main([*UNREACHABLE, "detach", "ab"])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert seen, "the alias was refused before the request"
    assert "no such port: ab" in err


# -- B-17: a blank serial --------------------------------------------------------------------


@pytest.mark.parametrize("serial", ["", "   "])
def test_attach_refuses_a_blank_serial(capsys, serial) -> None:
    rc = cli.main(["attach", "--serial", serial, "--alias", "x", *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "--serial is blank" in err, err


def test_attach_strips_the_serial_it_posts(monkeypatch, capsys) -> None:
    seen = recorder(monkeypatch, ports={"port": {"alias": "b", "connected": False}})
    assert cli.main(["attach", "--serial", " 0672FF3 ", *UNREACHABLE]) == 0
    body = json.loads(seen[-1].content)   # the POST; a GET /ports alias check precedes it
    assert body["serial_number"] == "0672FF3" and body["alias"] == "0672FF3", body


def test_detach_quotes_the_alias_so_a_query_character_cannot_pick_another_port(
    monkeypatch, capsys,
) -> None:
    seen = record_requests(monkeypatch,
                           lambda r: httpx.Response(400, json={"error": "no such port"}))
    rc = cli.main(["detach", "board?x"])
    assert rc == 1
    assert [r.url.raw_path for r in seen] == [b"/ports/board%3Fx"]


def test_detach_refuses_a_slash_before_any_request(monkeypatch, capsys) -> None:
    """A 404 there would be read as a daemon too old for the route."""
    seen = record_requests(monkeypatch, lambda r: httpx.Response(404, json={"error": "Not Found"}))
    rc = cli.main(["detach", "a/b"])
    assert rc == 1 and seen == []
    assert "an alias cannot contain '/'" in capsys.readouterr().err


# -- what became of the open, and lending the port ---------------------------------------


def _opened(monkeypatch, capsys, port: dict, *args: str) -> tuple[int, str, str]:
    """`mcu attach` where POST answers "connecting" and the poll then lists `port`."""
    first = {"alias": "b", "connected": False, "disconnect_reason": "connecting"}
    polls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"port": first})
        if request.url.path == "/ports":
            polls.append(1)
            return httpx.Response(200, json={"ports": [] if len(polls) == 1 else [port]})
        return httpx.Response(200, json={})

    return run_mcu_canned(monkeypatch, capsys, handler, *args, "attach", "/dev/x", "--alias", "b")


def _failed(detail: str) -> dict:
    return {"alias": "b", "connected": False, "disconnect_reason": "open_failed",
            "disconnect_detail": detail}


def test_attach_waits_for_the_open_and_says_connected(monkeypatch, capsys) -> None:
    rc, out, _ = _opened(monkeypatch, capsys, {"alias": "b", "connected": True,
                                               "disconnect_reason": None})
    assert (rc, out) == (0, "attached b -> /dev/x (connected)\n")


@pytest.mark.parametrize("detail, hint", [
    ("[Errno 13] could not open port /dev/x: [Errno 13] Permission denied: '/dev/x'", "dialout"),
    # pyserial's Windows text; the quoted message is translated, the code is not.
    ("could not open port 'COM7': PermissionError(13, 'Zugriff verweigert', None, 5)",
     "another program has the port open"),
    ("[Errno 16] could not open port /dev/x: [Errno 16] Device or resource busy: '/dev/x'",
     "another program has the port open"),
    ("[Errno 16] /dev/x is already open in this MCUscope, under another alias",
     "detach one of the two"),
    ("[Errno 5] could not open port", None),
])
def test_a_failed_open_is_named_with_its_usual_cause(monkeypatch, capsys, detail, hint) -> None:
    rc, out, _ = _opened(monkeypatch, capsys, _failed(detail))
    assert rc == 0, "attaching before the board is there is supported"
    head, *rest = out.splitlines()
    assert head == f"attached b -> /dev/x, not open: {detail}; MCUscope keeps retrying"
    assert (hint in rest[0]) if hint else rest == []


def test_json_attach_carries_the_result_of_the_open(monkeypatch, capsys) -> None:
    rc, out, _ = _opened(monkeypatch, capsys, _failed("[Errno 5] x"), "--json")
    body = json.loads(out)
    assert rc == 0 and body["saved"] is False
    assert body["port"]["disconnect_detail"] == "[Errno 5] x"


def test_an_open_that_takes_longer_is_not_reported_as_failed(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "OPEN_WAIT_S", 0.1)
    rc, out, _ = _opened(monkeypatch, capsys, {"alias": "b", "connected": False,
                                               "disconnect_reason": "connecting"})
    assert (rc, out) == (0, "attached b -> /dev/x (still opening; see 'mcu status')\n")


def test_a_missing_device_is_named_by_attach_and_status(stack: Stack, tmp_path, capsys) -> None:
    url, missing = ["--url", stack.base_url], str(tmp_path / "nope")
    assert cli.main(["attach", missing, "--alias", "gone", *url]) == 0
    out = capsys.readouterr().out
    assert f"attached gone -> {missing}, not open: " in out and "nope" in out.split("open: ")[1]


def test_status_shows_the_open_error_beside_its_reason() -> None:
    assert cli._port_state(_failed("[Errno 13] no\nway")) == \
        "disconnected (open_failed: [Errno 13] no\\x0away)", "one row stays one line"
    assert cli._port_state({**_failed("x"), "disconnect_reason": "no_device"}) == \
        "disconnected (no_device)"


def _port(stack: Stack, alias: str = "board") -> dict:
    ports = httpx.get(f"{stack.base_url}/ports").json()["ports"]
    return next(pt for pt in ports if pt["alias"] == alias)


def test_release_and_reconnect_round_trip(stack: Stack, capsys) -> None:
    url = ["--url", stack.base_url]
    assert cli.main(["release", "board", *url]) == 0
    assert "released board (sim://board is free); 'mcu reconnect board'" in capsys.readouterr().out
    held = _port(stack)
    assert (held["held"], held["disconnect_reason"], held["disconnect_detail"]) == \
        (True, "manual", None)
    assert cli.main(["reconnect", "board", *url]) == 0
    assert capsys.readouterr().out == "reconnected board -> sim://board (connected)\n"
    assert _port(stack)["connected"]
    for cmd in ("release", "reconnect"):
        assert cli.main([cmd, "nope", *url]) == 1
        assert "no such port: nope" in capsys.readouterr().err
        assert cli.main([cmd, "a/b", *url]) == 1
        assert "cannot contain '/'" in capsys.readouterr().err


def test_a_port_attached_held_is_never_opened(stack: Stack, monkeypatch) -> None:
    opened: list[str] = []
    real = stack.sim.open
    monkeypatch.setattr(stack.app.state.ports, "_open_link_fn",
                        lambda dev, baud: opened.append(dev) or real(dev, baud))
    r = httpx.post(f"{stack.base_url}/ports",
                   json={"alias": "lent", "device": "sim://lent", "held": True})
    assert r.json()["port"]["held"] and r.json()["port"]["disconnect_reason"] == "manual"
    time.sleep(0.3)
    assert opened == []
    httpx.post(f"{stack.base_url}/ports/lent/reconnect")
    deadline = time.monotonic() + 5
    while not _port(stack, "lent")["connected"] and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _port(stack, "lent")["connected"] and opened == ["sim://lent"]


# -- --no-identify and --save --------------------------------------------------------------


def _saved(stack: Stack) -> list[dict]:
    return httpx.get(f"{stack.base_url}/config").json()["ports"]


def test_save_keeps_the_port_and_leaves_the_others(stack: Stack, capsys) -> None:
    url = ["--url", stack.base_url]
    with open(stack.config_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write('# mine\n[[ports]]\nalias = "a"\ndevice = "sim://a"\nautoconnect = false\n'
                 'note = "kept"\n\n[[ports]]\nalias = "z"\nserial_number = "SN1"\n')
    assert cli.main(["attach", "sim://b", "--alias", "b", *url]) == 0
    assert "not saved: gone when the daemon stops (--save keeps it)" in capsys.readouterr().err
    assert cli.main(["attach", "sim://b", "--alias", "b", "--baud", "9600", "--eol", "crlf",
                     "--no-identify", "--save", *url]) == 0
    out, err = capsys.readouterr()
    assert "saved: the daemon attaches it at every start" in out and "not saved" not in err
    assert [pt["alias"] for pt in _saved(stack)] == ["a", "z", "b"]
    assert _saved(stack)[2] == {
        "alias": "b", "device": "sim://b", "serial_number": None, "baud": 9600, "eol": "crlf",
        "autoconnect": True, "identify": False}
    assert _port(stack, "b")["identify"] is False
    text = open(stack.config_path, encoding="utf-8").read()
    assert "# mine" in text and 'note = "kept"' in text and "SN1" in text

    # The same again needs no note; other settings under a saved alias say what comes back.
    same = ["attach", "sim://b", "--alias", "b", "--eol", "crlf", "--no-identify", *url]
    assert cli.main([*same, "--baud", "9600"]) == 0
    assert "not saved" not in capsys.readouterr().err
    assert cli.main(same) == 0
    assert "the config still has b as sim://b @9600" in capsys.readouterr().err
    # And --save under a saved alias replaces that entry in its place.
    assert cli.main(["attach", "sim://a2", "--alias", "a", "--save", *url]) == 0
    assert [(pt["alias"], pt["device"], pt["autoconnect"]) for pt in _saved(stack)] == \
        [("a", "sim://a2", True), ("z", None, True), ("b", "sim://b", True)]


def test_save_under_a_new_alias_stops_the_old_one_attaching(monkeypatch, capsys) -> None:
    """At start the daemon attaches the first of two names for a device and refuses the other, so
    a renamed port came back under its old name after "attaches it at every start"."""
    def entry(alias: str, auto: bool = True, **named: str) -> dict:
        return {"alias": alias, "device": None, "serial_number": None, "baud": 9600,
                "eol": "lf", "autoconnect": auto, "identify": True, **named}

    by_id = "/dev/serial/by-id/usb-x"
    saved = [entry("old", device="/dev/x"), entry("link", device=by_id),
             entry("sn", serial_number="SN1"), entry("off", False, device="/dev/x"),
             entry("z", device="/dev/y"), entry("s", device="socket://h:1")]
    puts: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PUT":
            puts.append(json.loads(request.content)["ports"])
            return httpx.Response(200, json={"ok": True})
        if path == "/config":
            return httpx.Response(200, json={"revision": "r", "ports": saved})
        if path == "/devices":
            return httpx.Response(200, json={"devices": [
                {"device": "/dev/x", "by_id": by_id, "serial_number": "SN1"},
                {"device": "/dev/y", "by_id": None, "serial_number": None}]})
        return httpx.Response(200, json={"port": {"alias": "b", "connected": True}, "ports": []})

    rc, out, err = run_mcu_canned(monkeypatch, capsys, handler,
                                  "attach", "/dev/x", "--alias", "b", "--save")
    assert rc == 0 and "saved: the daemon attaches it at every start" in out
    assert {pt["alias"]: pt["autoconnect"] for pt in puts[0]} == {
        "old": False, "link": False, "sn": False, "off": False, "z": True, "s": True, "b": True}
    assert [ln for ln in err.splitlines() if "is saved for the same device" in ln] == [
        f"note: {a} is saved for the same device; the daemon no longer attaches it at start"
        for a in ("old", "link", "sn")]
    # Two connections to one URL are allowed, so neither is turned off.
    rc, _, err = run_mcu_canned(monkeypatch, capsys, handler,
                                "attach", "socket://h:1", "--alias", "b", "--save")
    assert rc == 0 and all(pt["autoconnect"] for pt in puts[1] if pt["alias"] in ("s", "old"))
    assert "same device" not in err


@pytest.mark.skipif(os.name == "nt", reason="a port has no links on Windows")
@pytest.mark.parametrize(("where", "stopped"), [("here", ["old"]), ("tunnel", []), ("url", [])])
def test_save_finds_the_old_entry_by_any_link_of_the_device(
    monkeypatch, capsys, tmp_path, where, stopped,
) -> None:
    """/devices lists one link; a by-path or udev one is resolved here, if the daemon is here."""
    tty, other, link = tmp_path / "ttyACM0", tmp_path / "ttyACM1", tmp_path / "by-path"
    tty.touch()
    other.touch()
    symlink_or_skip(link, tty)
    pid = dead_pid() if where == "tunnel" else os.getpid()
    saved = [{"alias": a, "device": str(d), "serial_number": None, "baud": 9600, "eol": "lf",
              "autoconnect": True, "identify": True} for a, d in (("old", link), ("z", other))]
    puts: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(json.loads(request.content)["ports"])
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={
            "/status": {"pid": pid}, "/config": {"revision": "r", "ports": saved},
            "/devices": {"devices": [{"device": str(tty), "by_id": None, "serial_number": None}]},
        }.get(request.url.path, {"port": {"alias": "b", "connected": True}, "ports": []}))

    canned(monkeypatch, handler)
    url = "http://bench.invalid:1" if where == "url" else UNREACHABLE[1]
    assert cli.main(["attach", str(tty), "--alias", "b", "--save", "--url", url]) == 0
    assert [pt["alias"] for pt in puts[0] if not pt["autoconnect"]] == stopped, \
        capsys.readouterr().err


def test_com_names_are_the_same_device_however_they_are_spelled() -> None:
    keys = {cli._device_key({"device": d}, []) for d in ("COM12", "com12", "\\\\.\\COM12")}
    assert keys == {"COM12"}
    assert cli._device_key({"device": "/dev/com1"}, []) == "/dev/com1"


def test_release_names_the_other_alias_it_released(monkeypatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"port": {"alias": "a", "device": "/dev/x"},
                                         "also_released": ["b"]})
    rc, out, _ = run_mcu_canned(monkeypatch, capsys, handler, "release", "a")
    assert rc == 0 and out.endswith("also released, as another name of the same device: b\n")


def _save_against(monkeypatch, capsys, puts: list[httpx.Response]) -> tuple[int, str, list]:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            seen.append(json.loads(request.content))
            return puts.pop(0)
        if request.url.path == "/config":
            return httpx.Response(200, json={"revision": f"r{len(seen)}", "ports": []})
        return httpx.Response(200, json={"port": {"alias": "b", "connected": True}, "ports": []})

    rc, out, err = run_mcu_canned(monkeypatch, capsys, handler, "attach", "/dev/x",
                                  "--alias", "b", "--save")
    return rc, out + err, seen


def test_save_reads_again_when_the_config_changed_under_it(monkeypatch, capsys) -> None:
    rc, text, seen = _save_against(monkeypatch, capsys, [
        httpx.Response(409, json={"error": "changed"}), httpx.Response(200, json={"ok": True})])
    assert rc == 0, text
    assert [body["revision"] for body in seen] == ["r0", "r1"]


def test_a_failed_save_says_the_port_is_attached(monkeypatch, capsys) -> None:
    rc, text, _ = _save_against(monkeypatch, capsys, [
        httpx.Response(500, json={"error": "config save failed: disk"})])
    assert rc == 1
    assert "attached b, but not saved to the config: config save failed: disk" in text


# -- a command that nothing answers ---------------------------------------------------------


@pytest.mark.parametrize("facts, says", [
    ({}, "within 50 ms; raise --timeout"),
    ({"rx_lines": 0, "rx_bytes": 0, "ever_answered": False},
     "the port sent nothing meanwhile; raise"),
    ({"rx_lines": 0, "rx_bytes": 1, "ever_answered": True},
     "it sent 1 byte with no line ending (wrong baud rate?); raise"),
    ({"rx_lines": 12, "rx_bytes": 99, "ever_answered": False},
     "but has not answered as a monitor since the daemon started; for a plain console use "
     "'mcu send'; raise"),
    ({"rx_lines": 1, "rx_bytes": 9, "ever_answered": True}, "it sent 1 other line; raise"),
])
def test_a_cmd_timeout_says_what_the_port_did(monkeypatch, capsys, facts, says) -> None:
    recorder(monkeypatch, cmd={"status": "timeout", "seq": 1, "line_id": None, **facts})
    assert cli.main(["cmd", "ping", "--timeout", "50", *UNREACHABLE]) == 2
    err = capsys.readouterr().err
    assert says in err, err


def test_the_daemon_counts_what_a_silent_command_got(tmp_path) -> None:
    async def scenario() -> None:
        store = await started_store(tmp_path / "c.db")
        port = SerialPort(store, asyncio.get_running_loop(), "b", "sim://x", identify=False)
        port._write_bytes = lambda data: time.time()
        port._consumer_task = asyncio.create_task(port._consume())
        try:
            quiet = await port.send_command("ping", 50)
            assert (quiet["rx_lines"], quiet["rx_bytes"], quiet["ever_answered"]) == (0, 0, False)
            asyncio.get_running_loop().call_later(
                0.02, port._on_bytes, time.time(), b"hello\nlogin: ")
            chatty = await port.send_command("ping", 100)
            assert (chatty["rx_lines"], chatty["rx_bytes"], chatty["ever_answered"]) == \
                (1, 13, False)
            port._on_bytes(time.time(), b"\n<1 OK monitor 1 x\n")   # late, but an answer
            await until(lambda: port.answered)
            assert (await port.send_command("ping", 50))["ever_answered"] is True
        finally:
            await port.stop()
            await store.stop()

    asyncio.run(scenario())


def test_ever_answered_follows_the_board_not_the_alias(stack: Stack) -> None:
    """Carried over a re-attach of the same device; a retarget names another board."""
    ports = stack.app.state.ports
    with stack_client(stack) as c:
        assert c.post("/cmd", json={"cmd": "ping"}).json()["status"] == "ok"
        for body, answered in (({"baud": 9600}, True), ({"device": "sim://other"}, False)):
            c.post("/ports", json={"alias": "board", "device": "sim://board",
                                   "identify": False, **body})
            assert ports.get("board").answered is answered, body


def test_a_failed_save_still_says_the_alias_moved(monkeypatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/config":
            return httpx.Response(500, json={"error": "broken"})
        return httpx.Response(200, json={
            "ports": [{"alias": "b", "device": "/dev/old"}],
            "port": {"alias": "b", "connected": True}})

    rc, _, err = run_mcu_canned(monkeypatch, capsys, handler, "attach", "/dev/x",
                                "--alias", "b", "--save")
    assert rc == 1 and "not saved to the config: broken" in err
    assert "note: b was attached to /dev/old; it now names /dev/x" in err
