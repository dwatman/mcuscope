"""`mcu session delete` and `mcu session export`: which session a name or id picks, and
what a miss downloads (SPEC 4)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from mcuscope import cli
from tests.support import UNREACHABLE, Stack, make_sessions, paths, recorder, stack_client
from tests.test_cli import run_mcu_canned

# -- B-9 / B-10: the session export target and path ----------------------------------------


def test_session_export_goes_by_id_whatever_the_name(monkeypatch, capsys, tmp_path) -> None:
    seen = recorder(monkeypatch, sessions={"sessions": [{"id": 7, "name": "run?x=1#3/b"}]},
                    **{"sessions_id:7_export": "SQLite"})
    rc = cli.main(["session", "export", "run?x=1#3/b", "-o", str(tmp_path / "s.db"),
                   *UNREACHABLE])
    assert rc == 0, capsys.readouterr().err
    # As id:7, since a bare 7 could also be another session's name.
    assert paths(seen) == ["/sessions", "/sessions/id:7/export"], paths(seen)
    assert seen[0].url.params["name"] == "run?x=1#3/b"


@pytest.mark.parametrize("bundle", [[], ["--bundle"]], ids=["db", "bundle"])
def test_a_session_whose_id_is_another_ones_name_can_be_exported(
    stack: Stack, tmp_path, bundle
) -> None:
    """Captures from 0.5.0 and earlier hold all-digit names. The daemon refuses the bare
    number as ambiguous, so the id the CLI resolved has to go out as `id:N`."""
    from tests.support import on_loop
    from tests.test_cli import run_mcu

    make_sessions(stack, 2)
    store = stack.app.state.store

    async def rename() -> list[int]:
        ids = sorted(s["id"] for s in store.list_sessions(limit=10))[-2:]
        store._conn.execute("UPDATE sessions SET name = ? WHERE id = ?", (str(ids[0]), ids[1]))
        store._conn.commit()
        return ids

    ids = on_loop(stack, rename())
    out = tmp_path / ("s.zip" if bundle else "s.db")
    r = run_mcu(stack, "session", "export", f"id:{ids[0]}", *bundle, "-o", str(out))
    assert r.returncode == 0, r.stderr
    assert out.stat().st_size > 0
    r = run_mcu(stack, "session", "export", "s0", *bundle, "-o", str(out))   # by its own name
    assert r.returncode == 0, r.stderr
    r = run_mcu(stack, "session", "export", str(ids[0]), "-o", str(tmp_path / "no.db"))
    assert r.returncode == 1 and "ambiguous" in r.stderr and f"id:{ids[0]}" in r.stderr


def test_session_export_of_no_such_session_downloads_nothing(monkeypatch, capsys,
                                                             tmp_path) -> None:
    seen = recorder(monkeypatch, sessions={"sessions": []})
    out = tmp_path / "s.db"
    rc = cli.main(["session", "export", "nope", "-o", str(out), *UNREACHABLE])
    assert rc == 1
    assert "no such session: nope" in capsys.readouterr().err
    assert paths(seen) == ["/sessions"] and not out.exists()


@pytest.mark.parametrize("bundle", [[], ["--bundle"]])
@pytest.mark.parametrize("form", ["slash", "existing"])
def test_session_export_refuses_a_directory_target(capsys, tmp_path, bundle, form) -> None:
    """`existing` is the final path: with --bundle, `-o adir` means `adir.zip`."""
    target = tmp_path / "adir"
    if form == "existing":
        (tmp_path / ("adir.zip" if bundle else "adir")).mkdir()
        arg = str(target)
    else:
        arg = str(target) + "/"
    rc = cli.main(["session", "export", "1", *bundle, "-o", arg, *UNREACHABLE])
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "is a directory" in err, err
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_cli_session_delete_resolves_a_name_past_the_default_page(stack: Stack) -> None:
    from tests.test_cli import run_mcu

    make_sessions(stack, 55)
    r = run_mcu(stack, "session", "delete", "s0")
    assert r.returncode == 0, r.stderr
    assert "s0" in r.stdout
    with stack_client(stack) as c:
        assert c.get("/sessions", params={"name": "s0"}).json()["sessions"] == []


def test_cli_session_delete_keeps_its_error_text_for_a_missing_name(stack: Stack) -> None:
    from tests.test_cli import run_mcu

    r = run_mcu(stack, "session", "delete", "no-such-session")
    assert r.returncode == 1
    assert "no such session: no-such-session" in r.stderr


# -- one bench, two people: whose session a start or a stop ends ----------------------------


def _live_sessions(stack: Stack) -> dict:
    with stack_client(stack) as c:
        return c.get("/sessions").json()


def test_a_start_names_the_session_it_ended(stack: Stack, capsys) -> None:
    url = ["--url", stack.base_url]
    assert cli.main(["session", "start", "agent-run", *url]) == 0
    first = capsys.readouterr()
    assert "note:" not in first.err, "ending the daemon's automatic session is not news"
    ended = _live_sessions(stack)["active"]["id"]
    assert cli.main(["session", "start", "human-run", *url]) == 0
    assert f"note: this ended the running session {ended} (agent-run)" in capsys.readouterr().err


def test_a_json_start_carries_the_closed_session(stack: Stack, capsys) -> None:
    url = ["--url", stack.base_url]
    closed = []
    for name in ("one", "two"):
        assert cli.main(["--json", "session", "start", name, *url]) == 0
        body = json.loads(capsys.readouterr().out)
        assert body["session"]["name"] == name
        closed.append(body["closed"])
        started = body["session"]["id"]
    assert closed == [None, {"id": started - 1, "name": "one"}], "no stale open-ended row"


def test_a_named_stop_leaves_someone_elses_session_running(stack: Stack, capsys) -> None:
    url = ["--url", stack.base_url]
    for name in ("agent-run", "human-run"):
        assert cli.main(["session", "start", name, *url]) == 0
    capsys.readouterr()
    assert cli.main(["session", "stop", "agent-run", *url]) == 1
    err = capsys.readouterr().err
    assert "session agent-run is not running" in err and "human-run" in err, err
    active = _live_sessions(stack)["active"]
    assert active["name"] == "human-run"
    assert cli.main(["session", "stop", str(active["id"]), *url]) == 0, "an id names it too"
    assert _live_sessions(stack)["active"]["auto"]
    assert cli.main(["session", "stop", "human-run", *url]) == 1
    assert "no named session is running" in capsys.readouterr().err


def test_a_named_stop_of_no_such_session(monkeypatch, capsys) -> None:
    seen = recorder(monkeypatch, sessions={"sessions": [], "active": None})
    assert cli.main(["--json", "session", "stop", "nope", *UNREACHABLE]) == 1
    assert json.loads(capsys.readouterr().out)["kind"] == "no_such_session"
    assert paths(seen) == ["/sessions"], "nothing was stopped"


def test_a_named_stop_beaten_by_another_start_stops_nothing(stack: Stack, monkeypatch,
                                                            capsys) -> None:
    url = ["--url", stack.base_url]
    assert cli.main(["session", "start", "mine", *url]) == 0
    check = cli._running_or_exit

    def check_then_lose_the_race(client, ref):
        found = check(client, ref)
        client.post("/sessions", {"name": "theirs"})
        return found

    monkeypatch.setattr(cli, "_running_or_exit", check_then_lose_the_race)
    capsys.readouterr()
    assert cli.main(["session", "stop", "mine", *url]) == 1
    err = capsys.readouterr().err
    assert "is not running" in err and "(theirs) is, and was left running" in err, err
    assert _live_sessions(stack)["active"]["name"] == "theirs"


def test_every_ended_session_is_named_to_exactly_one_of_two_racing_starts(stack: Stack) -> None:
    """Read before the start, a session begun in between was closed with nobody told."""
    names = [f"race-{i}" for i in range(12)]

    def start(name: str) -> dict:
        with stack_client(stack) as c:
            return c.post("/sessions", json={"name": name}).json()

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(start, names))
    last = _live_sessions(stack)["active"]
    told = sorted(a["closed"]["name"] for a in answers if a["closed"])
    assert told == sorted(set(names) - {last["name"]})
    assert all(set(a["closed"]) == {"id", "name"} for a in answers if a["closed"])


def test_a_stop_by_id_with_only_the_automatic_session_open(stack: Stack) -> None:
    with stack_client(stack) as c:
        r = c.post("/sessions/stop", json={"id": 999})
        assert (r.status_code, r.json()["error"]) == (400, "no session is running")
        assert c.post("/sessions/stop", json={"id": 0}).status_code == 422


def test_session_list_marks_a_trimmed_session(monkeypatch, capsys) -> None:
    def row(name: str, trimmed: bool) -> dict:
        return {"id": 1, "name": name, "note": "n", "started_ts": 1.0, "ended_ts": 2.0,
                "start_id": 1, "end_id": 9, "auto": False, "lines": 5, "trimmed": trimmed}

    recorder(monkeypatch, sessions={"sessions": [row("cut", True), row("whole", False)]})
    rc = cli.main(["session", "list", *UNREACHABLE])
    out = capsys.readouterr().out
    assert rc == 0
    cut, whole = out.splitlines()
    assert cut.endswith("5 lines (trimmed)  n") and whole.endswith("5 lines  n"), out


def _sessions_daemon(stored: int):
    def handler(request: httpx.Request) -> httpx.Response:
        n = min(int(request.url.params["limit"]), 1000, stored)
        return httpx.Response(200, json={"active": None, "sessions": [
            {"id": stored - i, "name": f"s{i}", "note": "", "auto": False, "started_ts": 1.0,
             "ended_ts": 2.0, "lines": 1} for i in range(n)]})
    return handler


@pytest.mark.parametrize(("stored", "limit", "listed", "cut"), [
    (3, 3, 3, False), (4, 3, 3, True), (3, 0, 0, False), (1500, 5000, 1000, True),
])
def test_a_cut_session_list_says_so(monkeypatch, capsys, stored, limit, listed, cut) -> None:
    args = ("session", "list", "--limit", str(limit))
    rc, out, err = run_mcu_canned(monkeypatch, capsys, _sessions_daemon(stored), *args)
    assert rc == 0 and ("sessions listed" in err) is cut, err
    assert len(out.splitlines()) == (listed or 1)
    rc, out, _ = run_mcu_canned(monkeypatch, capsys, _sessions_daemon(stored), "--json", *args)
    body = json.loads(out)
    assert (len(body["sessions"]), body["truncated"]) == (listed, cut)


# -- text a session, a device or the server names cannot add a row --------------------------

FORGED = "fake\n9     prod-run\r\x85\u2028x"
_SESS = {"id": 3, "name": FORGED, "note": FORGED, "auto": 0, "started_ts": 1.0, "ended_ts": 2.0,
         "start_id": 1, "end_id": 2, "lines": 9}
_PORT = {"alias": "a", "device": FORGED, "resolved_device": None, "description": FORGED,
         "baud": 115200, "connected": True, "target": FORGED, "lines_rx": 0, "lines_tx": 0}
_STATUS = {"version": "1", "uptime_s": 1, "db_path": "x.db", "ports": [_PORT],
           "session": {**_SESS, "ended_ts": None}}


@pytest.mark.parametrize("argv, answers, rows", [
    (["session", "list"], {"sessions": {"sessions": [_SESS]}}, 1),
    (["session", "start", "x"], {"sessions": {"session": _SESS, "closed": _SESS}}, 2),
    (["session", "stop"], {"sessions_stop": {"session": _SESS}}, 1),
    (["session", "delete", "3"],
     {"sessions": {"sessions": [_SESS]}, "sessions_3": {"lines_deleted": 0}}, 1),
    (["ports"], {"ports": {"ports": [_PORT]}}, 1),
    (["devices"], {"devices": {"devices": [
        {"device": "/dev/x", "description": FORGED, "serial_number": FORGED}]}}, 2),
    (["status"], {"status": _STATUS}, 4),
    (["status"], {"status": {**_STATUS, "db_path": FORGED, "ports": []}}, 4),
    (["reconnect", "a"], {"ports": {"ports": [_PORT]}, "ports_a_reconnect": {"port": _PORT}}, 1),
    (["attach", "--serial", FORGED, "--alias", "a"], {"ports": {"ports": [_PORT],
                                                                "port": _PORT}}, 3),
    (["cmd", "x"], {"cmd": {"status": "ok", "data": FORGED}}, 1),
])
def test_a_name_with_line_breaks_stays_on_its_row(monkeypatch, capsys, argv, answers,
                                                  rows) -> None:
    recorder(monkeypatch, **answers)
    rc = cli.main([*argv, *UNREACHABLE])
    got = capsys.readouterr()
    text = got.out + got.err
    assert rc == 0, text
    assert len(text.splitlines()) == rows, text
    assert "\\x0a9     prod-run\\x0d\\x85\\u2028x" in text


# -- a number that is not one is the server's fault, not a crash ----------------------------

_FRAME = {"ts": 1.0, "can_id": 1, "ext": 0, "rtr": 0, "dlc": 0, "data_hex": "", "bus": 1,
          "port": "a", "id": 1}
_ID = {"can_id": 1, "ext": 0, "rtr": 0, "dlc": 0, "data_hex": "", "bus": 1, "port": "a",
       "count": 1, "period_ms": 5, "last_ts": 1.0}
_CHANNEL = {"name": "t", "sid": 0, "last_ts": 1.0, "last_value": 1, "count": 1}


@pytest.mark.parametrize("argv, path, body, field", [
    (["session", "list"], "sessions", {"sessions": [_SESS]}, "started_ts"),
    (["can", "dump"], "can_frames", {"frames": [_FRAME]}, "ts"),
    (["can", "dump"], "can_frames", {"frames": [_FRAME]}, "can_id"),
    (["can", "ids"], "can_ids", {"ids": [_ID, {**_ID, "can_id": 2}]}, "can_id"),
    (["ports"], "ports", {"ports": [{**_PORT, "rx_idle_s": 1}]}, "rx_idle_s"),
    (["ports"], "ports", {"ports": [
        {**_PORT, "write_failures": 1, "write_failing_since": 1.0}]}, "write_failing_since"),
    (["plot", "channels", "--active", "1e12"], "plot_channels", {"channels": [_CHANNEL]},
     "last_ts"),
    (["can", "ids"], "can_ids", {"ids": [_ID], "now": 2.0}, "period_ms"),
    (["can", "ids"], "can_ids", {"ids": [_ID], "now": 2.0}, "last_ts"),
    (["plot", "channels"], "plot_channels", {"channels": [_CHANNEL], "now": 2.0}, "last_ts"),
])
@pytest.mark.parametrize("bad", ["x", [1]])
def test_a_field_that_is_not_a_number_is_an_unexpected_response(
    monkeypatch, capsys, argv, path, body, field, bad,
) -> None:
    key = next(k for k, v in body.items() if isinstance(v, list))
    extra = {"status": {"now": 2.0, "ports": []}}
    recorder(monkeypatch, **extra, **{path: body})
    assert cli.main([*argv, *UNREACHABLE]) == 0, capsys.readouterr().err
    rows = [{**body[key][0], field: bad}, *body[key][1:]]
    recorder(monkeypatch, **extra, **{path: {**body, key: rows}})
    assert cli.main([*argv, *UNREACHABLE]) == 1
    assert f"unexpected response from daemon: '{field}' is not a number" \
        in capsys.readouterr().err
