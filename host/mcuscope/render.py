"""Row renderers shared by the CLI and the daemon's streaming exports.

Pure formatting, no click/typer: `/lines/export?format=text` must render a row exactly as
`mcu log` does, and importing cli_output would pull the whole CLI stack into the daemon.
"""

from __future__ import annotations

import re
import time
from typing import Any

# Every boundary str.splitlines() honours, shown as an escape so one row stays one line
# of a text export (the store folds CR and LF already; the rest reach it from the wire
# or from POST /marker).
_BREAKS = {
    c: (f"\\x{c:02x}" if c < 0x100 else f"\\u{c:04x}")
    for c in (0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)
}

# SGR (colour) sequences: what cli_output keeps on a terminal, and what a user pattern may
# match a line without (SPEC 3.4).
SGR = re.compile(r"\x1b\[[0-9;:]*m")


def without_sgr(text: str) -> str | None:
    """`text` with its colour sequences removed, or None when it carries none."""
    if "\x1b" not in text:
        return None
    plain = SGR.sub("", text)
    return None if plain == text else plain


# First tokens of the lines that carry samples rather than text: plot samples and
# definitions, CAN frames (SPEC 2.4, 2.5). `data=0` and `--no-data` leave them out.
DATA_TOKENS = ("!p", "!pd", "!ps", "!can", *(f"!can{n}" for n in range(1, 10)))


def is_data_row(row: dict[str, Any]) -> bool:
    """Whether `row` is a plot or CAN data line (SPEC 3.4 `data`)."""
    return row["chan"] == "event" and row["raw"].partition(" ")[0] in DATA_TOKENS


def fmt_ts(ts: float) -> str:
    """Time of day with milliseconds, for per-line output where the date is noise."""
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int(ts * 1000) % 1000:03d}"


def one_line(raw: Any) -> str:
    """Device text as one line of output, each line boundary shown as an escape."""
    return str(raw).translate(_BREAKS)


def fmt_line(row: dict[str, Any], show_port: bool = False) -> str:
    """`HH:MM:SS.mmm chan| raw`, with `[port]` after the time when `show_port`.

    The daemon's own rows (port "") show `[-]`, which no alias can be, so the column keeps
    its width.
    """
    port = f"[{row['port'] or '-'}] " if show_port else ""
    return f"{fmt_ts(row['ts'])} {port}{row['chan']:>6}| {one_line(row['raw'])}"
