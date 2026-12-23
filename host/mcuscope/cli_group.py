"""The `mcu` command tree's own behaviour: help layout, hints, and repeated options.

cli.py declares the commands; this module holds what applies to all of them at once, as
one root group class that walks the built tree. Nothing here talks to the daemon.
"""

from __future__ import annotations

from typing import Any

import typer

from .cli_output import AsciiNumbersGroup

# `mcu --help`: every visible command under one heading, in the order shown.
PANELS: dict[str, tuple[str, ...]] = {
    "Set up": ("daemon", "status", "devices", "attach", "detach", "ports",
               "release", "reconnect", "config", "ai-guide"),
    "Read the capture": ("tail", "lines", "wait", "assert", "session", "log", "purge"),
    "Write to a board": ("cmd", "send", "mark", "break", "sysrq"),
    "Buses (need the monitor module)": ("can", "i2c", "spi", "gpio", "adc"),
    "Plot data": ("plot", "plotjuggler"),
}

_EXPORTS = ("'mcu log export' (lines), 'mcu plot export', 'mcu can dump --csv' or "
            "'mcu session export' (a whole run)")
_FOLLOW = "'mcu tail -f'"
_SEARCH = "'mcu lines --match REGEX'"
_OPEN_UI = "'mcu daemon start --open'"

# Names people try first, and what does the job here. Hints, not aliases.
COMMAND_HINTS: dict[str, str] = {
    "connect": "'mcu attach DEVICE' (see 'mcu devices')",
    "open": "'mcu attach DEVICE' (see 'mcu devices')",
    "disconnect": "'mcu detach ALIAS'",
    "close": "'mcu detach ALIAS', or 'mcu release ALIAS' to lend the port to a flasher",
    "flash": "'mcu release ALIAS', your flasher, then 'mcu reconnect ALIAS'",
    "follow": _FOLLOW, "watch": _FOLLOW, "monitor": _FOLLOW, "logs": _FOLLOW,
    "console": "'mcu tail -f' to read and 'mcu send TEXT' to write",
    "terminal": "'mcu tail -f' to read and 'mcu send TEXT' to write",
    "grep": _SEARCH, "search": _SEARCH, "find": _SEARCH, "query": _SEARCH,
    "read": "'mcu lines' or 'mcu tail'",
    "write": "'mcu send TEXT', or 'mcu cmd TEXT' for a monitor command",
    "export": _EXPORTS, "dump": _EXPORTS,
    "ui": _OPEN_UI, "web": _OPEN_UI, "gui": _OPEN_UI,
    "start": "'mcu daemon start' (or 'mcu session start NAME')",
    "stop": "'mcu daemon stop' (or 'mcu session stop')",
    "restart": "'mcu daemon restart'",
    "help": "'mcu --help', or 'mcu COMMAND --help'",
    "version": "'mcu --version'",
}

# The same for an option a sibling command has: (command, option) -> hint.
_WINDOWED = "tail shows the newest rows; for a window use 'mcu lines {}'"
OPTION_HINTS: dict[tuple[str, str], str] = {
    **{("tail", opt): _WINDOWED.format(opt)
       for opt in ("--last-ms", "--from", "--to", "--session", "--since-id")},
    ("tail", "--limit"): "tail takes -n",
}


def _refuse_repeats(order: list[Any], ctx: Any) -> None:
    """Refuse an option that takes one value and was given more than once (SPEC 4).

    click keeps the last and drops the others without a word, so `--match a --match b`
    judged only b. Flags are left alone: a repeated one says nothing new.
    """
    seen: set[int] = set()
    for prm in order:
        if (prm.param_type_name != "option" or getattr(prm, "is_flag", False)
                or getattr(prm, "multiple", False) or getattr(prm, "count", False)):
            continue
        if id(prm) in seen:
            raise typer._click.exceptions.UsageError(
                f"{'/'.join(prm.opts)} was given more than once; it takes one value", ctx)
        seen.add(id(prm))


def _wrap_parser(cmd: Any) -> None:
    """Put the repeat refusal and the option hints on `cmd`'s own parser.

    The parser's order list is the one place that still knows an option came twice.
    """
    make_parser = cmd.make_parser

    def wrapped(ctx: Any) -> Any:
        parser = make_parser(ctx)
        parse_args = parser.parse_args

        def checked(args: list[str]) -> Any:
            try:
                result = parse_args(args=args)
            except typer._click.exceptions.NoSuchOption as exc:
                hint = OPTION_HINTS.get((cmd.name, exc.option_name))
                if hint is not None:
                    exc.message += f"; {hint}"
                    exc.possibilities = None
                raise
            if not ctx.resilient_parsing:      # shell completion parses half a line
                _refuse_repeats(result[2], ctx)
            return result

        parser.parse_args = checked
        return parser

    cmd.make_parser = wrapped


def _plain_flags(cmd: Any) -> None:
    """Drop the `<bool>` typer 0.29 prints beside every flag in --help: it reads as a value
    the flag needs. At format time, since click makes `--help` itself that late."""
    format_help = cmd.format_help

    def wrapped(ctx: Any, formatter: Any) -> None:
        for prm in cmd.get_params(ctx):
            if getattr(prm, "is_flag", False):
                prm.metavar = ""
        format_help(ctx, formatter)

    cmd.format_help = wrapped


class McuGroup(AsciiNumbersGroup):
    """The root group. Applied to the built tree, so no command can miss any of it."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        ordered = {}
        for panel, names in PANELS.items():
            for name in names:
                if name in self.commands:
                    self.commands[name].rich_help_panel = panel
                    ordered[name] = self.commands[name]
        self.commands = {**ordered, **self.commands}
        todo: list[Any] = [self]
        while todo:
            cmd = todo.pop()
            _wrap_parser(cmd)
            _plain_flags(cmd)
            todo.extend(getattr(cmd, "commands", {}).values())

    def resolve_command(self, ctx: Any, args: list[str]) -> Any:
        # Not while completing: an error there lands on the user's half-typed line.
        if (args and args[0] in COMMAND_HINTS and args[0] not in self.commands
                and not ctx.resilient_parsing):
            ctx.fail(f"No such command {args[0]!r}. Use {COMMAND_HINTS[args[0]]}.")
        return super().resolve_command(ctx, args)
