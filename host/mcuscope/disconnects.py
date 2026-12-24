"""When a port was not open inside an /assert's window, and what the verdict makes of it.

Nothing the board sent meanwhile was seen, so the window has a hole no lost-line counter shows
(SPEC 3.4). Two records are joined here: the port's sys rows, which a stored window reads and
which survive a restart (`Store.disconnects`), and the port's own `LinkDown` list, which has
what no committed row says yet and is exact for a live window.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

# A planned reset is over within this long, or it is not the reset that was planned. A board
# whose own USB is the port takes 1 to 3 s to enumerate again; a bootloader's wait adds to it.
RESET_LIMIT_S = 10.0


@dataclass
class LinkDown:
    """One time a port's link was down, as the port saw it. Loop-side only."""

    start: float               # time.perf_counter(): monotonic() steps by 16 ms on Windows
    start_ts: float
    after: int                 # the newest stored line then
    first: bool = False        # attached, and not open yet for the first time
    # When the port was detached meanwhile, and attached again (None: not yet): each the newest
    # stored line and the time. Bounded, for a client that loops over a port that never opens.
    away: deque[list[tuple[int, float] | None]] = field(
        default_factory=lambda: deque(maxlen=64))
    until: int = 0             # the newest stored line when it ended
    end: float | None = None   # as `start`; None while it lasts
    end_ts: float | None = None
    write: list[asyncio.Future] = field(default_factory=list)   # its sys row's, once queued

    @property
    def row_id(self) -> int | None:
        """The id of its sys row, once that is committed."""
        fut = self.write[0] if self.write else None
        if fut is None or not fut.done() or fut.cancelled() or fut.exception() is not None:
            return None
        return fut.result()["id"]

    @property
    def ended_after(self) -> int:
        """The newest line stored before it ended: its own row can have been queued then."""
        return max(self.until, self.row_id or 0)


@dataclass(frozen=True)
class Disconnect:
    """A time down, as a window sees it."""

    port: str
    start_ts: float | None        # None: no row says when it began
    end_ts: float | None = None   # None: still down when the window ended
    seconds: float | None = None  # None while it lasts, or when its length is unknown
    before: bool = False          # already down when the window opened
    daemon: bool = False          # the daemon was not running
    row_id: int | None = None
    detached: bool = False        # it began with a detach, which is its reason

    @property
    def whole_window(self) -> bool:
        return self.before and self.end_ts is None


def _from_link(alias: str, rec: LinkDown, before: bool) -> Disconnect:
    return Disconnect(alias, rec.start_ts, rec.end_ts,
                      None if rec.end is None else rec.end - rec.start, before,
                      row_id=rec.row_id)


def in_live_window(
    downs: dict[str, list[LinkDown]], opened: float, attached: set[str],
    since: tuple[int, list[Disconnect]] | None,
) -> list[Disconnect]:
    """The disconnects of a live window that opened at `opened` (perf_counter), over the ports
    `attached` then.

    With `since`, (N, what Store.disconnects read after line N as the call began), it began at
    that line and not at the call.
    """
    found = [] if since is None else joined(since[1], downs, id_from=since[0])
    for alias, recs in downs.items():
        for rec in recs:
            if rec.end is not None and rec.end < opened:
                continue
            if rec.first and (rec.start >= opened or any(
                    d.port == alias and (d.daemon or d.before) for d in found)):
                continue    # attached since, or part of a time down already found
            if since is None or rec.first:
                found.append(_from_link(alias, rec, rec.start < opened))
    # A port attached since the start is no part of the window until it opens.
    return _in_order(d for d in found if d.port in attached or not d.before)


def joined(
    stored: list[Disconnect], downs: dict[str, list[LinkDown]], *, id_from: int,
    id_to: int | None = None, floor_ts: float | None = None,
) -> list[Disconnect]:
    """`stored` (Store.disconnects) with what the ports know: a row can be not committed yet,
    refused by the store, or trimmed since.

    `downs` are read as the window's end is fixed, or `id_to` is the end of a closed session,
    and a disconnect or a return past it is outside.
    """
    recs = {(alias, rec.row_id): rec for alias, rs in downs.items() for rec in rs
            if rec.row_id is not None}
    out = []
    for d in stored:
        rec = recs.pop((d.port, d.row_id), None)
        rest = None
        if rec is None and d.end_ts is None and (d.daemon or d.before):
            # The daemon is back: the port's first time down in this run is the rest of it.
            rec = rest = next((r for r in downs.get(d.port, [])
                               if r.first and (d.daemon or r.after > (d.row_id or 0))), None)
        if rec is not None:
            if d.before and _over(rec, id_from, floor_ts):
                continue    # the row that says it came back is gone
            if d.end_ts is None and rec.end_ts is not None and (
                    id_to is None or rec.ended_after < id_to):
                since, partial = d.start_ts, d.daemon or rest is not None
                d = replace(d, end_ts=rec.end_ts, seconds=(
                    rec.end_ts - since if partial and since is not None
                    else None if partial or rec.end is None else rec.end - rec.start))
        out.append(d)
    have = {(d.port, d.row_id) for d in stored if d.row_id is not None}
    told = {d.port for d in stored if d.daemon or d.before}
    for alias, rs in downs.items():
        for rec in rs:
            if rec.row_id is not None and (alias, rec.row_id) in have:
                continue
            if _over(rec, id_from, floor_ts) or (id_to is not None and rec.after >= id_to):
                continue
            before = rec.after < id_from or (floor_ts is not None and rec.start_ts < floor_ts)
            if before and _was_away(rec, id_from, floor_ts):
                continue
            # Attached and not open yet: no hole in a window it was attached in (SPEC 3.4).
            if rec.first and (not before or alias in told):
                continue
            d = _from_link(alias, rec, before)
            if id_to is not None and rec.ended_after >= id_to:
                d = replace(d, end_ts=None, seconds=None)
            # Its return can have a row where its start has none.
            out = [o for o in out if not (
                o.port == alias and o.start_ts is None and not o.before and not o.daemon
                and o.end_ts is not None and d.end_ts is not None
                and abs(o.end_ts - d.end_ts) < 1.0)]
            out.append(d)
    return _in_order(out)


def _over(rec: LinkDown, id_from: int, floor_ts: float | None) -> bool:
    """Whether it had ended when a window after line `id_from`, or from `floor_ts`, began."""
    return rec.end_ts is not None and (
        rec.ended_after < id_from or (floor_ts is not None and rec.end_ts < floor_ts))


def _was_away(rec: LinkDown, id_from: int, floor_ts: float | None) -> bool:
    """Whether the port was not attached when that window began."""
    def past(at: tuple[int, float] | None) -> bool:
        return at is not None and (
            at[0] < id_from or (floor_ts is not None and at[1] < floor_ts))

    return any(past(gone) and not past(back) for gone, back in rec.away)


def _in_order(found: Iterable[Disconnect]) -> list[Disconnect]:
    return sorted(found, key=lambda d: (d.start_ts or d.end_ts or 0.0))


def of_window(found: list[Disconnect], port: str | None, any_up: bool) -> list[Disconnect]:
    """Without a named `port`, one that was down throughout is not part of what is judged,
    as long as some other port was up."""
    if port is not None or not any_up:
        return found
    return [d for d in found if not d.whole_window]


def planned_reset(found: list[Disconnect], *, or_lasting: bool = False) -> bool:
    """Whether `found` is what one planned reset leaves: a single disconnect that began inside
    the window and was over within the limit (`or_lasting`: or can still be)."""
    if len(found) != 1 or found[0].before or found[0].daemon or found[0].start_ts is None:
        return False
    d = found[0]
    if d.end_ts is None:
        return or_lasting and time.time() - d.start_ts <= RESET_LIMIT_S
    return d.seconds is not None and d.seconds <= RESET_LIMIT_S


def gap_texts(found: list[Disconnect], expect_reset: bool) -> list[str]:
    """One text per port, for an answer's `gaps`."""
    by_port: dict[str, list[Disconnect]] = {}
    for d in found:
        by_port.setdefault(d.port, []).append(d)
    texts = [_text(port, ds) for port, ds in by_port.items()]
    if expect_reset and texts:
        texts[-1] += (f" (expect_reset accepts one disconnect that begins in the window and is "
                      f"back within {RESET_LIMIT_S:g} s)")
    elif planned_reset(found, or_lasting=True):
        texts[-1] += (" (if this was a planned reset, set expect_reset; --expect-reset on the "
                      "CLI)")
    return texts


def _text(port: str, ds: list[Disconnect]) -> str:
    if len(ds) > 1:
        known = [d.seconds for d in ds if d.seconds is not None]
        total = f", for {_secs(sum(known))} in all" if len(known) == len(ds) else ""
        back = "" if ds[-1].end_ts is not None else ", and was not back when it ended"
        return f"port {port} was disconnected {len(ds)} times in the window{total}{back}"
    (d,) = ds
    why = " because the daemon was not running" if d.daemon and not d.detached else ""
    if d.whole_window:
        return f"port {port} was disconnected for the whole window"
    if d.before:
        return (f"port {port} was already disconnected when the window opened{why}, "
                f"until {hms(d.end_ts)}")
    if d.end_ts is None:
        return (f"port {port} disconnected at {hms(d.start_ts)}{why} and was not back when the "
                "window ended")
    if d.seconds is None:
        return f"port {port} was disconnected until {hms(d.end_ts)}{why}, since an unknown time"
    return f"port {port} was disconnected for {_secs(d.seconds)} from {hms(d.start_ts)}{why}"


def _secs(s: float) -> str:
    return f"{s:.1f} s" if s < 100 else f"{s:.0f} s"


def hms(ts: float | None) -> str:
    return "an unknown time" if ts is None else time.strftime("%H:%M:%S", time.localtime(ts))


def as_json(found: list[Disconnect], expected: bool) -> list[dict[str, Any]]:
    """`disconnects` on the answer (SPEC 3.4)."""
    return [{"port": d.port, "start_ts": d.start_ts, "end_ts": d.end_ts, "seconds": d.seconds,
             "expected": expected} for d in found]
