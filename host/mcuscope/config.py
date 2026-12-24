"""Daemon configuration (SPEC 3.3): dataclasses, TOML loading, and write-back.

Paths come from `dirs.user_dir` (platformdirs, or the MCUSCOPE_*_DIR override) so the
same code resolves sensible locations on Linux (`~/.config`, `~/.local/share`) and
Windows (`%APPDATA%`). Both directions use tomlkit
(stdlib `tomllib` is 3.11+); the write-back API (SPEC 3.3.1) needs it anyway so comments,
ordering, and unknown keys in a hand-edited file survive UI edits. Saves are read-modify-write
with an atomic replace.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import logging
import os
import re
import stat
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

import tomlkit
from tomlkit.items import AoT, Table, Whitespace

from . import pjstream
from . import protocol as p
from .dirs import make_private_dirs, retry_sharing, user_dir

log = logging.getLogger(__name__)


class ConfigError(Exception):
    """config.toml exists but could not be parsed or has an invalid value."""


class ConfigConflict(Exception):
    """A save named a revision the file no longer has (SPEC 3.3.1). Not a ConfigError:
    the server answers it 409, not 500."""


CONFLICT_MESSAGE = "config file changed since it was read; reload it and try again"

# Where the loader's warnings go: None logs them, a list collects them (load_config).
_warn_sink: ContextVar[list[str] | None] = ContextVar("config_warn_sink", default=None)


def _warn(fmt: str, *args: object) -> None:
    msg = fmt % args if args else fmt
    sink = _warn_sink.get()
    if sink is None:
        log.warning("%s", msg)
    else:
        sink.append(msg)


def config_revision(data: bytes | None) -> str:
    """The revision of a config file's bytes: hex sha256, or "" for a file that is absent."""
    return "" if data is None else hashlib.sha256(data).hexdigest()


# Port aliases must be usable as filter values and path segments, and must never be
# empty (alias "" collides with the daemon-level port="" convention, SPEC 3.5). The
# same pattern is enforced on the HTTP attach body in server.py.
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")


def check_host(host: str) -> str:
    """`host` stripped, or ValueError. The one bind-host check: the loader, `--host` and
    PUT /config/server. An empty host makes uvicorn bind every interface."""
    host = host.strip()
    if not host or any(c.isspace() or not c.isprintable() for c in host):
        raise ValueError(f"must be a host name or address, not {host!r}")
    try:
        host.encode("idna")   # what getaddrinfo does first; it raises on "a..b"
    except UnicodeError:
        raise ValueError(f"must be a host name or address, not {host!r}") from None
    return host


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"})


def exposure_warning(host: str, token: str | None) -> str | None:
    """What to warn about when binding `host` with `token` (SPEC 3.1), None for nothing.

    Shared by the daemon and `mcu daemon start`, which discards the daemon's stdout.
    """
    if host in LOOPBACK_HOSTS:
        return None
    if token is None:
        return (
            f"WARNING: binding {host} exposes the UNAUTHENTICATED mcuscope API to the network. "
            "Anyone who can reach this address can read captured data and drive the target. "
            "Set MCUSCOPED_TOKEN (or --token) to require an access token from network "
            "clients; the same-origin guard blocks browsers but not direct clients. "
            "Config editing over the API is disabled for network clients until a "
            "token is set."
        )
    if len(token) < 16:
        return ("WARNING: the access token is shorter than 16 characters; use a longer "
                "random token for network exposure.")
    return None


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8558
    # Optional shared-secret for clients connecting from non-loopback addresses.
    # Runtime-only (SPEC 3.1): set via --token or MCUSCOPED_TOKEN, never loaded from
    # the config file, so the UI-writable config surface cannot touch authentication.
    # Loopback clients are always exempt; when unset, non-loopback binds serve
    # unauthenticated (warned loudly).
    token: str | None = None


@dataclass
class StorageConfig:
    db_path: str = ""            # empty means <user_data_dir>/capture.db
    # Ten days rather than a week so two successive weekends are always covered: work
    # paused on a Friday is still there when it resumes the Monday after next.
    retention_days: int = 10
    # Never expire the lines belonging to the newest N ended sessions, however old they get,
    # so a quiet fortnight cannot cost the only recorded run. The running session is not
    # protected: a daemon left running is one session and ages out like anything else.
    # 0 disables the floor (pure age-based retention).
    min_sessions: int = 5
    # Open a session automatically for each daemon run, so "the newest N ended sessions"
    # means "the newest N finished runs" without anyone having to remember to name one.
    # The normal way to use MCUscope - daemon up, agent issuing commands - names no
    # sessions at all, which would leave the floor above protecting nothing.
    auto_session: bool = True
    # Cap on live capture content, in bytes. 0 (the default) means no cap: the capture is
    # bounded by retention_days, plus up to min_sessions ended runs of any age. When set,
    # the oldest lines are trimmed to stay under it.
    max_db_bytes: int = 0


@dataclass
class UpdateConfig:
    # Ask PyPI, at most once a day, whether a newer release exists, and show it in the web
    # UI (SPEC 3.6). On by default: an out-of-date debug tool is a real cost and the check
    # is one cached request a day. It is one key to turn off; MCUSCOPE_UPDATE_CHECK=0|1
    # overrides this key either way and needs no config file at all.
    check: bool = True


@dataclass
class PlotJugglerConfig:
    # Mirror decoded plot points to PlotJuggler over UDP (SPEC 3.7). Off by default:
    # it sends capture data at an address, so only the owner turns it on.
    enabled: bool = False
    dest: str = pjstream.DEFAULT_DEST


def device_names(device: str | None) -> set[str]:
    r"""`device` in forms that compare equal for one port: on POSIX with its link's target (a
    by-id path), on Windows `COM7`, `com7` and `\\.\COM7` as one, without touching the port."""
    if not device:
        return set()
    if os.name == "nt":
        return {device.upper().removeprefix("\\\\.\\")}
    return {device, os.path.realpath(device)}


@dataclass(frozen=True)
class HeldPorts:
    """The ports `mcu daemon restart` found released, which the new daemon attaches unopened."""

    aliases: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()     # their devices, and "serial SN"
    open: frozenset[str] = frozenset()      # aliases that shared one of those and were capturing

    def __contains__(self, pc: PortConfig) -> bool:
        if pc.alias in self.aliases:
            return True
        if not self.names or pc.alias in self.open:
            return False
        names = {f"serial {pc.serial_number}"} if pc.serial_number else device_names(pc.device)
        return not self.names.isdisjoint(names)


@dataclass
class PortConfig:
    alias: str
    device: str | None = None
    serial_number: str | None = None
    baud: int = 115200
    autoconnect: bool = True
    identify: bool = True   # ping once on connect to learn the monitor's name (SPEC 3.2)
    eol: str = p.DEFAULT_EOL   # line ending appended to outgoing lines: none | lf | crlf


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    update: UpdateConfig = field(default_factory=UpdateConfig)
    plotjuggler: PlotJugglerConfig = field(default_factory=PlotJugglerConfig)
    ports: list[PortConfig] = field(default_factory=list)
    # The directory a relative storage.db_path resolves against: the config file's, set by
    # read_config (SPEC 3.3). Empty, for a Config not read from a file, means the CWD.
    base_dir: str = ""


def default_config_path() -> Path:
    """Location of config.toml (SPEC 3.3), cross-platform via dirs.user_dir."""
    return Path(user_dir("config")) / "config.toml"


def resolve_db_path(config: Config) -> str:
    """The capture database's absolute path: the user-data-dir default, or db_path with `~`
    expanded and a relative one taken from the config file's directory, so a restart from
    another directory opens the same capture. `:memory:` is SQLite's in-memory capture."""
    raw = config.storage.db_path.strip()
    if raw == ":memory:":
        return raw
    if raw:
        return os.path.abspath(os.path.join(config.base_dir, os.path.expanduser(raw)))
    return os.path.abspath(Path(user_dir("data")) / "capture.db")


def config_dir(path: str | os.PathLike[str]) -> str:
    """The directory of config file `path`, absolute: Config.base_dir for that file."""
    return os.path.dirname(os.path.abspath(path))


def load_config(
    path: str | os.PathLike[str] | None = None, *, warnings: list[str] | None = None
) -> Config:
    """Load config from `path` (or the platformdirs default). Missing file is OK.

    Every key is optional; an absent file yields defaults with no ports. With `warnings`,
    the loader's warnings are appended there instead of logged.
    """
    return read_config(path, warnings=warnings)[0]


def read_config(
    path: str | os.PathLike[str] | None = None, *, warnings: list[str] | None = None
) -> tuple[Config, str]:
    """`load_config` plus the revision of the bytes it parsed (one read, so they agree)."""
    cfg_path = Path(path) if path is not None else default_config_path()
    _warn_sink.set(warnings)   # read by _warn in every loader helper below
    try:
        raw = _read_bytes(cfg_path)
        if raw is None:
            return Config(), ""
        # utf-8-sig, not utf-8: a byte-order mark makes the parser fail on the first
        # character ("Empty key at line 1 col 0"), naming neither the cause nor the fix.
        # Rare on Linux, but on Windows it is what the ordinary tools produce - PowerShell's
        # `Out-File -Encoding utf8` always writes one - so hand-editing the config the
        # obvious way there left the daemon refusing to start over an invisible character.
        # unwrap(): plain dict/str/int/bool, so the isinstance checks below see builtins.
        data = tomlkit.parse(raw.decode("utf-8-sig")).unwrap()
        cfg = _from_dict(data)
        cfg.base_dir = config_dir(cfg_path)
        return cfg, config_revision(raw)
    except tomlkit.exceptions.TOMLKitError as exc:
        raise ConfigError(f"{cfg_path}: invalid TOML: {exc}") from exc
    except OSError as exc:
        # Unreadable or a directory: a startup failure naming the file, like every other
        # config problem, not a traceback.
        # _read_doc on the write path already converts the same way.
        raise ConfigError(f"{cfg_path}: cannot read: {exc}") from exc
    except (TypeError, ValueError, AttributeError) as exc:
        raise ConfigError(f"{cfg_path}: invalid value: {exc}") from exc


def _read_bytes(path: Path) -> bytes | None:
    """The file's bytes, None when there is no file. Not `path.exists()` first: that raises,
    or from Python 3.14 answers False, for a directory this user may not search."""
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _as_bool(table: dict, key: str, default: bool, where: str, strict: bool = True) -> bool:
    """Read a boolean key, refusing to coerce a non-bool.

    TOML has real booleans, so anything else here is a hand-edited mistake - and plain
    bool() turns the most likely one, `check = "false"`, into True: the opposite of what
    was written, silently. A wrong type fails the load naming the key, as SPEC 3.3 says
    and as _as_int and _as_str already did; SPEC 3.6 makes the same call for `update.check`
    in particular, where resolving a typo towards phoning home is the wrong way to be wrong.
    `strict=False` warns and keeps the default for a per-item value inside a loop, so one
    bad entry is not charged to every port (class 16).
    """
    value = table.get(key, default)
    if isinstance(value, bool):
        return value
    if not strict:
        _warn("config: [%s] %s must be true or false, not %r; using %r",
                    where, key, value, default)
        return default
    # ValueError, not ConfigError: load_config's wrapper names the file.
    raise ValueError(f"[{where}] {key} must be true or false, not {value!r}")


def _as_choice(table: dict, key: str, default: str, where: str, choices) -> str:
    """Read a string key restricted to a closed set, warning and defaulting otherwise.

    The wrong *value* is the likely mistake for a small vocabulary (`eol = "CRLF"`,
    `eol = "\\r\\n"`), and _as_str only catches the wrong type. Warn-and-default rather
    than fail, so one bad port entry does not cost the whole file (class 16).
    """
    value = _as_str(table, key, default, where, strict=False)
    if value in choices:
        return value
    _warn("config: [%s] %s must be one of %s, not %r; using %r",
                where, key, ", ".join(sorted(choices)), value, default)
    return default


_INT_MAX = 2**63 - 1   # what SQLite will hold; an upper bound nobody reaches by hand
# Storage upper bounds, one set for the loader and PUT /config/storage (SPEC 3.3): as wide
# as the file may hold, so a loaded value never makes a save of another field fail.
RETENTION_DAYS_MAX = MIN_SESSIONS_MAX = MAX_DB_BYTES_MAX = _INT_MAX


def _as_int(
    table: dict, key: str, default: int, where: str, lo: int, hi: int, strict: bool = True
) -> int:
    """Read an integer key, refusing to coerce a non-int and bounding the range.

    The same argument as _as_bool, from the other side: bare int() coerces where TOML has
    a real type. `port = true` became port **1** (bool is an int in Python) and
    `port = 8558.7` silently truncated, both without a word. Out of range is the likelier
    mistake - a typo'd `port = 99999999` was taken as written and failed much later, from
    inside the bind, with an error naming neither the config nor the key.
    """
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        # A wrong *type* fails the load, which is what `port = "abc"` already did through
        # int() and the ConfigError wrapper: the daemon refuses to start and names the key.
        # Out of range below is different - there the default is a sane answer to fall back
        # on, and for a retention setting it is the conservative one.
        # `strict=False` is for a per-item value inside a loop, where failing the load would
        # charge one bad entry to every port (registry class 16): warn, keep the default,
        # and leave the rest of the file working.
        if not strict:
            _warn("config: [%s] %s must be a whole number, not %r; using %r",
                        where, key, value, default)
            return default
        # ValueError, not ConfigError: load_config's wrapper turns it into a ConfigError
        # that names the file, which is the whole point of the friendly message.
        raise ValueError(f"[{where}] {key} must be a whole number, not {value!r}")
    if not lo <= value <= hi:
        _warn("config: [%s] %s must be %d..%d, not %r; using %r",
                    where, key, lo, hi, value, default)
        return default
    return value


def _as_str(table: dict, key: str, default: str | None, where: str, strict: bool = True):
    """Read a string key, refusing to coerce a non-string.

    The third side of _as_int and _as_bool, and the one they left open: every string key was
    read bare, so `db_path = 5` loaded fine and then died inside resolve_db_path with an
    AttributeError naming neither the file nor the key - the exact failure _as_int exists to
    prevent. `strict=False` warns and keeps the default for a per-item value inside a loop,
    so one bad entry is not charged to every port (class 16).
    """
    value = table.get(key, default)
    if value is None or isinstance(value, str):
        return value
    if not strict:
        _warn("config: [%s] %s must be text, not %r; using %r", where, key, value, default)
        return default
    raise ValueError(f"[{where}] {key} must be text, not {value!r}")


MIN_DB_CAP_BYTES = 1 << 20   # 1 MiB; server.py imports this so one floor governs both paths

# server.py imports these (ConfigPortEntry, PortAttach) so the loader refuses exactly what
# the write-back API refuses.
MAX_BAUD = 100_000_000
# `device` and `serial_number` are repeated into sys rows and every /status.
MAX_DEVICE_LEN = 512
MAX_SERIAL_LEN = 128


def control_char_field(device: str | None, serial_number: str | None) -> str | None:
    """The first of `device`/`serial_number` holding a character below 0x20, or None.

    tomlkit writes ESC as `\\e`, which no TOML 1.0 reader accepts.
    """
    for name, value in (("device", device), ("serial_number", serial_number)):
        if value and any(ord(c) < 0x20 for c in value):
            return name
    return None


def _as_cap(table: dict, key: str, default: int) -> int:
    """max_db_bytes: 0 means no cap, anything else must clear the floor."""
    value = _as_int(table, key, default, "storage", 0, MAX_DB_BYTES_MAX)
    if value and value < MIN_DB_CAP_BYTES:
        _warn("config: [storage] %s must be 0 (no cap) or at least %d bytes, not %r; "
                    "using %r", key, MIN_DB_CAP_BYTES, value, default)
        return default
    return value


# The keys each section reads, in one place per section so a new key cannot be added
# without appearing here (the warning below is only as good as these tuples).
_KNOWN_SECTIONS = ("server", "storage", "update", "plotjuggler", "ports")
_KNOWN_KEYS = {
    "server": ("host", "port", "token"),
    "storage": ("db_path", "retention_days", "max_db_bytes", "min_sessions", "auto_session"),
    "update": ("check",),
    "plotjuggler": ("enabled", "dest"),
}
_KNOWN_PORT_KEYS = (
    "alias", "device", "serial_number", "baud", "autoconnect", "identify", "eol",
)


def _warn_unknown(keys, known, where: str) -> None:
    """Warn about every key `where` that the loader does not read, with a spelling hint.

    Warn, never refuse: the write-back path deliberately preserves unknown keys so a file
    written by a newer version still round-trips, and failing the load would break that.
    A misspelling is the likeliest hand-edit mistake there is and was the one thing the
    loader stayed silent about - `prot = 18605` bound 8558 and `[storge]` wrote the
    default capture, with nothing said on any surface.
    """
    for key in keys:
        if key in known:
            continue
        hint = difflib.get_close_matches(str(key), known, n=1)
        suggest = f"; did you mean {hint[0]!r}?" if hint else ""
        _warn("config: unknown key %r in %s, ignored%s", key, where, suggest)


def _check_unknown(data: dict) -> None:
    """The whole file's unrecognised keys and sections, top level and ports included."""
    _warn_unknown(data, _KNOWN_SECTIONS, "the config file")
    for name, known in _KNOWN_KEYS.items():
        section = data.get(name)
        if isinstance(section, dict):
            _warn_unknown(section, known, f"[{name}]")
    ports = data.get("ports")
    if isinstance(ports, list):
        for i, entry in enumerate(ports):
            if isinstance(entry, dict):
                alias = entry.get("alias")
                where = f"[[ports]] {alias!r}" if isinstance(alias, str) else f"[[ports]] {i + 1}"
                _warn_unknown(entry, _KNOWN_PORT_KEYS, where)


def _check_shape(data: dict) -> None:
    """Reject a wrong-shaped section before any key is read.

    The per-key helpers below all assume a table (or, for ports, a list of them), so a
    hand-edited `server = 3` or `ports = "oops"` failed with "'int' object has no
    attribute 'get'", naming neither the key nor the fix. The write path's _table()
    already says it properly; the load path says the same thing here.
    """
    for name in ("server", "storage", "update", "plotjuggler"):
        section = data.get(name)
        if section is not None and not isinstance(section, dict):
            raise ConfigError(f"config key [{name}] is not a table; fix the file by hand")
    ports = data.get("ports")
    if ports is not None and (
        not isinstance(ports, list) or not all(isinstance(p, dict) for p in ports)
    ):
        raise ConfigError(
            "config key [[ports]] is not an array of tables; fix the file by hand"
        )


def _from_dict(data: dict) -> Config:
    _check_shape(data)
    _check_unknown(data)
    server_d = data.get("server", {}) or {}
    storage_d = data.get("storage", {}) or {}
    update_d = data.get("update", {}) or {}
    ports_d = data.get("ports", []) or []
    if server_d.get("token") is not None:
        # The token is runtime-only (SPEC 3.3): a file key would let the UI-writable
        # config surface grant or revoke authentication. Ignore it, loudly.
        _warn(
            "config: server.token in the config file is ignored; "
            "set the MCUSCOPED_TOKEN environment variable (or --token) instead"
        )
    host = _as_str(server_d, "host", ServerConfig.host, "server")
    try:
        host = check_host(host)
    except ValueError as exc:
        _warn("config: [server] host %s; using %r", exc, ServerConfig.host)
        host = ServerConfig.host
    server = ServerConfig(
        host=host,
        port=_as_int(server_d, "port", ServerConfig.port, "server", 1, 65535),
    )
    db_path = _as_str(storage_d, "db_path", StorageConfig.db_path, "storage")
    if any(ord(c) < 0x20 for c in db_path or ""):
        # Refused, not defaulted: the default is another capture. Usually "C:\temp\new.db",
        # where TOML reads the backslashes as escapes.
        raise ValueError(f"[storage] db_path holds a control character: {db_path!r} (write a "
                         "path with backslashes in single quotes)")
    storage = StorageConfig(
        db_path=db_path,
        # Bounded below because the sweep computes `now - retention_days * 86400`, so a zero
        # or negative value puts the cutoff in the future and the first sweep deletes the
        # entire capture. The write-back API already bounds this (ge=1); a hand-edited file
        # is exactly the path that never sees that validation. The upper bounds here are
        # deliberately far out of reach: falling back to a default is the safe answer for a
        # port, which then fails loudly, but for a retention window it would silently delete
        # data the value was written to keep.
        retention_days=_as_int(storage_d, "retention_days", StorageConfig.retention_days,
                               "storage", 1, RETENTION_DAYS_MAX),
        # 0 (no cap) or at least MIN_DB_CAP_BYTES, the same rule PUT /config/storage
        # enforces: the trim targets 90% of the cap, so a hand-edited `max_db_bytes = 1000`
        # empties the capture on the first sweep. Same argument as retention_days above.
        max_db_bytes=_as_cap(storage_d, "max_db_bytes", StorageConfig.max_db_bytes),
        min_sessions=_as_int(storage_d, "min_sessions", StorageConfig.min_sessions,
                             "storage", 0, MIN_SESSIONS_MAX),
        auto_session=_as_bool(storage_d, "auto_session", StorageConfig.auto_session, "storage"),
    )
    update = UpdateConfig(check=_as_bool(update_d, "check", UpdateConfig.check, "update"))
    pj_d = data.get("plotjuggler", {}) or {}
    pj_dest = _as_str(pj_d, "dest", PlotJugglerConfig.dest, "plotjuggler")
    try:
        pjstream.parse_dest(pj_dest)
    except ValueError as exc:
        # Right type, bad value: warn and fall back, like every other bounded key.
        _warn("config: [plotjuggler] %s; using %r", exc, PlotJugglerConfig.dest)
        pj_dest = PlotJugglerConfig.dest
    plotjuggler = PlotJugglerConfig(
        enabled=_as_bool(pj_d, "enabled", PlotJugglerConfig.enabled, "plotjuggler"),
        dest=pj_dest,
    )
    ports = list(_load_ports(ports_d).values())
    return Config(server=server, storage=storage, update=update, plotjuggler=plotjuggler,
                  ports=ports)


def _load_ports(entries: list[dict]) -> dict[int, PortConfig]:
    """The [[ports]] entries the daemon uses, by their position in the file. The rest are
    skipped with a warning; save_ports keeps those."""
    from .link import validate_device  # local: keeps pyserial out of config-only importers

    ports: dict[int, PortConfig] = {}
    for i, entry in enumerate(entries):
        alias = entry.get("alias")
        if not alias:
            # A port without an alias is unusable; say so instead of vanishing it.
            _warn("config: [[ports]] entry %d has no alias, skipping it", i + 1)
            continue
        if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
            # Not str(alias): the grammar check passed on the coercion while the raw value was
            # stored, so `alias = 123` attached a port under a key no string lookup reaches.
            _warn("config: port alias %r is invalid, skipping it", alias)
            continue
        # Every skip below exists because PUT /config/ports refuses the whole list over one
        # such entry, so loading it would leave the settings dialog unable to save any port.
        # Coerced before the guard below, not inside the constructor after it: a non-string
        # device is truthy, so it passed the guard and was then nulled, leaving exactly the
        # unusable port the guard exists to reject.
        # Stripped, as the PUT stores them: a blank device is no device, and a padded
        # serial number never matched the one the USB descriptor reports.
        device = (_as_str(entry, "device", None, f"ports.{alias}", strict=False)
                  or "").strip() or None
        serial_number = (_as_str(entry, "serial_number", None, f"ports.{alias}", strict=False)
                         or "").strip() or None
        if not device and not serial_number:
            # Without either, the reader thread would retry forever on nothing.
            _warn(
                "config: port %r has neither device nor serial_number, skipping it", alias
            )
            continue
        too_long = [
            (name, limit) for name, value, limit in (
                ("device", device, MAX_DEVICE_LEN), ("serial_number", serial_number, MAX_SERIAL_LEN)
            ) if value and len(value) > limit
        ]
        if too_long:
            _warn("config: port %r %s is longer than %d characters; skipping it",
                  alias, *too_long[0])
            continue
        if bad := control_char_field(device, serial_number):
            _warn("config: port %r %s holds a control character; skipping it", alias, bad)
            continue
        try:
            validate_device(device)
        except ValueError as exc:
            _warn("config: port %r %s; skipping it", alias, exc)
            continue
        raw_baud = entry.get("baud", PortConfig.baud)
        if (
            isinstance(raw_baud, int) and not isinstance(raw_baud, bool)
            and not 1 <= raw_baud <= MAX_BAUD
        ):
            # Right type, out of range: skip the entry instead of loading it at the default
            # baud. PUT /config/ports refuses this value, so keeping the port would leave the
            # settings dialog unable to save any port at all (the round-trip must stay valid).
            _warn("config: port %r baud must be 1..%d, not %r; skipping it",
                        alias, MAX_BAUD, raw_baud)
            continue
        bad_flag = False
        for key in ("autoconnect", "identify"):
            raw = entry.get(key, True)
            if not isinstance(raw, bool):
                # Both default to True, so falling back would resolve `autoconnect =
                # "false"` towards opening the port - the setting's exact opposite, and on
                # a bench that drives DTR/RTS. Skip the entry instead, as an out-of-range
                # baud does. One bad entry still stays local (class 16).
                _warn("config: port %r %s must be true or false, not %r; skipping it",
                            alias, key, raw)
                bad_flag = True
        if bad_flag:
            continue
        if earlier := [k for k, pc in ports.items() if pc.alias == alias]:
            # The later entry is the one that ran (attach replaces), so it stays.
            _warn("config: port alias %r is repeated, skipping the earlier entry", alias)
            del ports[earlier[0]]
        ports[i] = PortConfig(
            alias=alias,
            device=device,
            serial_number=serial_number,
            # `baud = true` became **1 baud**, a port that can never talk to anything.
            # Not strict, because one bad entry must not take the whole file down
            # (class 16).
            baud=_as_int(entry, "baud", PortConfig.baud, f"ports.{alias}", 1, MAX_BAUD,
                         strict=False),
            identify=_as_bool(entry, "identify", PortConfig.identify,
                              f"ports.{alias}", strict=False),
            autoconnect=_as_bool(entry, "autoconnect", PortConfig.autoconnect,
                                 f"ports.{alias}", strict=False),
            eol=_as_choice(entry, "eol", PortConfig.eol, f"ports.{alias}", p.EOL_BYTES),
        )
    return ports


# -- write-back (SPEC 3.3.1) -----------------------------------------------------------
#
# Each save re-parses the current file with tomlkit, changes only the affected keys,
# and writes atomically, so hand edits (including ones made while the daemon runs)
# survive, inside the [[ports]] tables too.


def _read_doc(path: Path, revision: str | None = None) -> tomlkit.TOMLDocument:
    """The file as a document. A `revision` other than the file's refuses with
    ConfigConflict; compared on the bytes parsed, so nothing lands between the two."""
    try:
        raw = _read_bytes(path)
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read: {exc}") from exc
    if revision is not None and revision != config_revision(raw):
        raise ConfigConflict(CONFLICT_MESSAGE)
    if raw is None:
        return tomlkit.document()
    try:
        # utf-8-sig for the same reason as load_config; _write_doc then writes the file
        # back without the BOM, which is what TOML wants anyway.
        text = raw.decode("utf-8-sig")
        if text and not text.endswith("\n"):
            text += "\n"   # or the last line runs into what a save adds after it
        return tomlkit.parse(text)
    except Exception as exc:  # tomlkit raises its own parse error hierarchy
        raise ConfigError(f"{path}: cannot rewrite invalid TOML: {exc}") from exc


def replace_atomic(src: str | Path, dst: str | Path) -> None:
    """`os.replace(src, dst)`, retrying the sharing violations only Windows produces.

    POSIX rename(2) does not care who has either file open, so there only a permanent
    permission error retries (dirs.retry_sharing). Windows fails the replace outright
    while any other process holds a handle without FILE_SHARE_DELETE: WinError 5 when the
    destination is open (an on-access antivirus scan, the Search indexer, an editor
    looking at config.toml) and WinError 32 when the source is. Those handles are usually
    gone within a few tens of milliseconds, so a bounded retry turns a spurious failure
    into a normal write. A handle that is genuinely held - the user editing the file in
    Notepad - still fails, with the real error, which is the honest answer.
    """
    retry_sharing(os.replace, src, dst)


def write_new_file(tmp: Path, data: bytes, like: Path) -> None:
    """Write `tmp` 0600 on POSIX, or with `like`'s mode when `like` exists, so a replace
    keeps what the user set. `like` itself is never chmodded; a stale `tmp` left by a crashed
    write is truncated and takes the same mode."""
    mode, existed = 0o600, False
    try:
        mode, existed = stat.S_IMODE(like.stat().st_mode), True
    except OSError:
        pass
    # O_BINARY: without it the Windows CRT turns every \n into \r\n.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, mode)
    if existed and hasattr(os, "fchmod"):
        os.fchmod(fd, mode)   # the umask must not narrow what the user set
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _write_doc(path: Path, doc: tomlkit.TOMLDocument) -> str:
    """Write atomically; returns the new revision."""
    # The file a link names (a dotfiles checkout), or the replace would swap the link for a
    # plain file and leave its target behind.
    path = Path(os.path.realpath(path))
    make_private_dirs(str(path.parent))
    # A crashed write leaks its pid-suffixed temp (nothing sweeps them; accepted, the
    # alternative of unlinking siblings can race a live writer's replace).
    # Pid-suffixed, not a fixed ".tmp": two daemons pointed at one config file otherwise
    # write the same sibling, so one replaces the other's half-written bytes.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    # Bytes, so the LF tomlkit emits is written verbatim. A text write translates it to
    # CRLF on Windows, so a single settings save from the web UI rewrote every line of a
    # hand-edited config file.
    data = tomlkit.dumps(doc).encode("utf-8")
    try:
        write_new_file(tmp, data, like=path)
        replace_atomic(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return config_revision(data)


def _table(doc: tomlkit.TOMLDocument, name: str):
    if name not in doc:
        doc[name] = tomlkit.table()
    section = doc[name]
    if not isinstance(section, dict):
        # e.g. a hand-edited `server = 3`; refuse rather than raise a bare TypeError.
        raise ConfigError(f"config key [{name}] is not a table; fix the file by hand")
    return section


def _take_tail(table: Table) -> str:
    """Cut the blank and comment lines after `table`'s last key and return them.

    tomlkit files what stands above a header under the table before it, so without this a
    key added to that table lands below the next section's heading comment, and dropping the
    table drops the comment.
    """
    body = table.value.body
    i = len(body)
    while i and body[i - 1][0] is None:
        i -= 1
    text = "".join(item.as_string() for _key, item in body[i:])
    del body[i:]
    return text


def _put_tail(table: Table, text: str) -> None:
    if text:
        table.value.body.append((None, Whitespace(text)))


def _set_keys(section, **values: object) -> None:
    """Set `values`, a key the section lacks after its last one, not after the comment that
    heads the next section."""
    tail = _take_tail(section) if isinstance(section, Table) else ""
    for key, value in values.items():
        section[key] = value
    if tail:
        _put_tail(section, tail)


def save_server(path: Path, host: str, port: int, revision: str | None = None) -> str:
    doc = _read_doc(path, revision)
    _set_keys(_table(doc, "server"), host=host, port=port)
    return _write_doc(path, doc)


def save_storage(
    path: Path, db_path: str, retention_days: int,
    max_db_bytes: int = 0, min_sessions: int = StorageConfig.min_sessions,
    auto_session: bool = StorageConfig.auto_session, revision: str | None = None,
) -> str:
    doc = _read_doc(path, revision)
    _set_keys(
        _table(doc, "storage"), db_path=db_path, retention_days=retention_days,
        max_db_bytes=max_db_bytes, min_sessions=min_sessions, auto_session=auto_session,
    )
    return _write_doc(path, doc)


def save_update(path: Path, check: bool, revision: str | None = None) -> str:
    doc = _read_doc(path, revision)
    _set_keys(_table(doc, "update"), check=check)
    return _write_doc(path, doc)


def save_plotjuggler(
    path: Path, enabled: bool, dest: str, revision: str | None = None
) -> str:
    doc = _read_doc(path, revision)
    _set_keys(_table(doc, "plotjuggler"), enabled=enabled, dest=dest)
    return _write_doc(path, doc)


def save_ports(path: Path, ports: list[PortConfig], revision: str | None = None) -> str:
    """Each save_* takes an optional `revision` (see _read_doc) and returns the new one.

    A port whose alias the file already has keeps its table, so keys this version does not
    model and comments inside it survive; the list takes `ports`' order and membership.
    Entries the loader skipped follow them unchanged: a client never saw those, so leaving
    one out is not a request to drop it. An earlier entry of a repeated alias is dropped, or
    it would come back when the alias is removed.
    An inline `ports = [{...}]` is rewritten as [[ports]] tables: its keys survive, its
    comments cannot.
    """
    doc = _read_doc(path, revision)
    value = doc.get("ports")
    aot = value if isinstance(value, AoT) else None
    if aot is not None:
        entries = list(aot)
    else:
        # Absent, a shape the loader refuses, or an inline array: written afresh, each inline
        # table copied into a [[ports]] table so its keys survive.
        inline = value if isinstance(value, list) else []
        entries = [_as_table(t) for t in inline if isinstance(t, dict)]
    raw = [t.unwrap() for t in entries]
    token = _warn_sink.set([])   # already reported when the file was loaded
    try:
        loaded = _load_ports(raw)
        # Usable by itself: skipped only for a later entry with its alias.
        skipped = [t for i, t in enumerate(entries)
                   if i not in loaded and not _load_ports([raw[i]])]
    finally:
        _warn_sink.reset(token)
    # The table per alias the loader reads, else the last one it skipped.
    saved = {t["alias"]: t for t in entries if isinstance(t.get("alias"), str)}
    saved |= {pc.alias: entries[i] for i, pc in loaded.items()}
    kept = {id(saved[pc.alias]) for pc in ports if pc.alias in saved}
    kept |= {id(t) for t in skipped}

    # What stands above each kept table, a dropped one's comments going to the next. The
    # first table's is outside the array and stays there.
    indents = {id(t): t.trivia.indent for t in entries}
    heads: dict[int, str] = {}
    head = ""
    for i, table in enumerate(entries):
        if i and id(table) in kept:
            heads[id(table)], head = head, ""
        tail = _take_tail(_last_table(table))
        head = head + tail if head.strip() else tail

    tables = [_port_table(saved.get(pc.alias), pc) for pc in ports]
    listed = {id(t) for t in tables}
    tables += [t for t in skipped if id(t) not in listed]
    if not tables:
        # An empty array-of-tables renders as nothing; drop the key entirely.
        if aot is not None:
            slot = next(i for i, (_key, item) in enumerate(doc.body) if item is aot)
            del doc["ports"]
            doc.body[slot] = (None, Whitespace(head.lstrip("\r\n")))
        elif "ports" in doc:
            del doc["ports"]
        return _write_doc(path, doc)
    if aot is None:
        aot = doc["ports"] = tomlkit.aot()
    aot.clear()
    for table in tables:
        aot.append(table)
    for i, table in enumerate(tables):
        above = heads.get(id(table), "\n") if i else heads.get(id(table), "").lstrip("\r\n")
        table.trivia.indent = above + indents.get(id(table), "")
    _put_tail(_last_table(tables[-1]), head)
    return _write_doc(path, doc)


def _last_table(table: Table) -> Table:
    """`table`, or the sub-table written last inside it: where its trailing lines are."""
    key, last = table.value.body[-1] if table.value.body else (None, None)
    if key is not None and isinstance(last, AoT) and last.body:
        return _last_table(last.body[-1])
    return _last_table(last) if key is not None and isinstance(last, Table) else table


def _as_table(inline):
    table = tomlkit.table()
    for key, value in inline.items():
        table[key] = value
    return table


def _port_table(entry, pc: PortConfig):
    """`entry` (a saved [[ports]] table, or None for a new one) updated to `pc`."""
    if entry is None:
        entry = tomlkit.table()
    # None leaves the key implicit: an unset device or serial number, and identify and eol
    # at their defaults.
    for key, value in (
        ("alias", pc.alias), ("device", pc.device or None),
        ("serial_number", pc.serial_number or None), ("baud", pc.baud),
        ("autoconnect", pc.autoconnect), ("identify", None if pc.identify else False),
        ("eol", None if pc.eol == PortConfig.eol else pc.eol),
    ):
        if value is not None:
            entry[key] = value
        elif key in entry:
            del entry[key]
    return entry
