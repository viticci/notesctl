from __future__ import annotations

import argparse
import contextlib
from datetime import datetime
import functools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, NoReturn
from uuid import UUID, uuid4

from . import VERSION
from . import bridge as bridge_mod
from . import compose as compose_mod
from . import editing as editing_mod
from . import private as private_mod
from . import read_broker as read_broker_mod
from .bridge import BridgeError
from .attachment_policy import validate_attachment_filename
from .colors import C
from .colors import safe_display, safe_table_cell
from .input_io import load_user_json, read_bounded_utf8_file, read_bounded_utf8_stream
from .output import clip_to_width, display_width, emit_json, emit_table, pad_to_width, set_apple_terminal
from .output_capabilities import write_output_text
from .private import PrivateError
from .runtime import resolve_binary_path
from .template_schema import (
    STANDARD_TEMPLATE_NAME,
    TemplateValidationError,
    standard_template,
    validate_template,
)
from .template_codec import MAX_TEMPLATE_BYTES, TemplateStoreError, read_template_bytes
from .url_policy import validate_note_url

if TYPE_CHECKING:
    from .svg_import import SVGImportPlan


@functools.cache
def _load_store() -> None:
    """Import the note store, for a command that runs in this process.

    A command that the Capability Host runs never opens a store here, and this
    import is a large part of the caller's start-up time.
    """
    global NotesStore, NotesStoreAccessError, NotesStoreError
    from .store import NotesStore, NotesStoreAccessError, NotesStoreError


def prepare() -> None:
    """Do the work most hosted commands start with, before there is a command."""
    from . import markdown_html, paper, svg_import  # noqa: F401

    _load_store()
    shared_parser()
    # Every helper launch still checks the sealed app first, so this answer stays
    # true for the helper a later write starts. A failed handshake is not kept.
    if not private_mod.probe_protocol_version().get("compatible"):
        private_mod.reset_probe_cache()


def __getattr__(name: str) -> object:
    """Resolve `cli.NotesStore` and its errors for code outside this module."""
    if name in {"NotesStore", "NotesStoreAccessError", "NotesStoreError"}:
        _load_store()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Apple Notes yellow gradient (top -> bottom).
NOTES_YELLOW = [
    (255, 207, 63),
    (255, 194, 30),
    (253, 181, 21),
    (245, 168, 0),
    (233, 151, 26),
    (217, 133, 20),
]

COMPATIBILITY_SUMMARY = (
    "macOS 26 Tahoe and macOS 27 Golden Gate are supported. Section-link chips, "
    "PaperKit vector decoding, and Paper authoring need macOS 27."
)
# The shared rule for every command that changes an existing note.
GUARDED_WRITE_NOTE = (
    "Changing an existing note takes two steps: run with --dry-run, then run the same "
    "command with --if-revision <revisionBefore>. --unguarded skips that check."
)
HTML_REWRITE_NOTE = (
    "This rebuilds the whole note, so it refuses a note with checklists, tags, "
    "attachments, native headings, or anything else it would lose "
    "(unsupported_note). For those, use compose --mode {mode}. --private is rejected."
)

SYNC_RECEIPT_NOTE = (
    "A guarded deep write that saves a change returns syncReceipt. Pass it to "
    "notesctl sync-status --receipt to see whether this Mac has uploaded the change."
)

PUBLIC_WRITE_DEFAULT_TIMEOUT = 12
# The wait holds the Capability Host, which runs one command at a time. 30 seconds
# covers a usual upload and stays under the minute many AI apps give a tool.
MAX_SYNC_WAIT = 30

LOGO_LINES = [
    r"███╗   ██╗ ██████╗ ████████╗███████╗███████╗ ██████╗████████╗██╗     ",
    r"████╗  ██║██╔═══██╗╚══██╔══╝██╔════╝██╔════╝██╔════╝╚══██╔══╝██║     ",
    r"██╔██╗ ██║██║   ██║   ██║   █████╗  ███████╗██║        ██║   ██║     ",
    r"██║╚██╗██║██║   ██║   ██║   ██╔══╝  ╚════██║██║        ██║   ██║     ",
    r"██║ ╚████║╚██████╔╝   ██║   ███████╗███████║╚██████╗   ██║   ███████╗",
    r"╚═╝  ╚═══╝ ╚═════╝    ╚═╝   ╚══════╝╚══════╝ ╚═════╝   ╚═╝   ╚══════╝",
]


class HelpFormatter(argparse.ArgumentDefaultsHelpFormatter):
    """Wrap help prose while keeping example blocks visibly indented."""

    def _split_lines(self, text: str, width: int) -> list[str]:
        return textwrap.wrap(
            " ".join(text.split()),
            width,
            break_long_words=False,
            break_on_hyphens=False,
        )

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        rendered: list[str] = []
        prose: list[str] = []

        def flush_prose() -> None:
            if not prose:
                return
            paragraph = " ".join(line.strip() for line in prose)
            rendered.extend(
                textwrap.wrap(
                    paragraph,
                    width=max(1, width - len(indent)),
                    initial_indent=indent,
                    subsequent_indent=indent,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                or [indent]
            )
            prose.clear()

        for line in text.splitlines():
            if not line.strip():
                flush_prose()
                if rendered and rendered[-1] != "":
                    rendered.append("")
                continue
            leading = line[: len(line) - len(line.lstrip())]
            if not leading:
                prose.append(line)
                continue
            flush_prose()
            rendered.append(indent + line)
        flush_prose()
        while rendered and rendered[-1] == "":
            rendered.pop()
        return "\n".join(rendered)

    def _get_help_string(self, action: argparse.Action) -> str:
        help_text = action.help or ""
        default = action.default
        meaningful_default = (
            default is not None
            and default is not False
            and default != ""
            and default != argparse.SUPPRESS
        )
        defaulting_nargs = action.nargs in (argparse.OPTIONAL, argparse.ZERO_OR_MORE)
        if (
            meaningful_default
            and "%(default)" not in help_text
            and "default" not in help_text.lower()
            and (action.option_strings or defaulting_nargs)
        ):
            help_text += " (default: %(default)s)"
        return help_text


# The full command reference. Help points here because an installed copy has no docs folder.
COMMANDS_DOC = "https://github.com/viticci/notesctl/blob/main/docs/commands.md"


@functools.cache
def help_epilog(notes: tuple[str, ...] = (), examples: tuple[str, ...] = ()) -> str:
    """Build a command epilog: a few short notes, then example commands.

    HelpFormatter prints indented lines as written, so the notes are wrapped
    here, narrow enough for an 80-column terminal.
    """
    lines: list[str] = []
    if notes:
        lines.append("Notes:")
        for note in notes:
            lines.extend(
                textwrap.wrap(
                    note,
                    76,
                    initial_indent="  - ",
                    subsequent_indent="    ",
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )
    if examples:
        if lines:
            lines.append("")
        lines.append("Examples:" if len(examples) > 1 else "Example:")
        for example in examples:
            lines.extend("  " + line for line in example.splitlines())
    return "\n".join(lines)


def _disable_argparse_color(parser: argparse.ArgumentParser) -> None:
    """Keep help plain before any subcommand prog name is computed.

    Python 3.14 argparse colors help on a terminal and bakes those escapes
    into subcommand prog names. NotesCTL has its own color switch, and help
    text also travels inside JSON payloads.
    """
    if hasattr(parser, "color"):
        parser.color = False


class SuggestingArgumentParser(argparse.ArgumentParser):
    """Plain command parser with useful typo guidance for nested actions."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)
        _disable_argparse_color(self)

    def error(self, message: str) -> None:  # type: ignore[override]
        match = re.search(
            r"argument ([^:]+): invalid choice: ('([^']*)'|\"([^\"]*)\")",
            message,
        )
        if match is not None:
            destination = match.group(1)
            bad = match.group(3) if match.group(3) is not None else match.group(4)
            sub = next(
                (
                    action
                    for action in self._actions
                    if isinstance(action, argparse._SubParsersAction)
                    and destination in {action.dest, action.metavar}
                ),
                None,
            )
            if sub is not None:
                import difflib

                suggestions = difflib.get_close_matches(
                    bad,
                    list(sub.choices),
                    n=3,
                    cutoff=0.6,
                )
                hint = (
                    f"Did you mean: {', '.join(suggestions)}?\n"
                    if suggestions
                    else ""
                )
                parent = self.prog.removeprefix("notesctl ")
                message = f"unknown command '{bad}'"
                if parent != self.prog:
                    message += f" under '{parent}'"
                self.exit(
                    2,
                    f"{self.format_usage()}{self.prog}: error: {message}\n"
                    f"{hint}Run '{self.prog} --help' for the available commands.\n",
                )
        super().error(message)


# Display grouping for the top-level command reference. Every subcommand must
# appear exactly once; tests/test_cli.py enforces the invariant so new commands
# cannot silently fall out of `notesctl --help`.
COMMAND_GROUPS: dict[str, tuple[str, ...]] = {
    "Read": (
        "notes", "recent", "show", "search", "pinned", "quick-notes", "trash", "locked",
        "folders", "folder-tree", "smart-folders", "accounts", "tags", "attachments",
        "links", "stats", "open", "selection", "default-location", "reveal", "sync-status",
    ),
    "Media & decoding": ("table", "drawing", "paper", "transcribe", "fetch-attachment"),
    "Export & templates": ("export", "template"),
    "Write through Notes.app (Notes Automation IDs)": (
        "create", "append", "prepend", "import-markdown", "move", "delete", "mkfolder",
        "sync-nudge", "sync-push",
    ),
    "Deep write (UUIDs and exact identifiers; all but compose need --private)": (
        "compose", "edit", "attach", "pin", "unpin", "add-tag", "remove-tag",
        "checklist", "check", "uncheck", "highlight", "add-table", "rename",
        "rmfolder", "smart-folder", "batch",
    ),
    "Links": ("link", "link-section", "paragraph-link", "url-handler"),
    "Agents & MCP": ("mcp",),
    "Setup & help": ("onboard", "doctor", "capabilities", "permissions", "config", "completion", "help"),
}
# Parsed and hosted like any command, but left out of the grouped help: internal plumbing.
HIDDEN_COMMANDS = frozenset({"workspace"})


def _help_columns() -> int:
    try:
        columns = shutil.get_terminal_size().columns
    except (OSError, ValueError):
        columns = 80
    return max(60, min(columns, 100))


class GroupedHelpParser(argparse.ArgumentParser):
    """Top-level parser that renders subcommands in themed groups.

    Subcommand parsers must stay plain ArgumentParsers (pass parser_class to
    add_subparsers), otherwise their help would drop positional arguments.
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)
        _disable_argparse_color(self)

    def _subparsers_action(self) -> argparse._SubParsersAction | None:
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                return action
        return None

    def _format_command_groups(self) -> str:
        sub = self._subparsers_action()
        if sub is None:
            return ""
        helps = {choice.dest: choice.help or "" for choice in sub._choices_actions}
        grouped: list[tuple[str, list[str]]] = []
        seen: set[str] = set()
        for title, names in COMMAND_GROUPS.items():
            members = [name for name in names if name in helps]
            if members:
                grouped.append((title, members))
                seen.update(members)
        leftovers = [name for name in helps if name not in seen]
        if leftovers:
            grouped.append(("Other", leftovers))
        name_width = max(len(name) for name in helps)
        indent = "    "
        help_column = len(indent) + name_width + 2
        wrap_width = max(20, _help_columns() - help_column)
        lines = ["commands:"]
        for title, members in grouped:
            lines.append(f"  {title}:")
            for name in members:
                wrapped = textwrap.wrap(helps[name], wrap_width) or [""]
                lines.append(f"{indent}{name:<{name_width}}  {wrapped[0]}".rstrip())
                lines.extend(" " * help_column + continuation for continuation in wrapped[1:])
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def format_help(self) -> str:
        header = self._get_formatter()
        header.add_usage(self.usage, self._actions, self._mutually_exclusive_groups)
        header.add_text(self.description)
        pieces = [header.format_help(), self._format_command_groups()]
        options = self._get_formatter()
        for action_group in self._action_groups:
            actions = [
                action for action in action_group._group_actions
                if not isinstance(action, argparse._SubParsersAction)
            ]
            if not actions:
                continue
            options.start_section(action_group.title)
            options.add_text(action_group.description)
            options.add_arguments(actions)
            options.end_section()
        pieces.append(options.format_help())
        if self.epilog:
            epilog = self._get_formatter()
            epilog.add_text(self.epilog)
            pieces.append(epilog.format_help())
        return "\n".join(piece for piece in pieces if piece.strip())

    def error(self, message: str) -> None:  # type: ignore[override]
        marker = "argument COMMAND: invalid choice: "
        if marker in message:
            quoted = message.split(marker, 1)[1]
            bad = quoted[1:].split(quoted[0], 1)[0] if quoted else ""
            sub = self._subparsers_action()
            choices = list(sub.choices) if sub else []
            import difflib

            suggestions = difflib.get_close_matches(bad, choices, n=3, cutoff=0.6)
            hint = f"Did you mean: {', '.join(suggestions)}?\n" if suggestions else ""
            self.exit(
                2,
                f"{self.format_usage()}{self.prog}: error: unknown command '{bad}'\n{hint}"
                f"Run '{self.prog} help' for the grouped command reference.\n",
            )
        super().error(message)


def non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be greater than or equal to 0")
    return parsed


def positive_int(value: str) -> int:
    parsed = non_negative_int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return parsed


def public_timeout(value: str) -> int:
    parsed = positive_int(value)
    if parsed > 120:
        raise argparse.ArgumentTypeError("must be less than or equal to 120")
    return parsed


def sync_wait(value: str) -> int:
    parsed = non_negative_int(value)
    if parsed > MAX_SYNC_WAIT:
        raise argparse.ArgumentTypeError(f"must be less than or equal to {MAX_SYNC_WAIT}")
    return parsed


def tcp_port(value: str) -> int:
    parsed = positive_int(value)
    if parsed > 65535:
        raise argparse.ArgumentTypeError("must be less than or equal to 65535")
    return parsed


def output_path(value: str) -> str:
    """Refuse an empty output path, which would otherwise mean the working directory."""

    if not value:
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def _workspace_request(value: str) -> str:
    from .workspace import request_argument

    return request_argument(value)


def read_private_input_file(path: str, *, label: str) -> str:
    return read_bounded_utf8_file(
        path,
        label=label,
        max_bytes=private_mod.MAX_INPUT_BYTES,
    )


# Command highlights for the splash screen, paired into two columns when the
# terminal is wide enough. The grouped full reference is `help`.
SPLASH_COMMANDS = [
    ("notesctl recent --limit 5", "Recent notes", 'notesctl search "text"', "Search notes"),
    ("notesctl pinned --limit 10", "Pinned notes", "notesctl tags", "Tags"),
    ("notesctl folders", "Folders", "notesctl stats", "Library stats"),
    ("notesctl doctor", "Setup summary", "notesctl doctor --verbose", "Full report"),
    ("notesctl onboard", "Open setup", "notesctl capabilities", "Feature support"),
    ("notesctl mcp install", "Connect AI apps", "notesctl mcp serve", "Local MCP server"),
]


def _splash_columns() -> int:
    try:
        return max(40, shutil.get_terminal_size(fallback=(80, 24)).columns)
    except (OSError, ValueError):
        return 80


def _print_splash_text(text: str, *, columns: int, indent: str = "  ") -> None:
    width = max(20, columns - len(indent))
    for line in textwrap.wrap(text, width=width) or [""]:
        print(C.dim(f"{indent}{line}"))


def _print_splash_command(command: str, description: str, *, columns: int) -> None:
    indent = "    "
    available = max(20, columns - len(indent))
    if len(command) + 2 + len(description) <= available:
        print(f"{indent}{C.bold(command)}  {C.dim(description)}")
        return
    print(f"{indent}{C.bold(command)}")
    _print_splash_text(description, columns=columns, indent="      ")


def _clip_splash_text(value: object, width: int) -> str:
    return clip_to_width(" ".join(safe_table_cell(value).split()), width)


def _splash_modified(value: object) -> str:
    if value is None:
        return "unknown"
    text = safe_display(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
    except (ValueError, OSError):
        return _clip_splash_text(text or "unknown", 16)
    today = datetime.now().astimezone().date()
    if parsed.date() == today:
        return f"today {parsed:%H:%M}"
    if (today - parsed.date()).days == 1:
        return f"yesterday {parsed:%H:%M}"
    if parsed.year == today.year:
        return f"{parsed:%b %d %H:%M}"
    return f"{parsed:%Y-%m-%d}"


def _print_splash_recent(
    notes: list[dict],
    *,
    columns: int,
    unavailable: bool,
) -> None:
    if unavailable:
        print(C.bold("  Recently Edited:"))
        print(C.dim("    Unavailable — run notesctl doctor."))
        print()
        return
    visible_notes = notes[:5]
    print(C.bold(f"  Recently Edited ({len(visible_notes)}):"))
    if not notes:
        print(C.dim("    No notes found."))
        print()
        return
    # Pad IDs to the widest one so the titles line up.
    identifiers = [_clip_splash_text(f"#{note.get('id', '?')}", 8) for note in visible_notes]
    id_width = max(display_width(item) for item in identifiers)
    for note, identifier in zip(visible_notes, identifiers):
        identifier = pad_to_width(identifier, id_width)
        modified = _splash_modified(note.get("modified"))
        if columns >= 72:
            folder = _clip_splash_text(note.get("folder") or "—", 18)
            metadata = f"{folder} · {modified}"
        else:
            metadata = modified
        available = max(1, columns - 4)
        title_width = max(
            1,
            available
            - display_width(identifier)
            - display_width(metadata)
            - 4,
        )
        title = _clip_splash_text(note.get("title") or "(Untitled)", title_width)
        print(f"    {C.bold(identifier)}  {title}  {C.dim(metadata)}")
    print()


def _hosted_rows(argv: list[str], timeout: float) -> list[dict] | None:
    """Rows of one JSON list command run in the Capability Host, or None when it fails."""

    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
        exit_code = read_broker_mod.execute(argv, timeout=timeout)
    payload = json.loads(stdout.getvalue()) if exit_code == 0 else None
    if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
        return None
    return payload


def _load_splash_recent_notes(
    parser: argparse.ArgumentParser,
) -> tuple[list[dict], bool]:
    argv = ["recent", "--limit", "5", "--json", "--no-color"]
    recent_args = parser.parse_args(argv)
    _load_store()
    try:
        host_eligible = read_broker_mod.can_fallback_for_store(recent_args)
        if host_eligible and (
            read_broker_mod.force_requested() or read_broker_mod.routing_available()
        ):
            # The host reserves five seconds for returning the response. Give
            # this cosmetic read five additional seconds to execute.
            payload = _hosted_rows(argv, timeout=10.0)
            return ([], True) if payload is None else (payload[:5], False)
        with NotesStore() as store:
            return store.notes(limit=5), False
    except (json.JSONDecodeError, OSError, NotesStoreError, read_broker_mod.ReadBrokerError):
        return [], True


def _completion_rows(argv: list[str]) -> list[dict]:
    """Folders or notes for Tab: never an error, a long wait, or a permission question."""

    argv = [*argv, "--json", "--no-color"]
    if read_broker_mod.can_fallback_for_store(parse_command_line(argv)):
        # Two seconds to run, plus the five the host keeps for its answer.
        return (_hosted_rows(argv, timeout=7.0) or []) if read_broker_mod.routing_available() else []
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
        exit_code = _main(argv)
    return json.loads(stdout.getvalue()) if exit_code == 0 else []


def _answer_completion(argv: list[str]) -> int:
    """Answer one Tab press from the script that `completion` prints. Silent when anything fails."""

    from .shell_completion import SHELLS, answer

    if argv and argv[0] in SHELLS:
        with contextlib.suppress(Exception):
            print(answer(argv[0], argv[1:], shared_parser(), _completion_rows))
    return 0


def show_splash(
    recent_notes: list[dict] | None = None,
    *,
    recent_unavailable: bool = False,
) -> None:
    columns = _splash_columns()
    left_width = max(len(row[0]) for row in SPLASH_COMMANDS)
    desc_width = max(len(row[1]) for row in SPLASH_COMMANDS)
    right_width = max(len(row[2]) for row in SPLASH_COMMANDS)
    right_desc_width = max(len(row[3]) for row in SPLASH_COMMANDS)
    paired_width = (
        4 + left_width + 2 + desc_width + 2 + right_width + 2 + right_desc_width
    )
    print()
    if columns >= max(len(line) for line in LOGO_LINES) + 2:
        for line, color in zip(LOGO_LINES, NOTES_YELLOW):
            print("  " + C.rgb(*color, line))
    else:
        print("  " + C.rgb(*NOTES_YELLOW[0], "NOTESCTL"))
    print()
    _print_splash_text(
        f"v{VERSION} — Power-user Apple Notes CLI for humans and agents",
        columns=columns,
    )
    print()
    print(C.bold("  Commands:"))
    if paired_width <= columns:
        for left, left_help, right, right_help in SPLASH_COMMANDS:
            print(
                "    "
                f"{C.bold(f'{left:<{left_width}}')}  "
                f"{C.dim(f'{left_help:<{desc_width}}')}  "
                f"{C.bold(f'{right:<{right_width}}')}  "
                f"{C.dim(right_help)}"
            )
    else:
        for left, left_help, right, right_help in SPLASH_COMMANDS:
            for command, description in ((left, left_help), (right, right_help)):
                _print_splash_command(
                    command,
                    description,
                    columns=columns,
                )
    print()
    if paired_width <= columns:
        _print_splash_text(
            "notesctl help             every command, grouped     "
            "(also: notesctl --help)",
            columns=columns,
        )
        _print_splash_text(
            "notesctl help <command>   flags and examples for one command",
            columns=columns,
        )
    else:
        print(f"  {C.dim('More:')} {C.bold('notesctl help [command]')}")
    print()
    if recent_notes is not None:
        _print_splash_recent(
            recent_notes,
            columns=columns,
            unavailable=recent_unavailable,
        )


class _UnbuiltParser:
    """Stands in for the parser of a command that this run does not use."""

    _actions = ()

    def __getattr__(self, _name: str) -> Callable[..., _UnbuiltParser]:
        return lambda *_args, **_kwargs: self


def build_parser(only: str | None = None) -> argparse.ArgumentParser:
    """Build the whole command line, or with `only` just that one command."""

    parser = GroupedHelpParser(
        prog="notesctl",
        description="Read, search, export, and edit Apple Notes from the command line.",
        epilog=(
            "Start here:\n"
            "  notesctl onboard         grant permissions once, then connect AI apps\n"
            "  notesctl mcp install     connect Claude, Codex, Grok Build, and other AI apps\n"
            "  notesctl doctor          show a setup summary or add --verbose for details\n"
            "  notesctl capabilities    check deep-write and per-feature support\n"
            "  notesctl help COMMAND    flags, notes, and examples for one command\n"
            "\n"
            + help_epilog(
                notes=(
                    "--json, --format, --no-color, and --private work before or after COMMAND.",
                    "Reads take a numeric note ID or a note UUID. Writes through Notes.app "
                    "take a Notes Automation ID. Deep writes take a note UUID.",
                    "create, import-markdown, move, delete, and mkfolder become deep writes "
                    "with --private. compose, paragraph-link, and transcribe --stored are deep without it.",
                    "Folder identifiers come from folders --json and are not always UUIDs "
                    "(for example DefaultFolder-CloudKit).",
                    "Commands that have --dry-run change an existing note in two steps: "
                    "--dry-run, then the same command with --if-revision <revisionBefore>. "
                    "Smaller changes, such as pin, add-tag, and check, write at once.",
                    SYNC_RECEIPT_NOTE,
                    "After a write timeout, including broker_command_timeout, inspect Notes "
                    "before retrying: the write may have finished. broker_busy and "
                    "broker_request_expired mean nothing ran.",
                    "Protected commands run in the signed NotesCTL Capability Host, which "
                    "holds the macOS permissions.",
                    COMPATIBILITY_SUMMARY,
                ),
                examples=(
                    "notesctl recent --limit 10 --json",
                    "notesctl show 1234 --markdown",
                    "notesctl search --query 'folder:\"Work\" AND has:attachment' --json",
                    "notesctl create --title \"Meeting notes\" --body \"Agenda\" --folder Work",
                    "notesctl --private edit <NOTE_UUID> --old 'iOS 26' --new 'iOS 27' \\\n"
                    "  --dry-run --json",
                ),
            )
        ),
        formatter_class=HelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"notesctl {VERSION}")
    parser.add_argument("--json", action="store_true", help="JSON output; overrides --format")
    parser.add_argument("--format", choices=["plain", "table", "json"], default="plain", help="Output format")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI color")
    parser.add_argument(
        "--private",
        action="store_true",
        help="Use the deep-write route (NotesShared) on commands that have one",
    )
    # The Capability Host prints tables but can't see the caller's terminal, so
    # _run_in_host passes this on. Not meant to be typed.
    parser.add_argument("--apple-terminal", action="store_true", help=argparse.SUPPRESS)
    # Subcommands must stay plain ArgumentParsers; GroupedHelpParser's custom
    # format_help only makes sense for the top-level command reference.
    sub = parser.add_subparsers(
        dest="command",
        metavar="COMMAND",
        parser_class=SuggestingArgumentParser,
    )

    def command_parser(
        name: str,
        *,
        help: str,
        description: str | None = None,
        epilog: str | None = None,
    ) -> argparse.ArgumentParser:
        if only not in (None, name):
            return _UnbuiltParser()
        return sub.add_parser(
            name,
            help=help,
            description=description or help,
            epilog=epilog,
            formatter_class=HelpFormatter,
        )

    def add_output_flags(command_parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        command_parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="JSON output; overrides --format",
        )
        command_parser.add_argument(
            "--format",
            choices=["plain", "table", "json"],
            default=argparse.SUPPRESS,
            help="Output format (default: plain)",
        )
        command_parser.add_argument(
            "--no-color",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Disable ANSI color",
        )
        command_parser.add_argument(
            "--private",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Use the deep-write route (NotesShared)",
        )
        return command_parser

    def add_word_counts(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument(
            "--word-counts",
            action="store_true",
            help="Add wordCount and charCount to each row (decodes every returned body)",
        )

    def add_write_timeout(
        command_parser: argparse.ArgumentParser,
        *,
        private_supported: bool = False,
        link_previews: bool = False,
    ) -> None:
        default = None if private_supported or link_previews else PUBLIC_WRITE_DEFAULT_TIMEOUT
        if link_previews:
            default_help = (
                f" Default: {private_mod.DEFAULT_TIMEOUT}, or "
                f"{private_mod.DEFAULT_TIMEOUT + private_mod.LINK_PREVIEW_BUDGET_SECONDS} "
                "when the write adds rich link cards."
            )
        elif private_supported:
            default_help = (
                f" Default: {PUBLIC_WRITE_DEFAULT_TIMEOUT}, or "
                f"{private_mod.DEFAULT_TIMEOUT} with --private."
            )
        else:
            default_help = ""
        command_parser.add_argument(
            "--timeout",
            type=public_timeout,
            default=default,
            help=(
                "Seconds to wait (1-120). After a timeout, inspect Notes before retrying: "
                f"the write may still finish.{default_help}"
            ),
        )

    def add_scope_guard_flags(
        command_parser: argparse.ArgumentParser,
        *,
        direct_note: bool = False,
    ) -> None:
        command_parser.add_argument(
            "--scope-guard",
            metavar="JSON",
            help=(
                "Write only if this scope holds: notes (identifier, expectedFolderIdentifier), "
                "folders, forbiddenFolderIdentifiers; folder identifiers from folders --json"
            ),
        )
        if direct_note:
            command_parser.add_argument(
                "--if-folder-identifier",
                metavar="IDENTIFIER",
                help=(
                    "Write only if the note is still in this folder (identifier from "
                    "folders --json); not with --scope-guard"
                ),
            )

    # --- Read commands ---
    add_output_flags(command_parser("accounts", help="List Notes accounts"))
    p_folders = add_output_flags(command_parser("folders", help="List folders and smart folders"))
    p_folders.add_argument("--include-deleted", action="store_true", help="Include folders marked for deletion, not yet downloaded, or hidden by Notes")
    p_folders.add_argument("--tree", action="store_true", help="Render folders as a nested hierarchy")
    add_output_flags(command_parser("folder-tree", help="Show folders as a nested hierarchy"))

    notes_epilog = help_epilog(
        notes=(
            "--since is for browsing: newest first, and not a page cursor. If a batch "
            "fills --limit, repeat the same value with a larger limit.",
            "--changed-after is for paging: oldest first. Pass start, then the last "
            "row's changeCursor; an empty page means you are caught up. It cannot be "
            "combined with --since.",
            "A cursor is a position in this Mac's store, not proof that iCloud "
            "finished syncing.",
        ),
        examples=(
            "notesctl notes --limit 10",
            "notesctl notes --folder Work --since 2026-08-01 --json",
            "notesctl notes --changed-after start --limit 100 --json",
        ),
    )
    for listing_name, listing_help in (
        ("notes", "List notes by modification date"),
        ("recent", "List notes by modification date (alias of notes)"),
    ):
        p_listing = add_output_flags(
            command_parser(
                listing_name,
                help=listing_help,
                epilog=notes_epilog.replace("notesctl notes", f"notesctl {listing_name}"),
            )
        )
        p_listing.add_argument("--limit", type=positive_int, default=25, help="Maximum notes to return")
        p_listing.add_argument("--folder", help="Folder name, identifier, or numeric folder ID")
        p_listing.add_argument(
            "--include-deleted",
            action="store_true",
            help="Include Recently Deleted and tombstoned notes",
        )
        p_listing.add_argument(
            "--since",
            help=(
                "Only notes modified after an ISO-8601 date or datetime (local time "
                "unless it has an offset) or a row's modifiedCheckpoint"
            ),
        )
        p_listing.add_argument(
            "--changed-after",
            metavar="CURSOR",
            help=(
                "Page oldest first from start, a row's changeCursor, a "
                "modifiedCheckpoint, or an ISO-8601 date or datetime"
            ),
        )
        add_word_counts(p_listing)
    p_pinned = add_output_flags(command_parser("pinned", help="List pinned notes"))
    p_pinned.add_argument("--limit", type=positive_int, default=100, help="Maximum pinned notes to return")
    add_word_counts(p_pinned)

    p_show = add_output_flags(
        command_parser(
            "show",
            help="Show one note by numeric ID or UUID",
            description="Show one note: its text, blocks, links, tags, and attachments.",
            epilog=help_epilog(
                examples=(
                    "notesctl show 1234 --markdown",
                    "notesctl show <NOTE_UUID> --json",
                ),
            ),
        )
    )
    p_show.add_argument("note_id", help="Numeric NotesCTL ID or Notes UUID")
    p_show.add_argument("--markdown", action="store_true", help="Print the body as Markdown; --json takes precedence")
    p_show.add_argument("--wrap", type=non_negative_int, default=0, help="Wrap plain or Markdown output at N columns (0 = no wrap)")

    search_epilog = (
        help_epilog(
            notes=(
                "Use TERM or --query, not both. TERM is a case-insensitive substring "
                "match on titles and bodies.",
                "Both modes scan the 5,000 most recent notes, after --folder, and skip "
                "Recently Deleted. Raise the cap with --scan-limit or --all; --report "
                "shows what was covered.",
                "A query holds at most 256 tokens and 64 levels of parentheses.",
            ),
        )
        + "\n\n"
        "Query syntax (--query):\n"
        "  Fields    title: body: text: folder: account: tag:\n"
        "  Content   has:link|attachment|checklist|drawing\n"
        "            has:image|video|audio|pdf|url|scan|map|table\n"
        "            checklist:done (all checked)  checklist:open (any open)\n"
        "  State     pinned  locked  shared  quicknote\n"
        "  Compare   words:>250  created:>=2026-07-01  modified:<2026-08\n"
        "  Logic     AND (or a space)  OR  NOT or -  ( )  \"quoted phrase\"\n\n"
        + help_epilog(
            examples=(
                "notesctl search release --folder Work --json",
                "notesctl search --query \\\n"
                "  'folder:\"Work\" AND (tag:release OR pinned) AND NOT locked' --json",
                "notesctl search --query 'modified:>=2026-07-01 has:attachment' --all --report",
            ),
        )
    )
    p_search = add_output_flags(
        command_parser(
            "search",
            help="Search notes by text or with a Boolean query",
            description="Search notes by a text TERM, or by a Boolean expression passed to --query.",
            epilog=search_epilog,
        )
    )
    p_search.add_argument("query", nargs="?", help="Text to find (case-insensitive substring)")
    p_search.add_argument("--query", "-q", dest="structured_query", help="Boolean query; see the syntax below")
    p_search.add_argument("--limit", type=positive_int, default=25, help="Maximum matches to return")
    p_search.add_argument("--folder", help="Restrict search to a folder name, identifier, or numeric ID")
    p_search.add_argument("--scan-limit", type=non_negative_int, default=5000, help="Most recent notes to scan (0-10000)")
    p_search.add_argument("--all", action="store_true", help="Scan up to 10,000 notes")
    p_search.add_argument("--report", action="store_true", help="Return notes plus scan coverage, warnings, and sync observations as one JSON object")
    add_word_counts(p_search)

    p_attach = add_output_flags(
        command_parser(
            "attachments",
            help="List attachments",
            description="List attachments, for the whole library or one note.",
            epilog=help_epilog(
                notes=(
                    "Each row reports paths (every file on disk), assetPaths (the "
                    "attachment's own files), and previewPath (Notes' thumbnail).",
                    "--first-image returns the lead visual: the first image in body order, "
                    "or the first scan or drawing when the note has no image.",
                    "--export-dir never replaces a file; name collisions get -2, -3, and so "
                    "on. Check exportedKind: preview means you got the thumbnail, not the "
                    "original.",
                ),
                examples=(
                    "notesctl attachments --note-id 1234 --json",
                    "notesctl attachments --note-id 1234 --first-image --export-dir ./hero",
                ),
            ),
        )
    )
    p_attach.add_argument("--note-id", help="Restrict to one note (numeric ID or UUID)")
    p_attach.add_argument(
        "--first-image",
        action="store_true",
        help="With --note-id: return only the note's lead visual, or null",
    )
    p_attach.add_argument(
        "--export-dir",
        type=output_path,
        metavar="DIR",
        help="Copy attachment files into DIR, which must not be a symlink",
    )

    add_output_flags(command_parser("smart-folders", help="List smart folders with decoded filters"))
    add_output_flags(command_parser("tags", help="List hashtags detected by Notes"))
    add_output_flags(command_parser("stats", help="Show store statistics"))

    p_links = add_output_flags(
        command_parser(
            "links",
            help="List inline, card, note, and section links",
            description="List inline, card, note, and section links in one note, or across an account or folder.",
            epilog=help_epilog(
                notes=(
                    "--note-id cannot be combined with --account, --folder, or "
                    "--include-inline.",
                ),
                examples=("notesctl links --note-id 1234 --json",),
            ),
        )
    )
    p_links.add_argument("--note-id", help="Restrict to one note (numeric ID or UUID)")
    p_links.add_argument("--account", help="Restrict to an account name or identifier")
    p_links.add_argument("--folder", help="Restrict to a folder name, identifier, or numeric ID")
    p_links.add_argument("--include-inline", action="store_true", help="Also scan note bodies for inline links (slower)")

    p_quick = add_output_flags(command_parser("quick-notes", help="List Quick Notes"))
    p_quick.add_argument("--limit", type=positive_int, default=100, help="Maximum notes to return")
    add_word_counts(p_quick)
    p_trash = add_output_flags(command_parser("trash", help="List notes in Recently Deleted"))
    p_trash.add_argument("--limit", type=positive_int, default=100, help="Maximum notes to return")
    p_trash.add_argument(
        "--all",
        action="store_true",
        help="Include tombstoned notes pending permanent deletion (hidden in Notes.app)",
    )
    add_output_flags(command_parser("locked", help="List password-protected notes (metadata only)"))

    p_open = add_output_flags(
        command_parser(
            "open",
            help="Print a note's applenotes:// link, or open it in Notes.app",
            description="Print a note's applenotes:// link. --launch opens the note in Notes.app.",
        )
    )
    p_open.add_argument("note_id", help="Numeric NotesCTL ID or Notes UUID")
    p_open.add_argument("--launch", action="store_true", help="Open the note in Notes.app")

    add_output_flags(command_parser("selection", help="Read the notes selected in Notes.app (never launches it)"))
    add_output_flags(command_parser("default-location", help="Read Notes.app's default account and folder (never launches it)"))
    p_sync_status = add_output_flags(command_parser(
        "sync-status",
        help="Read local sync state for all notes, one note, or one write",
        description=(
            "Read the local sync counters without starting a sync. Alone, it counts what waits "
            "for upload in the whole library. With --note or --receipt, it reports one note or "
            "one guarded deep write."
        ),
        epilog=help_epilog(
            notes=(
                "saved_locally: the note's account does not sync with iCloud. pending: the "
                "change waits for upload. upload_observed: this Mac recorded that iCloud has "
                "it. unknown: this Mac can't tell. reason says why.",
                "upload_observed does not mean another device has the change.",
                "--wait keeps checking while the state is pending, and returns timedOut: true "
                "if it still is. It never opens or restarts Notes.app. Other NotesCTL commands "
                "wait until it ends.",
                "syncReceipt comes from compose, edit, and --private import-markdown, move, and "
                f"delete run with --if-revision. Every reason is listed under 'Sync status for one note' in {COMMANDS_DOC}.",
            ),
            examples=(
                "notesctl sync-status --json",
                "notesctl sync-status --note <NOTE_UUID> --json",
                "notesctl sync-status --receipt <syncReceipt> --wait 20 --json",
            ),
        ),
    ))
    sync_target = p_sync_status.add_mutually_exclusive_group()
    sync_target.add_argument("--note", dest="note_id", metavar="NOTE", help="Report one note, by numeric NotesCTL ID or Notes UUID")
    sync_target.add_argument("--receipt", help="Report one guarded deep write, by the syncReceipt it returned")
    p_sync_status.add_argument(
        "--wait", type=sync_wait, metavar="SECONDS",
        help=f"With --note or --receipt: wait up to this long (0-{MAX_SYNC_WAIT}) while the state is pending",
    )
    p_reveal = add_output_flags(command_parser("reveal", help="Show a note, folder, account, or attachment in Notes.app"))
    p_reveal.add_argument("identifier", help="Numeric NotesCTL ID or exact native identifier")
    p_reveal.add_argument("--kind", choices=["note", "folder", "account", "attachment"], default="note", help="Object kind (default: note)")
    p_reveal.add_argument("--note", dest="note_id", help="Note that holds the attachment; required with --kind attachment")
    p_reveal.add_argument("--separately", action="store_true", help="Ask Notes.app for a separate window")
    p_fetch = add_output_flags(
        command_parser(
            "fetch-attachment",
            help="Return one attachment's original bytes as base64 with SHA-256",
            description=(
                "Return one downloaded attachment's original bytes as base64 JSON, with its "
                "size and SHA-256."
            ),
            epilog=help_epilog(
                notes=("It never returns a preview in place of the original.",),
                examples=("notesctl fetch-attachment <NOTE_UUID> <ATTACHMENT_UUID> --json",),
            ),
        )
    )
    p_fetch.add_argument("note_id", help="Numeric NotesCTL note ID or Notes UUID")
    p_fetch.add_argument("attachment_identifier", help="Attachment UUID (identifier) from attachments --json")
    p_fetch.add_argument("--max-bytes", type=positive_int, default=8 * 1024 * 1024, help="Size limit in bytes; at most 25 MiB (26214400)")

    p_table = add_output_flags(command_parser("table", help="Decode a note's tables as Markdown or JSON"))
    p_table.add_argument("note_id", help="Numeric NotesCTL ID or Notes UUID")
    p_drawing = add_output_flags(
        command_parser(
            "drawing",
            help="Decode classic PencilKit drawings as JSON or SVG",
            description="Decode classic com.apple.drawing.2 strokes. For newer Paper drawings, use paper.",
        )
    )
    p_drawing.add_argument("note_id", help="Numeric NotesCTL ID or Notes UUID")
    p_drawing.add_argument("--svg", action="store_true", help="Render decoded strokes as SVG")

    paper_epilog = help_epilog(
        notes=(
            "Reads take a numeric ID or UUID, and at most one of --svg and --png. On "
            "macOS 26 a read returns Notes' raster fallback, sometimes with strokes; "
            "full vector decoding needs macOS 27.",
            "--analyze-svg takes no NOTE_ID and no other option except --json, which "
            "lists requiredLosses. It reads no notes and changes nothing.",
            "Creating a drawing (--from-svg or --drawing-json, not both) needs macOS "
            "27, --private, and an existing note's UUID.",
            "Before --from-svg, analyze the same file. Pass its analysisDigest as "
            "--if-svg-analysis and one --allow-svg-loss per requiredLosses entry. A "
            "file with importable=false never writes.",
            "SVG becomes editable strokes, not a pixel-exact copy. For an exact "
            "picture, attach a PNG instead.",
            "SVG and JSON sources are regular non-symlink UTF-8 files of at most 1 "
            "MiB. In a normal install, --png never replaces an existing file.",
        ),
        examples=(
            "notesctl paper 42 --svg --json",
            "notesctl paper --analyze-svg ./drawing.svg --json",
            "notesctl --private paper <NOTE_UUID> --from-svg ./drawing.svg \\\n"
            "  --if-svg-analysis <analysisDigest> --json",
        ),
    )
    p_paper = add_output_flags(
        command_parser(
            "paper",
            help="Read Paper drawings, analyze an SVG file, or create a Paper drawing",
            description=(
                "Read a note's Paper drawings, analyze an SVG file, or create a Paper "
                "drawing from SVG or JSON."
            ),
            epilog=paper_epilog,
        )
    )
    p_paper.add_argument(
        "note_id",
        nargs="?",
        help="Numeric ID or UUID to read; note UUID to create; omit only with --analyze-svg",
    )
    p_paper.add_argument("--svg", action="store_true", help="Render the drawing as SVG (vector, or the raster fallback)")
    p_paper.add_argument(
        "--png",
        type=output_path,
        dest="png_out",
        metavar="PATH",
        help="Write the drawing as a PNG to this file",
    )
    p_paper.add_argument(
        "--analyze-svg",
        metavar="PATH",
        help="Analyze one SVG file and report whether and how it can be imported",
    )
    p_paper.add_argument(
        "--from-svg",
        dest="from_svg",
        metavar="PATH",
        help="Create a drawing from an SVG file (requires --private)",
    )
    p_paper.add_argument(
        "--drawing-json",
        dest="drawing_json",
        metavar="PATH",
        help="Create a drawing from a JSON spec; shapes are saved as strokes (requires --private)",
    )
    p_paper.add_argument(
        "--if-svg-analysis",
        metavar="DIGEST",
        help="With --from-svg: the analysisDigest from --analyze-svg; a changed file fails",
    )
    p_paper.add_argument(
        "--allow-svg-loss",
        action="append",
        choices=("geometry-approximation", "paint-approximation", "drop-content"),
        default=[],
        metavar="MODE",
        help=(
            "With --from-svg: accept geometry-approximation, paint-approximation, or "
            "drop-content; repeat for each requiredLosses entry"
        ),
    )
    add_scope_guard_flags(p_paper, direct_note=True)

    p_transcribe = add_output_flags(
        command_parser(
            "transcribe",
            help="Transcribe a note's audio, or read the transcript Notes stored",
            description=(
                "Transcribe a note's audio attachments on this Mac, or read the transcript "
                "Notes already stored."
            ),
            epilog=help_epilog(
                notes=(
                    "Transcribing needs macOS 26 or later and the Speech Recognition "
                    "permission. It runs offline, but the first use of a language may "
                    "download Apple's speech model.",
                    "--stored only reads Notes' own transcript and needs no --private.",
                ),
                examples=(
                    "notesctl transcribe 1234 --locale it-IT --json",
                    "notesctl transcribe 1234 --stored --json",
                ),
            ),
        )
    )
    p_transcribe.add_argument("note_id", help="Numeric NotesCTL ID or Notes UUID")
    p_transcribe.add_argument("--locale", default="en-US", help="Language to transcribe in")
    p_transcribe.add_argument(
        "--stored",
        action="store_true",
        help="Read the transcript Notes already made instead of transcribing",
    )

    export_epilog = help_epilog(
        notes=(
            "JSON is the default; a template implies Markdown. Markdown and HTML go "
            "to standard output unless --output is given.",
            "A folder export is one file, not one file per note. import-markdown "
            "reads it back as a single note.",
            "In a normal install, where the Capability Host runs the command, "
            "--output never replaces a file: choose a new path or remove the old one. "
            "A failed export can leave new files behind.",
            "HTML embeds assets of up to 10 MiB each. --no-embed-assets copies them "
            "to <output-stem>.assets, or to --assets-dir.",
            "With a template and no --output, pass --assets-dir to save generated "
            "drawings.",
            "If the result is too large to return (broker_output_too_large), export "
            "less with --limit or --note, or write to --output.",
        ),
        examples=(
            "notesctl export --note <NOTE_ID> --template standard-markdown",
            "notesctl export --folder Notes --template editorial --output notes.md",
            "notesctl export --folder Notes --export-format html --output notes.html",
        ),
    )
    p_export = add_output_flags(
        command_parser(
            "export",
            help="Export notes as JSON, Markdown, or HTML",
            description="Export one note or a folder as JSON, Markdown, or HTML.",
            epilog=export_epilog,
        )
    )
    p_export.add_argument("--folder", help="Folder name, identifier, or numeric folder ID")
    p_export.add_argument("--note", dest="note_id", help="Export one note by numeric NotesCTL ID or Notes UUID")
    p_export.add_argument("--limit", type=non_negative_int, default=1000, help="Maximum notes to export (0 exports none); not used with --note")
    p_export.add_argument("--export-format", choices=["json", "markdown", "html"], default=None, help="Export rendering (default: JSON, or Markdown when a template is supplied)")
    p_export.add_argument(
        "--output",
        type=output_path,
        metavar="PATH",
        help="Write Markdown or HTML to this file",
    )
    p_export.add_argument(
        "--no-header",
        action="store_true",
        help="Markdown without a template: leave out the ID, folder, and date lines above each note",
    )
    p_export.add_argument(
        "--no-embed-assets",
        action="store_true",
        help="HTML with --output: copy assets to a sidecar folder instead of embedding them",
    )
    p_export.add_argument(
        "--template",
        help="Saved template name, or the built-in standard-markdown",
    )
    p_export.add_argument(
        "--template-file",
        metavar="PATH",
        help="Template JSON file (UTF-8, up to 256 KiB, not a symlink), or - for stdin",
    )
    p_export.add_argument(
        "--assets-dir",
        type=output_path,
        metavar="DIR",
        help="Folder for the assets of templated Markdown or non-embedded HTML",
    )

    # --- Markdown export templates ---
    template_epilog = help_epilog(
        notes=(
            "standard-markdown is built in. Saved templates live in "
            "~/Library/Application Support/NotesCTL/templates.",
            "Use one with notesctl export --template NAME.",
        ),
        examples=(
            "notesctl template editor",
            "notesctl template show standard-markdown --json",
            "notesctl template save editorial --file template.json --json",
        ),
    )
    p_template = add_output_flags(
        command_parser(
            "template",
            help="Manage Markdown export templates",
            description="List, show, validate, save, delete, or visually edit Markdown export templates.",
            epilog=template_epilog,
        )
    )
    template_sub = p_template.add_subparsers(
        dest="template_action",
        metavar="ACTION",
        required=True,
        help="Template action",
        parser_class=SuggestingArgumentParser,
    )

    def template_action_parser(name: str, help_text: str, *, epilog: str) -> argparse.ArgumentParser:
        action_parser = template_sub.add_parser(
            name,
            help=help_text,
            description=help_text,
            epilog=epilog,
            formatter_class=HelpFormatter,
        )
        return add_output_flags(action_parser)

    template_action_parser(
        "list",
        "List saved Markdown templates",
        epilog=help_epilog(
            notes=("The built-in standard-markdown is always available and is not listed.",),
            examples=("notesctl template list --json",),
        ),
    )

    p_template_show = template_action_parser(
        "show",
        "Print a saved or built-in template as portable JSON",
        epilog=help_epilog(examples=("notesctl template show standard-markdown",)),
    )
    p_template_show.add_argument("name", help="Saved template name or standard-markdown")

    p_template_validate = template_action_parser(
        "validate",
        "Validate a saved or built-in template, a JSON file, or stdin",
        epilog=help_epilog(
            notes=("Give NAME or --file, or pipe JSON to stdin. It reads no notes.",),
            examples=(
                "notesctl template validate --file template.json --json",
                "cat template.json | notesctl template validate --json",
            ),
        ),
    )
    p_template_validate.add_argument("name", nargs="?", help="Saved template name or standard-markdown")
    p_template_validate.add_argument(
        "--file",
        metavar="PATH",
        help="Template JSON file (UTF-8, up to 256 KiB, not a symlink), or - for stdin",
    )

    p_template_save = template_action_parser(
        "save",
        "Validate and save a custom template",
        epilog=help_epilog(
            notes=(
                "The name standard-markdown is reserved. Replacing a saved template "
                "needs --force.",
            ),
            examples=(
                "notesctl template save editorial --file template.json --json",
                "cat template.json | notesctl template save editorial --force --json",
            ),
        ),
    )
    p_template_save.add_argument("name", help="Lowercase template slug")
    p_template_save.add_argument(
        "--file",
        metavar="PATH",
        help=(
            "Template JSON file (UTF-8, up to 256 KiB, not a symlink); use - or omit "
            "it to read stdin"
        ),
    )
    p_template_save.add_argument("--force", action="store_true", help="Replace an existing template")

    p_template_delete = template_action_parser(
        "delete",
        "Delete one saved custom template",
        epilog=help_epilog(
            notes=("The built-in standard-markdown cannot be deleted.",),
            examples=("notesctl template delete editorial --json",),
        ),
    )
    p_template_delete.add_argument("name", help="Saved custom template name")

    p_template_editor = template_action_parser(
        "editor",
        "Open the visual template editor, or print the always-on editor's URL",
        epilog=help_epilog(
            notes=(
                "The editor serves on this Mac only, opens a tokenized URL in your "
                "browser, and stops after --idle-timeout. With no source it starts "
                "from standard-markdown.",
                "--tailnet also serves this run to your own tailnet over HTTPS until it "
                "exits. It never uses Funnel, so it is never public.",
                "--service-url starts nothing. It prints the URL of the always-on "
                "editor, which notesctl config set tailnet.auto-serve true turns on. "
                "With --template, the URL opens that saved template. The URL is a "
                "credential.",
                "While tailnet.auto-serve is on, a one-off --tailnet run needs a "
                "different --tailnet-port.",
            ),
            examples=(
                "notesctl template editor --template editorial",
                "notesctl template editor --no-open --json",
                "notesctl template editor --service-url",
                "notesctl template editor --service-url --template editorial",
            ),
        ),
    )
    p_template_editor.add_argument(
        "--template",
        dest="editor_template",
        help="Open a saved template or built-in standard-markdown",
    )
    p_template_editor.add_argument(
        "--file",
        metavar="PATH",
        help="Template JSON file (UTF-8, up to 256 KiB, not a symlink), or - for stdin",
    )
    p_template_editor.add_argument("--port", type=non_negative_int, default=0, help="Loopback port (0 chooses a free port)")
    p_template_editor.add_argument("--no-open", action="store_true", help="Print the editor URL without opening a browser")
    p_template_editor.add_argument("--idle-timeout", type=non_negative_int, default=1800, help="Stop after this many idle seconds (0 disables)")
    p_template_editor.add_argument(
        "--tailnet",
        action="store_true",
        help="Also publish this run on your tailnet over HTTPS, then withdraw it on exit",
    )
    p_template_editor.add_argument(
        "--tailnet-port",
        type=tcp_port,
        default=None,
        help="Tailnet HTTPS port (1-65535, except 443); requires --tailnet (default: the tailnet.editor-port preference)",
    )
    p_template_editor.add_argument(
        "--service-url",
        action="store_true",
        help=(
            "Print the always-on editor's tokenized URL and exit; not with --file, "
            "--tailnet, or --tailnet-port"
        ),
    )

    # --- Preferences ---
    p_config = add_output_flags(
        command_parser(
            "config",
            help="Read or change NotesCTL preferences",
            description="Read or change NotesCTL preferences.",
            epilog=help_epilog(
                notes=(
                    "Preferences live in ~/Library/Application "
                    "Support/NotesCTL/preferences.json. Setting or unsetting a tailnet.* "
                    "preference also starts or stops its background service: read "
                    "applied.status in the result. Other preferences are only saved.",
                    "tailnet.auto-serve serves the template editor to your own tailnet "
                    "over HTTPS (Tailscale Serve, never Funnel) and starts the "
                    "paragraph-link resolver when it is ready. Turning it off stops the "
                    "editor only; paragraph-link disable stops the resolver.",
                    "mcp.run-writes defaults off. notesctl_run stays read-only unless you "
                    "set it true.",
                    "mcp.widget sets how AI apps show each tool result: full (the "
                    "default), compact (one line, with previews kept in full), or off. "
                    "Restart the AI app after changing it.",
                ),
                examples=(
                    "notesctl config list --json",
                    "notesctl config set tailnet.auto-serve true",
                    "notesctl config set mcp.widget compact",
                    "notesctl config status --json",
                ),
            ),
        )
    )
    config_sub = p_config.add_subparsers(
        dest="config_action",
        metavar="ACTION",
        required=True,
        help="Preference action",
        parser_class=SuggestingArgumentParser,
    )

    def config_action_parser(name: str, help_text: str, *, epilog: str) -> argparse.ArgumentParser:
        return add_output_flags(
            config_sub.add_parser(
                name,
                help=help_text,
                description=help_text,
                epilog=epilog,
                formatter_class=HelpFormatter,
            )
        )

    config_action_parser(
        "list",
        "List every preference with its value and origin",
        epilog="Example:\n  notesctl config list --json",
    )
    p_config_get = config_action_parser(
        "get",
        "Print one preference value",
        epilog="Example:\n  notesctl config get tailnet.auto-serve --json",
    )
    p_config_get.add_argument("name", help="Preference name")
    p_config_set = config_action_parser(
        "set",
        "Change one preference; a tailnet.* preference is also applied",
        epilog=(
            "Examples:\n  notesctl config set tailnet.auto-serve true --json\n"
            "  notesctl config set mcp.widget compact"
        ),
    )
    p_config_set.add_argument("name", help="Preference name")
    p_config_set.add_argument("value", help="New value")
    p_config_unset = config_action_parser(
        "unset",
        "Restore one preference to its default; a tailnet.* preference is also applied",
        epilog="Example:\n  notesctl config unset tailnet.editor-port --json",
    )
    p_config_unset.add_argument("name", help="Preference name")
    config_action_parser(
        "status",
        "Report the template editor service and the link resolver without changing them",
        epilog=help_epilog(
            notes=("It never prints a tokenized URL.",),
            examples=("notesctl config status --json",),
        ),
    )

    # --- Setup commands ---
    p_onboard = add_output_flags(
        command_parser(
            "onboard",
            help="Open setup: grant permissions once, then connect AI apps",
            description=(
                "Open the setup window: grant NotesCTL Capability Host its permissions, "
                "then connect your AI apps."
            ),
            epilog=help_epilog(
                notes=(
                    "The Capability Host needs Full Disk Access, Notes Automation, and "
                    "Speech Recognition, once. Terminals and AI apps need no grants of "
                    "their own.",
                    "On macOS 27.3 and later, Full Disk Access can be limited with Choose "
                    "Folders to the Notes folder, ~/Library/Group Containers/"
                    "group.com.apple.notes.",
                    "If you grant Full Disk Access while the host is running, click Check "
                    "Again or run notesctl permissions restart-host. After an update, "
                    "turn the switch off and on first.",
                ),
            ),
        )
    )
    p_onboard.add_argument(
        "--yes",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Connect detected AI apps without prompting",
    )
    doctor = add_output_flags(
        command_parser(
            "doctor",
            help="Check readiness and permissions (--verbose for details)",
            description="Show readiness, permissions, and one repair hint if needed.",
            epilog=help_epilog(
                notes=(
                    "The exit status and top-level status cover only the store schema. "
                    "Check capabilityHost.ready for reads and capabilityHost.fullReady "
                    "for both helpers and all permissions. Follow capabilityHost.hint if present.",
                    "An unknown permission (null in JSON) means the host couldn't check it. "
                    "Open Notes to check Automation. Use --verbose --json for features.<name>.available.",
                    f"Expected: Capability Host protocol {read_broker_mod.PROTOCOL_VERSION}; "
                    f"public protocol {bridge_mod.BRIDGE_PROTOCOL_VERSION} with "
                    f"{len(bridge_mod.REQUIRED_BRIDGE_ACTIONS)} actions; private protocol "
                    f"{private_mod.PRIVATE_PROTOCOL_VERSION} with "
                    f"{len(private_mod.REQUIRED_PRIVATE_ACTIONS)} actions. If one is stale, "
                    "rerun ./install.sh from the NotesCTL folder.",
                ),
                examples=("notesctl doctor --json", "notesctl doctor --verbose --json"),
            ),
        )
    )
    doctor.add_argument(
        "--verbose", action="store_true", help="Show the full report. Use --json for all fields."
    )
    add_output_flags(
        command_parser(
            "capabilities",
            help="Check deep-write and per-feature support",
            description="Check whether deep writes and each optional feature work on this Mac.",
            epilog=help_epilog(
                notes=(
                    "It changes nothing. Decide with features.<name>.available, not with "
                    "supportedActions, which lists what the helper protocol knows.",
                    "Features: coreDeepWrites, paragraphLinks, paperRasterRead, "
                    "paperSVGAnalysis, nativeTags, smartFolders, sectionLinkChips, "
                    "paperVectorDecode, paperAuthoring.",
                    f"It expects private protocol {private_mod.PRIVATE_PROTOCOL_VERSION} "
                    f"with {len(private_mod.REQUIRED_PRIVATE_ACTIONS)} actions.",
                    COMPATIBILITY_SUMMARY,
                ),
                examples=("notesctl capabilities --json",),
            ),
        )
    )
    p_perm = add_output_flags(
        command_parser(
            "permissions",
            help="Open permission setup, request or check permissions, or restart the host",
            description=(
                "Open the permission setup, request one permission, check the current "
                "state, or restart the Capability Host."
            ),
            epilog=help_epilog(
                notes=(
                    "Run restart-host after you grant or change Full Disk Access: macOS "
                    "applies it only to a newly started host.",
                ),
                examples=(
                    "notesctl permissions status --json",
                    "notesctl permissions restart-host --json",
                ),
            ),
        )
    )
    p_perm.add_argument(
        "target",
        choices=[
            "full-disk-access",
            "automation",
            "speech-recognition",
            "status",
            "restart-host",
        ],
        metavar="TARGET",
        help=(
            "full-disk-access (open setup), automation or speech-recognition (request "
            "it), status (check only), or restart-host"
        ),
    )

    p_helpcmd = add_output_flags(
        command_parser(
            "help",
            help="List every command, or show one command's flags and examples",
            description="List every command by group, or show one command's help.",
            epilog=help_epilog(
                examples=(
                    "notesctl help",
                    "notesctl help search",
                    "notesctl help paragraph-link create --json",
                ),
            ),
        )
    )
    p_helpcmd.add_argument(
        "topic",
        nargs="*",
        metavar="COMMAND",
        help="Command to show help for, such as search or template save",
    )

    p_completion = add_output_flags(
        command_parser(
            "completion",
            help="Print a tab-completion script for zsh, bash, or fish",
            description="Print a script that completes commands, flags, folder names, and note IDs with Tab.",
            epilog=help_epilog(
                notes=(
                    "zsh: add this line to ~/.zshrc, after compinit: source <(notesctl completion zsh)",
                    "bash: add this line to ~/.bash_profile: eval \"$(notesctl completion bash)\"",
                    "fish: save the script as ~/.config/fish/completions/notesctl.fish.",
                    "On each Tab the script asks the installed notesctl, so it stays right after an update.",
                ),
                examples=(
                    "source <(notesctl completion zsh)",
                    "notesctl completion fish > ~/.config/fish/completions/notesctl.fish",
                ),
            ),
        )
    )
    p_completion.add_argument("shell", nargs="?", choices=["zsh", "bash", "fish"], default="zsh", help="zsh, bash, or fish")

    # --- Write commands (public, via notesctl-bridge / osascript) ---
    p_create = add_output_flags(
        command_parser(
            "create",
            help="Create a note with a title and a plain-text body",
            description="Create a note with a title and a plain-text body.",
            epilog=help_epilog(
                notes=(
                    "By default Notes.app creates the note, and --folder is a folder name "
                    "that must match exactly one folder.",
                    "With --private the note is a deep write: --folder takes a name or an "
                    "exact identifier, and --account works.",
                    "It always creates a new note. For headings, checklists, links, or "
                    "attachments, use compose.",
                ),
                examples=(
                    "notesctl create --title \"Meeting notes\" --body \"Agenda\" --folder Work",
                    "notesctl --private create --title \"Draft\" \\\n"
                    "  --folder <FOLDER_IDENTIFIER> --json",
                ),
            ),
        )
    )
    p_create.add_argument("--title", required=True, help="Note title")
    p_create.add_argument("--body", default="", help="Plain text body")
    p_create.add_argument(
        "--folder",
        help="Folder name (public) or display name/exact identifier (--private)",
    )
    p_create.add_argument("--account", help="Account name or UUID (requires --private)")
    add_scope_guard_flags(p_create)
    add_write_timeout(p_create, private_supported=True)

    p_append = add_output_flags(
        command_parser(
            "append",
            help="Append plain text to a note",
            description="Append plain text to the end of a note through Notes.app.",
            epilog=help_epilog(
                notes=(
                    GUARDED_WRITE_NOTE,
                    "Target the note with --id (a Notes Automation ID). --title takes the "
                    "first note with that title and needs --unguarded.",
                    HTML_REWRITE_NOTE.format(mode="append"),
                ),
                examples=(
                    "notesctl append --id <AUTOMATION_ID> --text \"Follow up\" --dry-run --json",
                    "notesctl append --id <AUTOMATION_ID> --text \"Follow up\" \\\n"
                    "  --if-revision <revisionBefore> --json",
                ),
            ),
        )
    )
    p_append.add_argument("--text", required=True, help="Plain text to append")
    p_append.add_argument("--id", dest="note_ref", help="Notes automation ID of the target note")
    p_append.add_argument("--title", help="Match the first note with this title")
    add_write_timeout(p_append)

    p_move = add_output_flags(
        command_parser(
            "move",
            help="Move a note to a folder",
            description="Move a note to another folder.",
            epilog=help_epilog(
                notes=(
                    GUARDED_WRITE_NOTE,
                    SYNC_RECEIPT_NOTE,
                    "Takes a Notes Automation ID, or a note UUID with --private. A smart "
                    "folder cannot be the destination.",
                    "With --private --json, read folderDurability: stamped is good; "
                    "unverified means the move may not survive a sync, so move the note in "
                    "Notes.app instead.",
                ),
                examples=(
                    "notesctl move <AUTOMATION_ID> --folder Archive --dry-run --json",
                    "notesctl --private move <NOTE_UUID> --folder <FOLDER_IDENTIFIER> \\\n"
                    "  --if-revision <revisionBefore> --json",
                ),
            ),
        )
    )
    p_move.add_argument("note_ref", help="Notes Automation ID, or note UUID with --private")
    p_move.add_argument(
        "--folder",
        required=True,
        help="Target folder name (public) or display name/exact identifier (--private)",
    )
    add_scope_guard_flags(p_move, direct_note=True)
    add_write_timeout(p_move, private_supported=True)

    p_delete = add_output_flags(
        command_parser(
            "delete",
            help="Move a note to Recently Deleted",
            description="Move a note to Recently Deleted, where it can be recovered.",
            epilog=help_epilog(
                notes=(
                    GUARDED_WRITE_NOTE,
                    SYNC_RECEIPT_NOTE,
                    "Takes a Notes Automation ID, or a note UUID with --private. "
                    "--scope-guard, --if-folder-identifier, and the options marked "
                    "--private work only there.",
                    "A guarded --private delete needs a note without attachments. For a "
                    "note that has them, add --preserve-attachments in both steps.",
                    "--guard-note also requires a second note to be unchanged: pass the "
                    "dry run's guardRevisionBefore as --if-guard-revision. It does not "
                    "prove the two notes hold the same content.",
                ),
                examples=(
                    "notesctl delete <AUTOMATION_ID> --dry-run --json",
                    "notesctl --private delete <NOTE_UUID> --if-revision <revisionBefore> --json",
                    "notesctl --private delete <SOURCE_UUID> --if-revision <revisionBefore> \\\n"
                    "  --guard-note <TARGET_UUID> --if-guard-revision <guardRevisionBefore> \\\n"
                    "  --json",
                ),
            ),
        )
    )
    p_delete.add_argument("note_ref", help="Notes Automation ID, or note UUID with --private")
    p_delete.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan only; returns revisionBefore",
    )
    p_delete.add_argument(
        "--if-revision",
        help="Delete only if the note still matches this revisionBefore",
    )
    p_delete.add_argument(
        "--guard-note",
        help="--private: UUID of a second note that must be unchanged, active, and editable",
    )
    p_delete.add_argument(
        "--if-guard-revision",
        help="--private: the dry run's guardRevisionBefore; required to apply with --guard-note",
    )
    add_scope_guard_flags(p_delete, direct_note=True)
    add_write_timeout(p_delete, private_supported=True)

    p_mkfolder = add_output_flags(
        command_parser(
            "mkfolder",
            help="Create a folder",
            description="Create a folder, or with --private a subfolder.",
            epilog=help_epilog(
                notes=(
                    "--parent needs --private, and the parent must be an ordinary folder, "
                    "not a smart folder.",
                    "--private refuses a name a folder already has in the same place "
                    "with conflict, so retrying a create is safe.",
                    "With --private --json, read parentDurability (stamped is good; "
                    "unverified may not survive a sync) and warnings.",
                    "A running Notes.app shows a --private folder only after it "
                    "relaunches. With the user's permission, notesctl sync-push "
                    "--verify-folder <IDENTIFIER> relaunches it and confirms the folder.",
                ),
                examples=(
                    "notesctl mkfolder \"Projects\" --json",
                    "notesctl --private mkfolder \"2026\" --parent <FOLDER_IDENTIFIER> --json",
                ),
            ),
        )
    )
    p_mkfolder.add_argument("name", help="Folder name")
    p_mkfolder.add_argument("--account", help="Account name (public) or name/UUID (--private)")
    p_mkfolder.add_argument(
        "--parent",
        help="Parent folder display name or exact identifier (requires --private)",
    )
    add_scope_guard_flags(p_mkfolder)
    add_write_timeout(p_mkfolder, private_supported=True)

    p_sync_nudge = add_output_flags(
        command_parser(
            "sync-nudge",
            help="Wake Notes sync by creating and trashing a throwaway note",
            description=(
                "Create a throwaway note through Notes.app, then move it to Recently "
                "Deleted, to wake sync. It does not verify upload or download."
            ),
            epilog=help_epilog(
                notes=(
                    "Ask the user first: it creates a note in their account.",
                    "The note is never purged. Cleanup counts as verified only once the "
                    "note is seen in Recently Deleted.",
                    "If the Notes.app delete leaves the note active, NotesCTL may move "
                    "that exact note to Recently Deleted through the private helper.",
                ),
                examples=("notesctl sync-nudge --json",),
            ),
        )
    )
    p_sync_nudge.add_argument("--wait", type=non_negative_int, default=3, help="Seconds to wait after create before delete")
    add_write_timeout(p_sync_nudge)

    p_sync_push = add_output_flags(
        command_parser(
            "sync-push",
            help="Quit and relaunch Notes.app to start its launch-time sync",
            description=(
                "Quit and relaunch Notes.app so its launch-time sync picks up deep writes. "
                "It starts a sync; it does not verify upload."
            ),
            epilog=help_epilog(
                notes=(
                    "Ask the user first: it quits and relaunches Notes.app.",
                    "Success is status=scheduled, sweepStarted=true, uploadVerified=false. "
                    "Check the change on another device before you call it synced.",
                    "--verify-folder confirms that Notes.app shows a folder written by "
                    "--private mkfolder or rename. If it does not, status is "
                    "verification_failed and the exit code is 1.",
                ),
                examples=(
                    "notesctl sync-push --json",
                    "notesctl sync-push --verify-folder <FOLDER_IDENTIFIER> --json",
                ),
            ),
        )
    )
    p_sync_push.add_argument(
        "--verify-folder",
        dest="verify_folders",
        action="append",
        default=None,
        metavar="IDENTIFIER",
        help="Folder identifier (from folders --json) to look for in Notes.app after the relaunch; repeatable",
    )
    add_write_timeout(p_sync_push)

    p_prepend = add_output_flags(
        command_parser(
            "prepend",
            help="Insert plain text below a note's title",
            description="Insert plain text below a note's title through Notes.app.",
            epilog=help_epilog(
                notes=(
                    GUARDED_WRITE_NOTE,
                    "Target the note with --id (a Notes Automation ID). --title takes the "
                    "first note with that title and needs --unguarded.",
                    HTML_REWRITE_NOTE.format(mode="prepend"),
                ),
                examples=(
                    "notesctl prepend --id <AUTOMATION_ID> --text \"Updated\" --dry-run --json",
                    "notesctl prepend --id <AUTOMATION_ID> --text \"Updated\" \\\n"
                    "  --if-revision <revisionBefore> --json",
                ),
            ),
        )
    )
    p_prepend.add_argument("--text", required=True, help="Plain text to prepend")
    p_prepend.add_argument("--id", dest="note_ref", help="Notes automation ID of the target note")
    p_prepend.add_argument("--title", help="Match the first note with this title")
    add_write_timeout(p_prepend)

    import_epilog = help_epilog(
        notes=(
            "Give one input: --file, --text, or stdin (UTF-8, at most 1 MiB). The whole "
            "input becomes one note, even a folder export with --- separators.",
            "Creating (--title, --folder) always makes a new note, titled 'Imported "
            "note' by default. A first line that is exactly '# <title>' is dropped.",
            "Appending takes --append-to (a Notes Automation ID, or a note UUID with "
            "--private) or --append-title (first match, Notes.app only, needs "
            "--unguarded).",
            GUARDED_WRITE_NOTE,
            SYNC_RECEIPT_NOTE,
            "By default Notes.app writes the note, and task items become plain rows "
            "with ☐ or ☑. --private writes native checklists and rich text: # is "
            "Title, ## is Heading, and ### or deeper is Subheading.",
            "A Markdown hard break (two spaces or a backslash at the end of a line) "
            "becomes a line break inside the paragraph, as Shift-Return does in Notes. "
            "--line-breaks chooses what a plain newline inside a paragraph or quote "
            "becomes: space joins the lines, soft keeps the break inside the paragraph, "
            "and paragraph starts a new one. Without it, --private joins with a space "
            "and Notes.app starts a new paragraph.",
            "Without --private, appending rebuilds the whole note, so it refuses a note "
            "with checklists, tags, attachments, native headings, or anything else it "
            "would lose (unsupported_note).",
        ),
        examples=(
            "notesctl import-markdown --file ./note.md --title 'Imported' --json",
            "notesctl --private import-markdown --file ./poem.md --title 'Poem' \\\n"
            "  --line-breaks soft --json",
            "notesctl --private import-markdown --file update.md \\\n"
            "  --append-to <NOTE_UUID> --dry-run --json",
            "notesctl --private import-markdown --file update.md \\\n"
            "  --append-to <NOTE_UUID> --if-revision <revisionBefore> --json",
        ),
    )
    p_import = add_output_flags(
        command_parser(
            "import-markdown",
            help="Create a note from Markdown, or append Markdown to a note",
            description="Create a note from Markdown, or append Markdown to a note.",
            epilog=import_epilog,
        )
    )
    p_import.add_argument(
        "--file",
        metavar="PATH",
        help="Markdown file (UTF-8, up to 1 MiB, not a symlink)",
    )
    p_import.add_argument("--text", help="Markdown text")
    p_import.add_argument(
        "--title",
        help="Title for the new note; it never matches an existing note",
    )
    p_import.add_argument("--append-to", dest="append_ref", help="Append to this note: Notes Automation ID, or note UUID with --private")
    p_import.add_argument("--append-title", help="Notes.app only: append to the first note with this title")
    p_import.add_argument(
        "--folder",
        help=(
            "Folder name (public) or display name/exact identifier (--private) for a new note"
        ),
    )
    p_import.add_argument(
        "--line-breaks",
        choices=["space", "soft", "paragraph"],
        help="What a plain newline inside a paragraph becomes (default: space with --private, paragraph without)",
    )
    add_scope_guard_flags(p_import, direct_note=True)
    add_write_timeout(p_import, private_supported=True)

    p_attach = add_output_flags(
        command_parser(
            "attach",
            help="Attach a file or the pasteboard to a note",
            description="Attach a file or the pasteboard to a note, or to a new note. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "Give one source (--file or --from-pasteboard) and one target: --id "
                    "NOTE_UUID, or --title for a new note. --title never matches an "
                    "existing note.",
                    "The receipt reports attachmentIdentifier, sha256, and fileSize. An "
                    "error with committed=true and indeterminate=true means the file may "
                    "be attached: inspect the note, do not retry.",
                ),
                examples=(
                    "notesctl --private attach --file ./report.pdf --id <NOTE_UUID> --json",
                    "notesctl --private attach --from-pasteboard \\\n"
                    "  --title \"Screenshot dump\" --folder Work",
                ),
            ),
        )
    )
    p_attach.add_argument(
        "--file",
        metavar="PATH",
        help="File to attach; a regular file, not a symlink",
    )
    p_attach.add_argument(
        "--from-pasteboard",
        action="store_true",
        help="Attach what is on the pasteboard now (up to 8 MiB)",
    )
    p_attach.add_argument("--filename", help="Override the attachment filename")
    p_attach.add_argument(
        "--uti",
        help="Attachment type as a UTI (up to 512 UTF-8 bytes); overrides pasteboard metadata",
    )
    p_attach.add_argument("--id", dest="note_ref", help="Target note UUID")
    p_attach.add_argument(
        "--title",
        help="Create a new note with this title; it never matches an existing note",
    )
    p_attach.add_argument(
        "--folder",
        help="Folder display name or exact identifier for a new note",
    )
    add_scope_guard_flags(p_attach, direct_note=True)

    compose_epilog = help_epilog(
        notes=(
            "compose is a deep write on its own; do not add --private. Append and "
            "prepend take --id NOTE_UUID.",
            "Input is a JSON document (--file or stdin) or a block array (--blocks), "
            "UTF-8 and at most 1 MiB. Flags override the document's keys.",
            "Block types: title, heading, subheading, body, bulleted, dashed, "
            "numbered, checklist, quote, code, divider, link, attachment, table. Text "
            "blocks take text or runs (bold, italic, underline, strikethrough, "
            "superscript, highlight, color, link). List items take indent for nested "
            "rows, and a numbered block takes start for its first number.",
            "A run of {\"noteLink\": \"<NOTE_UUID>\"} links to another note at that "
            "place in the paragraph; Notes shows the linked note's title. It does not "
            "work with --preserve-attachments.",
            "Create takes --title, --folder, and --account. --scope-guard is the only "
            "guard it accepts.",
            "Append and prepend take two steps: run with --dry-run, then run the same "
            "command with --if-revision <revisionBefore>. --unguarded skips that check.",
            SYNC_RECEIPT_NOTE,
            "A guarded target must have no attachments. For a note that has them, "
            "add --preserve-attachments in both steps (text blocks only) and apply "
            "with the dry run's digest in --if-attachment-snapshot-digest.",
        ),
        examples=(
            "notesctl compose --file ./review.json --json",
            "notesctl compose --mode append --id <NOTE_UUID> \\\n"
            "  --blocks '[{\"type\":\"body\",\"text\":\"Draft\"}]' --dry-run --json",
            "notesctl compose --mode append --id <NOTE_UUID> \\\n"
            "  --blocks '[{\"type\":\"body\",\"text\":\"Draft\"}]' \\\n"
            "  --if-revision <revisionBefore> --json",
        ),
    )
    p_compose = add_output_flags(
        command_parser(
            "compose",
            help="Write a note from typed blocks: create, append, or prepend",
            description="Write a note from an ordered list of typed blocks: create, append, or prepend.",
            epilog=compose_epilog,
        )
    )
    p_compose.add_argument("--mode", choices=list(compose_mod.MODES), default=None, help="Authoring mode (default: create, or the document's mode)")
    p_compose.add_argument("--title", help="Note title for create mode (overrides the document)")
    p_compose.add_argument(
        "--folder",
        help="Folder display name or exact identifier for a new note (create mode)",
    )
    p_compose.add_argument("--account", help="Account for a new note (create mode)")
    p_compose.add_argument("--id", dest="note_ref", help="Target note UUID for append or prepend")
    p_compose.add_argument(
        "--file",
        metavar="PATH",
        help="JSON document or block array (UTF-8, up to 1 MiB, not a symlink)",
    )
    p_compose.add_argument("--blocks", help="JSON array of blocks")
    p_compose.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Append/prepend: plan only; returns revisionBefore",
    )
    p_compose.add_argument(
        "--if-revision",
        help="Append/prepend: apply only if the note still matches this revisionBefore",
    )
    p_compose.add_argument(
        "--if-attachment-snapshot-digest",
        metavar="DIGEST",
        help="With --preserve-attachments: the dry run's attachmentSnapshotDigest",
    )
    p_compose.add_argument(
        "--preserve-attachments",
        action="store_true",
        default=None,
        help=(
            "Append/prepend text to a note that has attachments and verify they are "
            "unchanged; use it in both steps"
        ),
    )
    p_compose.add_argument(
        "--insert-before-heading",
        metavar="TEXT",
        help="With --preserve-attachments append: insert before this exact body heading",
    )
    p_compose.add_argument(
        "--insert-before-occurrence",
        type=positive_int,
        metavar="N",
        help="Which matching heading, counting from 1; required with --insert-before-heading",
    )
    p_compose.add_argument(
        "--insert-before-expected-count",
        type=positive_int,
        metavar="N",
        help="How many headings must match; required with --insert-before-heading",
    )
    p_compose.add_argument(
        "--require-non-system-paper",
        action="store_true",
        default=None,
        help="Append/prepend: fail if the target is a Quick Note; use it in both steps",
    )
    add_scope_guard_flags(p_compose, direct_note=True)
    add_write_timeout(p_compose, link_previews=True)

    # --- Deep write commands (require --private) ---
    edit_epilog = help_epilog(
        notes=(
            "Takes a note UUID. Give one input: --old with --new, --insert-after or "
            "--insert-after-style with --blocks, --file, --operations, or JSON on "
            "stdin.",
            "Matching is exact and case-sensitive, and stays inside one paragraph. "
            "--expected-count must equal the total number of matches, or nothing "
            "changes.",
            GUARDED_WRITE_NOTE,
            SYNC_RECEIPT_NOTE,
            "A guarded edit needs a note without attachments; tags, mentions, note "
            "links, and dividers are fine.",
            "JSON files are UTF-8, at most 1 MiB, and not symlinks. The batch format "
            f"and selectors are under 'Generalized in-place editing' in {COMMANDS_DOC}.",
        ),
        examples=(
            "notesctl --private edit <NOTE_UUID> \\\n"
            "  --old 'iOS 26' --new 'iOS 27' --dry-run --json",
            "notesctl --private edit <NOTE_UUID> \\\n"
            "  --old 'iOS 26' --new 'iOS 27' --if-revision <revisionBefore> --json",
            "notesctl --private edit <NOTE_UUID> --insert-after 'Screenshots' \\\n"
            "  --blocks '[{\"type\":\"body\",\"text\":\"New line\"}]' --dry-run --json",
        ),
    )
    p_edit = add_output_flags(
        command_parser(
            "edit",
            help="Replace or insert text and blocks inside one note",
            description="Replace or insert text and blocks inside one note. Requires --private.",
            epilog=edit_epilog,
        )
    )
    p_edit.add_argument("identifier", help="Target note UUID")
    p_edit.add_argument("--old", help="Exact, case-sensitive text to replace")
    p_edit.add_argument(
        "--new",
        help="Replacement text; an empty string deletes the match, but a title cannot become empty",
    )
    p_edit.add_argument(
        "--scope",
        choices=list(editing_mod.SCOPES),
        default=None,
        help="Where --old or a text --insert-after looks; body leaves out the title (default: body)",
    )
    p_edit.add_argument(
        "--expected-count",
        type=positive_int,
        default=None,
        help="Required total number of matches (default: 1)",
    )
    p_edit.add_argument(
        "--match",
        choices=list(editing_mod.MATCH_MODES),
        default=None,
        help="substring matches inside a paragraph (the default); equals matches a whole paragraph",
    )
    p_edit.add_argument(
        "--occurrence",
        type=positive_int,
        default=None,
        help="Act on only the Nth match in document order; --expected-count still counts them all",
    )
    p_edit.add_argument(
        "--file",
        metavar="PATH",
        help="Edit document or operations array (UTF-8, up to 1 MiB, not a symlink)",
    )
    p_edit.add_argument(
        "--insert-after",
        metavar="TEXT",
        help="Insert --blocks after the paragraph whose whole text is TEXT",
    )
    p_edit.add_argument(
        "--insert-after-style",
        choices=list(editing_mod.STYLED_STYLES),
        metavar="STYLE",
        default=None,
        help=(
            "Insert --blocks after the Nth (--occurrence) paragraph of this style: heading, "
            "subheading, checklist, bulleted, dashed, or numbered"
        ),
    )
    p_edit.add_argument(
        "--blocks",
        metavar="JSON",
        help="JSON array of compose blocks to insert",
    )
    p_edit.add_argument(
        "--blocks-file",
        metavar="PATH",
        help="File holding the blocks to insert (UTF-8, up to 1 MiB, not a symlink)",
    )
    p_edit.add_argument(
        "--operations",
        help="JSON operations array; each has op, selector, replacement, and expectedCount",
    )
    p_edit.add_argument(
        "--if-revision",
        help="Apply only if the note still matches this revisionBefore",
    )
    p_edit.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan only; returns revisionBefore",
    )
    p_edit.add_argument(
        "--require-non-system-paper",
        action="store_true",
        help="Fail if the target is a Quick Note; use it in both steps",
    )
    add_scope_guard_flags(p_edit, direct_note=True)
    add_write_timeout(p_edit, link_previews=True)

    p_pin = add_output_flags(
        command_parser(
            "pin",
            help="Pin a note",
            description="Pin a note. Requires --private.",
            epilog=help_epilog(examples=("notesctl --private pin <NOTE_UUID> --json",)),
        )
    )
    p_pin.add_argument("identifier", help="Note UUID")
    add_scope_guard_flags(p_pin, direct_note=True)
    p_unpin = add_output_flags(
        command_parser(
            "unpin",
            help="Unpin a note",
            description="Unpin a note. Requires --private.",
            epilog=help_epilog(examples=("notesctl --private unpin <NOTE_UUID> --json",)),
        )
    )
    p_unpin.add_argument("identifier", help="Note UUID")
    add_scope_guard_flags(p_unpin, direct_note=True)

    p_addtag = add_output_flags(
        command_parser(
            "add-tag",
            help="Add native tags to a note",
            description="Add native tags to a note. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "Takes a note UUID. Missing tags are appended at the end and existing "
                    "ones are left where they are, so a retry is safe. At most 128 tags "
                    "per call.",
                    "First check features.nativeTags.available in notesctl capabilities "
                    "--json.",
                    "In the receipt, require placementVerified, tokenIdentifiersVerified, "
                    "and nativeTagQueryVerified. An error with committed=true and "
                    "indeterminate=true means inspect the note before retrying.",
                ),
                examples=("notesctl --private add-tag <NOTE_UUID> Coding release --json",),
            ),
        )
    )
    p_addtag.add_argument("identifier", help="Note UUID")
    p_addtag.add_argument("tags", nargs="+", help="Tag name(s), with or without leading #")
    add_scope_guard_flags(p_addtag, direct_note=True)
    p_rmtag = add_output_flags(
        command_parser(
            "remove-tag",
            help="Remove native tags from a note",
            description="Remove native tags from a note. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "Takes a note UUID. Removing a tag the note does not have changes "
                    "nothing. A removed tag can stay listed in Notes' Tags browser.",
                    "First check features.nativeTags.available in notesctl capabilities "
                    "--json.",
                    "In the receipt, require removalVerified and nativeTagQueryExcluded. "
                    "An error with committed=true and indeterminate=true means inspect "
                    "the note before retrying.",
                ),
                examples=("notesctl --private remove-tag <NOTE_UUID> release --json",),
            ),
        )
    )
    p_rmtag.add_argument("identifier", help="Note UUID")
    p_rmtag.add_argument(
        "tags", nargs="+", help="Tag name(s), with or without leading #"
    )
    add_scope_guard_flags(p_rmtag, direct_note=True)

    p_checklist = add_output_flags(
        command_parser(
            "checklist",
            help="Add checklist items to a note",
            description="Add checklist items to a note. Requires --private.",
            epilog=help_epilog(
                examples=(
                    "notesctl --private checklist <NOTE_UUID> \"Draft post\" \"Publish\" --json",
                    "notesctl --private checklist <NOTE_UUID> \"Fresh list\" --replace",
                ),
            ),
        )
    )
    p_checklist.add_argument("identifier", help="Note UUID")
    p_checklist.add_argument("items", nargs="+", help="Checklist item text")
    p_checklist.add_argument("--checked", action="store_true", help="Mark all added items as done")
    p_checklist.add_argument(
        "--replace",
        action="store_true",
        help="Replace existing checklist items while preserving other note content",
    )
    add_scope_guard_flags(p_checklist, direct_note=True)

    for check_name, check_help in (
        ("check", "Check off one checklist item"),
        ("uncheck", "Uncheck one checklist item"),
    ):
        p_check = add_output_flags(
            command_parser(
                check_name,
                help=check_help,
                description=(
                    f"{check_name.capitalize()} one checklist item, chosen by --index or "
                    "--match. Requires --private."
                ),
                epilog=help_epilog(
                    notes=(
                        "Takes a note UUID. --index counts from 0 over every checklist "
                        "item in the note, empty ones included.",
                        "Confirm the saved state with persistedDone in the result.",
                    ),
                    examples=(
                        f"notesctl --private {check_name} <NOTE_UUID> --index 0 --json",
                    ),
                ),
            )
        )
        p_check.add_argument("identifier", help="Note UUID")
        p_check.add_argument("--index", type=non_negative_int, help="0-based position of the checklist item")
        p_check.add_argument("--match", help="The item whose text equals this, or the one item that contains it")
        p_check.add_argument(
            "--expect-text",
            help="With --index: refuse unless the item at that index has exactly this text (guards a stale index)",
        )
        add_scope_guard_flags(p_check, direct_note=True)

    p_link = add_output_flags(
        command_parser(
            "link",
            help="Add a link to a note as a card, a URL, linked text, or a note link (requires --private)",
            description=(
                "Add a link to a note, or to a new note. --mode note links to another "
                "note instead of a URL. Requires --private."
            ),
            epilog=help_epilog(
                notes=(
                    "Give one target: --id NOTE_UUID, or --title for a new note. --title "
                    "works only in rich mode and never matches an existing note.",
                    "--after-match works with raw, hyperlink, and note modes.",
                    "--mode note takes --to NOTE_UUID and no URL. It inserts the link Notes "
                    "makes with Use Note Title as Name: Notes shows the linked note's "
                    "current title, and links reports it as kind note. To put one "
                    "inside a sentence, use a noteLink run in compose.",
                ),
                examples=(
                    "notesctl --private link https://macstories.net --id <NOTE_UUID>",
                    "notesctl --private link https://macstories.net --id <NOTE_UUID> \\\n"
                    "  --mode hyperlink --text \"MacStories\"",
                    "notesctl --private link --mode note --to <OTHER_NOTE_UUID> --id <NOTE_UUID>",
                ),
            ),
        )
    )
    p_link.add_argument("url", nargs="?", help="URL to link (not with --mode note)")
    p_link.add_argument("--id", dest="note_ref", help="UUID of the note that gets the link")
    p_link.add_argument("--to", dest="link_target", metavar="NOTE_UUID",
                        help="UUID of the note to link to, for --mode note")
    p_link.add_argument(
        "--title",
        help="Create a new note with this title; it never matches an existing note",
    )
    p_link.add_argument(
        "--folder",
        help="Folder display name or exact identifier for a new note",
    )
    p_link.add_argument("--mode", choices=["rich", "raw", "hyperlink", "note"], default="rich",
                        help="rich adds a preview card (the default); raw adds the URL as text; hyperlink adds --text "
                             "linked to the URL; note adds a link to the note given by --to")
    p_link.add_argument("--text", help="Display text for --mode hyperlink")
    p_link.add_argument(
        "--after-match",
        help="Put a raw, hyperlink, or note link at the end of the one paragraph whose text is exactly this",
    )
    add_scope_guard_flags(p_link, direct_note=True)
    add_write_timeout(p_link, link_previews=True)

    p_linksec = add_output_flags(
        command_parser(
            "link-section",
            help="Insert a native section link on macOS 27 (requires --private)",
            description="Insert a native section link in a note. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "It needs macOS 27. First check features.sectionLinkChips.available "
                    "in notesctl capabilities --json.",
                    "Takes the UUID of the note that gets the link. Choose the target "
                    "with --heading or --paragraph-id, not both; with neither, it links "
                    "to the target note's first heading.",
                    "The link uses a paragraph ID stored in the note. A heading that has "
                    "none gets one saved first.",
                ),
                examples=(
                    "notesctl --private link-section <NOTE_UUID> --to <TARGET_UUID> \\\n"
                    "  --heading \"Overview\" --json",
                ),
            ),
        )
    )
    p_linksec.add_argument("identifier", help="UUID of the note that gets the link")
    p_linksec.add_argument("--to", dest="target", help="Target note UUID (default: the same note)")
    p_linksec.add_argument("--heading", help="Heading text to link to")
    p_linksec.add_argument("--paragraph-id", dest="paragraph_id", help="Paragraph UUID to link to")
    p_linksec.add_argument("--position", choices=["end", "below-title"], default="end", help="Where to insert the link")
    p_linksec.add_argument("--clear-existing-section-links", action="store_true", help="First remove the note's existing section links")
    add_scope_guard_flags(p_linksec, direct_note=True)

    p_paragraph_link = add_output_flags(command_parser(
        "paragraph-link",
        help="Create and manage links to one paragraph of a note",
        description="Create and manage links that open one paragraph of a note.",
        epilog=help_epilog(
            notes=(
                "create returns an applenotes:// link and needs no setup.",
                "create --resilient returns an HTTPS link that still works after the "
                "note is edited. It needs Tailscale and a one-time setup, and saves an "
                "anchor: NotesCTL's local record of the link.",
                "show, list, and delete read or change only anchors, never a note.",
            ),
            examples=(
                "notesctl paragraph-link create \"Note title\" \"Unique paragraph text\"",
                "notesctl paragraph-link status --json",
            ),
        ),
    ))
    paragraph_sub = p_paragraph_link.add_subparsers(
        dest="paragraph_action",
        metavar="ACTION",
        required=True,
        help="Paragraph-link action",
        parser_class=SuggestingArgumentParser,
    )

    p_paragraph_create = add_output_flags(paragraph_sub.add_parser(
        "create",
        help="Create a link to one paragraph",
        description="Create a link to one paragraph. Give NOTE first, then text from the paragraph.",
        epilog=help_epilog(
            notes=(
                "The text must match one paragraph; otherwise pass --occurrence.",
                "The link uses a paragraph ID stored in the note. A paragraph that has "
                "none gets one saved first, which changes the note's metadata.",
                "--resilient needs the one-time setup (paragraph-link setup). Pass "
                "--no-onboard to fail instead of opening it.",
            ),
            examples=(
                "notesctl paragraph-link create \"Note title\" \"Unique paragraph text\"",
                "notesctl paragraph-link create <NOTE_UUID> \\\n"
                "  --contains \"Unique paragraph text\" --resilient --no-onboard --json",
            ),
        ),
        formatter_class=HelpFormatter,
    ))
    p_paragraph_create.add_argument(
        "note_ref",
        help="Numeric NotesCTL ID, Notes UUID, or exact note title",
    )
    p_paragraph_create.add_argument(
        "paragraph",
        nargs="?",
        help="Text from the target paragraph; same as --contains",
    )
    p_paragraph_create.add_argument(
        "--contains",
        help="Text contained in the target paragraph",
    )
    p_paragraph_create.add_argument(
        "--match",
        help="The whole text of the target paragraph",
    )
    p_paragraph_create.add_argument(
        "--folder",
        help="Folder name, identifier, or numeric folder ID, to tell notes with the same title apart",
    )
    p_paragraph_create.add_argument(
        "--occurrence",
        type=positive_int,
        help="1-based occurrence when paragraph text repeats",
    )
    p_paragraph_create.add_argument(
        "--label",
        help="With --resilient: a label saved with the anchor",
    )
    link_type = p_paragraph_create.add_mutually_exclusive_group()
    link_type.add_argument(
        "--link-type",
        choices=["apple", "resilient"],
        help="apple is an applenotes:// link (the default); resilient is an HTTPS link that survives edits",
    )
    link_type.add_argument(
        "--resilient",
        action="store_true",
        help="Shortcut for --link-type resilient",
    )
    p_paragraph_create.set_defaults(link_type="apple")
    p_paragraph_create.add_argument(
        "--no-onboard",
        action="store_true",
        help="With --resilient: fail instead of opening setup when it is not done yet",
    )

    p_paragraph_setup = add_output_flags(paragraph_sub.add_parser(
        "setup",
        help="Set up resilient links through Tailscale",
        description=(
            "Open the setup window for resilient links, or enable the resolver and its "
            "Tailscale Serve route directly. applenotes:// links need no setup."
        ),
        epilog=help_epilog(
            examples=(
                "notesctl paragraph-link setup",
                "notesctl paragraph-link setup --enable --no-ui --json",
            ),
        ),
        formatter_class=HelpFormatter,
    ))
    p_paragraph_setup.add_argument("--enable", action="store_true", help="Enable now, once the checks pass (the setup window uses this)")
    p_paragraph_setup.add_argument("--no-ui", action="store_true", help="Do not open the setup window")

    add_output_flags(paragraph_sub.add_parser(
        "status",
        help="Check whether resilient links are ready",
        description=(
            "Report whether resilient links are ready: Tailscale, the Capability Host, the "
            "resolver, and the Link Service. It changes nothing."
        ),
        epilog=help_epilog(examples=("notesctl paragraph-link status --json",)),
        formatter_class=HelpFormatter,
    ))
    add_output_flags(paragraph_sub.add_parser(
        "disable",
        help="Turn resilient links off",
        description=(
            "Remove NotesCTL's Tailscale Serve route and stop its resolver. Saved anchors "
            "and notes stay as they are."
        ),
        epilog=help_epilog(
            notes=(
                "While the tailnet.auto-serve preference is on, the next notesctl config "
                "set or unset starts the resolver again. Turn it off first.",
            ),
            examples=("notesctl paragraph-link disable --json",),
        ),
        formatter_class=HelpFormatter,
    ))

    for action, help_text, description, example in (
        (
            "show",
            "Show one saved anchor",
            "Show one saved anchor. It reads NotesCTL's local list only, never a note.",
            "notesctl paragraph-link show <ANCHOR_UUID> --json",
        ),
        (
            "heal",
            "Repair a link whose paragraph ID went stale",
            "Find the paragraph again and return its current link. This can change "
            "paragraph metadata in the note.",
            "notesctl paragraph-link heal <ANCHOR_UUID> --json",
        ),
        (
            "resolve",
            "Return an anchor's current link without opening Notes",
            "Return an anchor's current link, healing it if needed, without opening "
            "Notes. Healing can change paragraph metadata in the note.",
            "notesctl paragraph-link resolve <ANCHOR_UUID> --json",
        ),
        (
            "open",
            "Open an anchor's paragraph in Notes",
            "Open an anchor's paragraph in Notes, healing the link first if needed. "
            "Healing can change paragraph metadata in the note.",
            "notesctl paragraph-link open <ANCHOR_UUID> --json",
        ),
        (
            "delete",
            "Delete one saved anchor",
            "Delete one saved anchor from NotesCTL's local list. The note and the "
            "resilient-link setup stay as they are.",
            "notesctl paragraph-link delete <ANCHOR_UUID> --json",
        ),
    ):
        action_parser = add_output_flags(paragraph_sub.add_parser(
            action,
            help=help_text,
            description=description,
            epilog=f"Example:\n  {example}",
            formatter_class=HelpFormatter,
        ))
        action_parser.add_argument("anchor", help="Anchor UUID or notesctl://paragraph URL")

    add_output_flags(paragraph_sub.add_parser(
        "list",
        help="List saved anchors",
        description="List saved anchors with their links. It reads NotesCTL's local list only, never a note.",
        epilog="Example:\n  notesctl paragraph-link list --json",
        formatter_class=HelpFormatter,
    ))

    add_output_flags(command_parser(
        "url-handler",
        help="Check the Link Service that opens notesctl:// links",
        description=(
            "Check the NotesCTL Link Service, which opens notesctl:// links and runs the "
            "resilient-link resolver. It holds no Notes permissions."
        ),
        epilog=help_epilog(examples=("notesctl url-handler --json",)),
    ))

    p_rename = add_output_flags(
        command_parser(
            "rename",
            help="Rename a folder",
            description="Rename a folder. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "Takes a folder UUID from folders --json.",
                    "With --json, read titleDurability (stamped is good; unverified means "
                    "the name may not survive a sync, so rename it in Notes.app instead) "
                    "and warnings.",
                    "A running Notes.app shows the new name only after it relaunches. "
                    "With the user's permission, notesctl sync-push --verify-folder "
                    "<IDENTIFIER> relaunches it and confirms the name.",
                ),
                examples=("notesctl --private rename <FOLDER_UUID> \"New name\" --json",),
            ),
        )
    )
    p_rename.add_argument("identifier", help="Folder UUID")
    p_rename.add_argument("title", help="New folder title")
    add_scope_guard_flags(p_rename)

    p_addtable = add_output_flags(
        command_parser(
            "add-table",
            help="Insert a table into a note",
            description="Insert a table into a note. Requires --private.",
            epilog=(
                "Examples:\n"
                "  notesctl --private add-table <NOTE_UUID> \\\n"
                "    --rows '[[\"App\",\"Price\"],[\"Notes\",\"Free\"]]' --json\n"
                "  notesctl --private add-table <NOTE_UUID>"
            ),
        )
    )
    p_addtable.add_argument("identifier", help="Note UUID")
    p_addtable.add_argument("--rows", help='JSON rows array to populate cells, e.g. [["A","B"],["1","2"]] (omit for an empty table)')
    add_scope_guard_flags(p_addtable, direct_note=True)

    p_highlight = add_output_flags(
        command_parser(
            "highlight",
            help="Highlight text in a note",
            description="Highlight text in a note with one of Notes' five colors. Requires --private.",
            epilog=(
                "Examples:\n"
                "  notesctl --private highlight <NOTE_UUID> Orange \\\n"
                "    --match \"ship this week\" --json\n"
                "  notesctl --private highlight <NOTE_UUID> Mint"
            ),
        )
    )
    p_highlight.add_argument("identifier", help="Note UUID")
    p_highlight.add_argument("color", choices=["Purple", "Pink", "Orange", "Mint", "Blue"], help="Highlight color")
    p_highlight.add_argument("--match", help="Text to highlight: the first match only, ignoring case (omit to highlight the entire note text, including its title)")
    add_scope_guard_flags(p_highlight, direct_note=True)

    smart_folder_epilog = help_epilog(
        notes=(
            "First check features.smartFolders.available in notesctl capabilities "
            "--json.",
            "Choose at most one destination: --account, or --parent (an ordinary "
            "folder, not a smart folder).",
            "Repeating the same destination, title, and query returns the existing "
            "folder. A same-title folder with a different query fails before "
            "anything changes.",
            "To change an existing folder's query, pass --repair-existing with its "
            "current query (smartQuery in smart-folders --json) in "
            "--if-current-query-json.",
            f"The query format is under 'Smart-folder query JSON schema' in {COMMANDS_DOC}.",
        ),
        examples=(
            "notesctl --private smart-folder create 'Coding' \\\n"
            "  --query-json '{\"entity\":\"note\",\"type\":{\"and\":[{\"tag\":\"Coding\"}]}}' \\\n"
            "  --json",
        ),
    )
    p_sf = add_output_flags(
        command_parser(
            "smart-folder",
            help="Create or delete smart folders",
            description="Create or delete smart folders. Requires --private.",
        )
    )
    smart_folder_sub = p_sf.add_subparsers(
        dest="action",
        metavar="ACTION",
        required=True,
        help="Smart-folder action",
        parser_class=SuggestingArgumentParser,
    )
    p_sf_create = add_output_flags(
        smart_folder_sub.add_parser(
            "create",
            help="Create a smart folder from a Notes query JSON object",
            description="Create a smart folder from a Notes query JSON object. Requires --private.",
            epilog=smart_folder_epilog,
            formatter_class=HelpFormatter,
        )
    )
    p_sf_create.add_argument("title", help="Smart folder title")
    p_sf_create.add_argument(
        "--query-json",
        required=True,
        help="Notes smart-folder query JSON object",
    )
    p_sf_create.add_argument("--account", help="Account name or UUID")
    p_sf_create.add_argument(
        "--parent",
        help="Parent folder display name or exact identifier",
    )
    p_sf_create.add_argument(
        "--repair-existing",
        action="store_true",
        help="Replace the query of an existing smart folder; needs --if-current-query-json",
    )
    p_sf_create.add_argument(
        "--if-current-query-json",
        metavar="JSON",
        help="With --repair-existing: the folder's current query (smartQuery in smart-folders --json)",
    )
    add_scope_guard_flags(p_sf_create)

    p_sf_delete = add_output_flags(
        smart_folder_sub.add_parser(
            "delete",
            help="Delete one empty smart folder",
            description="Delete one empty smart folder. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "Copy identifier, name (--if-title), smartQuery as compact JSON "
                    "(--if-current-query-json), accountIdentifier, and parentIdentifier "
                    "from a fresh smart-folders --json row. Use --if-root when "
                    "parentIdentifier is null.",
                    "Two steps: --dry-run returns revisionBefore. Apply with the same "
                    "guards plus --if-revision.",
                    "It refuses ordinary folders and smart folders that hold child "
                    "folders or notes. Require tombstoneVerified=true in the receipt.",
                ),
                examples=(
                    "notesctl --private smart-folder delete <FOLDER_IDENTIFIER> --dry-run \\\n"
                    "  --if-title 'Old Smart Folder' \\\n"
                    "  --if-current-query-json '<smartQuery>' \\\n"
                    "  --if-account-identifier <ACCOUNT_IDENTIFIER> --if-root --json",
                ),
            ),
            formatter_class=HelpFormatter,
        )
    )
    p_sf_delete.add_argument("identifier", help="Exact smart-folder identifier")
    p_sf_delete.add_argument(
        "--if-title",
        required=True,
        help="Exact current smart-folder title",
    )
    p_sf_delete.add_argument(
        "--if-current-query-json",
        required=True,
        metavar="JSON",
        help="Exact current query: smartQuery from smart-folders --json, as JSON",
    )
    p_sf_delete.add_argument(
        "--if-account-identifier",
        required=True,
        metavar="IDENTIFIER",
        help="Exact current account identifier",
    )
    parent_guard = p_sf_delete.add_mutually_exclusive_group(required=True)
    parent_guard.add_argument(
        "--if-parent-identifier",
        metavar="IDENTIFIER",
        help="Exact current parent-folder identifier",
    )
    parent_guard.add_argument(
        "--if-root",
        action="store_true",
        help="Require the smart folder to be at the account root",
    )
    p_sf_delete.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan only; returns revisionBefore",
    )
    p_sf_delete.add_argument(
        "--if-revision",
        help="The dry run's revisionBefore",
    )

    p_rmfolder = add_output_flags(
        command_parser(
            "rmfolder",
            help="Delete one empty folder",
            description="Delete one empty ordinary folder. Requires --private.",
            epilog=help_epilog(
                notes=(
                    "Copy identifier, name (--if-title), accountIdentifier, and "
                    "parentIdentifier from a fresh folders --json row. Use --if-root when "
                    "parentIdentifier is null.",
                    "Two steps: --dry-run returns revisionBefore. Apply with the same "
                    "guards plus --if-revision.",
                    "It refuses smart folders (use smart-folder delete), Recently "
                    "Deleted, default and system folders, shared folders, and folders "
                    "that hold notes or subfolders. There is no override.",
                    "Require tombstoneVerified=true in the receipt. A running Notes.app "
                    "may show the folder until it relaunches.",
                ),
                examples=(
                    "notesctl --private rmfolder <FOLDER_IDENTIFIER> --dry-run \\\n"
                    "  --if-title 'Old Folder' \\\n"
                    "  --if-account-identifier <ACCOUNT_IDENTIFIER> --if-root --json",
                    "notesctl --private rmfolder <FOLDER_IDENTIFIER> \\\n"
                    "  --if-title 'Old Folder' \\\n"
                    "  --if-account-identifier <ACCOUNT_IDENTIFIER> --if-root \\\n"
                    "  --if-revision <revisionBefore> --json",
                ),
            ),
        )
    )
    p_rmfolder.add_argument("identifier", help="Exact folder identifier from folders --json")
    p_rmfolder.add_argument(
        "--if-title",
        required=True,
        help="Exact current folder title",
    )
    p_rmfolder.add_argument(
        "--if-account-identifier",
        required=True,
        metavar="IDENTIFIER",
        help="Exact current account identifier (accountIdentifier from folders --json)",
    )
    rmfolder_parent_guard = p_rmfolder.add_mutually_exclusive_group(required=True)
    rmfolder_parent_guard.add_argument(
        "--if-parent-identifier",
        metavar="IDENTIFIER",
        help="Exact current parent-folder identifier (parentIdentifier from folders --json)",
    )
    rmfolder_parent_guard.add_argument(
        "--if-root",
        action="store_true",
        help="Require the folder to be at the account root",
    )
    p_rmfolder.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan only; returns revisionBefore",
    )
    p_rmfolder.add_argument(
        "--if-revision",
        help="The dry run's revisionBefore",
    )

    # Changing an existing note needs a reviewed revision (GUARDED_WRITE_NOTE in each
    # command's help). --unguarded keeps the writes whose content cannot be fingerprinted.
    for mutation_parser in (p_append, p_prepend, p_import, p_delete, p_move, p_compose, p_edit):
        destinations = {action.dest for action in mutation_parser._actions}
        if "dry_run" not in destinations:
            mutation_parser.add_argument("--dry-run", action="store_true", help="Plan only; returns revisionBefore")
        if "if_revision" not in destinations:
            mutation_parser.add_argument("--if-revision", help="Apply only if the note still matches this revisionBefore")
        mutation_parser.add_argument("--unguarded", action="store_true", help="Write without the revision check; other restrictions still apply")
    p_delete.add_argument("--preserve-attachments", action="store_true", help="--private: fingerprint the note's attachments in both steps and verify them after the move")

    p_batch = add_output_flags(command_parser(
        "batch",
        help="Move or trash up to 100 notes, checked one by one",
        description="Move or trash up to 100 notes, each with its own check and result. Requires --private.",
        epilog=help_epilog(
            notes=(
                "--items is a JSON array of objects with identifier (a note UUID). The "
                "dry run returns items that also carry ifRevision and "
                "ifFolderIdentifier: pass them back unchanged, with the same operation "
                "and --folder.",
                "A batch is not atomic. Notes are written one at a time; a failed note "
                "is reported and the rest continue, but an uncertain write stops the "
                "batch. Nothing is retried.",
            ),
            examples=(
                "notesctl --private batch move --folder <FOLDER_IDENTIFIER> \\\n"
                "  --items '[{\"identifier\":\"<NOTE_UUID>\"}]' --dry-run --json",
                "notesctl --private batch move --folder <FOLDER_IDENTIFIER> \\\n"
                "  --items '<items from the dry run>' --json",
            ),
        ),
    ))
    p_batch.add_argument("operation", choices=["move", "delete"], help="move, or delete (to Recently Deleted)")
    p_batch.add_argument("--items", required=True, help="Inline JSON array of 1-100 items, at most 40 KiB")
    p_batch.add_argument("--folder", help="Destination folder identifier, for move only")
    p_batch.add_argument("--dry-run", action="store_true", help="Plan each item without writing")
    p_batch.add_argument("--timeout", type=public_timeout, default=120, help="Seconds for the whole batch (1-120); each note gets at most 30")

    # Hidden (no help= entry): bounded reads for the Codex desktop plugin's
    # workspace, run in the Capability Host like show. See notesctl/workspace.py.
    if only in (None, "workspace"):
        p_workspace = add_output_flags(sub.add_parser(
            "workspace",
            description="Answer one bounded, read-only request from the NotesCTL desktop workspace plugin.",
            formatter_class=HelpFormatter,
        ))
        p_workspace.add_argument(
            "--request", required=True, metavar="JSON", type=_workspace_request,
            help="One workspace request object, at most 64 KiB of UTF-8 JSON",
        )
    if only not in (None, "mcp"):
        return parser

    # The signed Capability Host archive ships without notesctl.mcp on purpose
    # (scripts/build_capability_archive.py), and the CLI inside it must still parse.
    try:
        from notesctl.mcp.cli import register_mcp_command
    except ImportError:
        pass
    else:
        register_mcp_command(command_parser, add_output_flags)

    return parser


def wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False) or getattr(args, "format", "plain") == "json")


def private_enabled(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "private", False))


def _add_private_scope_guard(payload: dict, args: argparse.Namespace) -> dict:
    scope_json = getattr(args, "scope_guard", None)
    direct_folder = getattr(args, "if_folder_identifier", None)
    has_payload_scope = "scopeGuard" in payload
    has_payload_direct = "ifFolderIdentifier" in payload
    if sum(
        (
            scope_json is not None,
            direct_folder is not None,
            has_payload_scope,
            has_payload_direct,
        )
    ) > 1:
        raise ValueError(
            "Use exactly one scope precondition source; put a direct note "
            "precondition in scopeGuard.notes when a full scopeGuard is needed"
        )
    if scope_json is not None:
        scope_guard = load_user_json(scope_json, label="--scope-guard")
        if not isinstance(scope_guard, dict):
            raise ValueError("--scope-guard must be a JSON object")
        payload["scopeGuard"] = scope_guard
    if direct_folder is not None:
        if not direct_folder.strip():
            raise ValueError("--if-folder-identifier cannot be empty")
        payload["ifFolderIdentifier"] = direct_folder.strip()
    return payload


def _argv_requests_json(argv: list[str]) -> bool:
    if "--json" in argv or "--format=json" in argv:
        return True
    return any(
        item == "--format" and index + 1 < len(argv) and argv[index + 1] == "json"
        for index, item in enumerate(argv)
    )


def _argparse_error_message(stderr: str) -> str:
    lines = stderr.splitlines()
    for index, line in enumerate(lines):
        marker = ": error: "
        if marker not in line:
            continue
        message_lines = [line.split(marker, 1)[1].strip()]
        message_lines.extend(item.strip() for item in lines[index + 1 :] if item.strip())
        return "\n".join(message_lines)
    return "invalid command arguments"


def _argparse_unknown_command(stderr: str) -> tuple[str, list[str]] | None:
    match = re.search(
        r": error: (unknown command '[^']+'(?: under '[^']+')?)",
        stderr,
    )
    if match is None:
        return None
    suggestion_match = re.search(r"^Did you mean: (.+)\?$", stderr, re.MULTILINE)
    suggestions = []
    if suggestion_match is not None:
        suggestions = [
            item.strip()
            for item in suggestion_match.group(1).split(",")
            if item.strip()
        ]
    return match.group(1), suggestions


def main(argv: list[str] | None = None) -> int:
    try:
        exit_code = _main(argv)
        if sys.stdout is sys.__stdout__:
            # Flush here, where a closed pipe can still be handled quietly.
            sys.stdout.flush()
        return exit_code
    except BrokenPipeError:
        if sys.stdout is not sys.__stdout__:
            raise
        # The reader closed stdout (for example `| head`). Nothing more can
        # reach it, so detach the pipe before the interpreter's final flush.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 1


def run_and_exit() -> NoReturn:
    """Run one command as this whole process, and leave once its answer is written.

    Python's own shutdown only frees memory that macOS frees anyway, and the caller
    waits for it. A process with other threads, such as the MCP server, shuts down
    normally, because they may still be working.
    """
    exit_code = main()
    if threading.active_count() > 1:
        raise SystemExit(exit_code)
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    os._exit(exit_code)


def _main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if argv[:1] == ["__complete"]:
        return _answer_completion(argv[1:])
    json_requested = _argv_requests_json(argv)
    parse_stderr = io.StringIO()
    try:
        if json_requested:
            with contextlib.redirect_stderr(parse_stderr):
                args = parse_command_line(argv)
        else:
            args = parse_command_line(argv)
    except SystemExit as exc:
        if not json_requested or exc.code == 0:
            raise
        parse_error = parse_stderr.getvalue()
        unknown = _argparse_unknown_command(parse_error)
        if unknown is not None:
            message, suggestions = unknown
            emit_json(
                {
                    "status": "error",
                    "code": "unknown_command",
                    "message": message,
                    "suggestions": suggestions,
                }
            )
            return int(exc.code or 2)
        emit_json(
            {
                "status": "error",
                "code": "usage_error",
                "message": _argparse_error_message(parse_error),
            }
        )
        return int(exc.code or 2)
    C.configure(no_color=getattr(args, "no_color", False))
    set_apple_terminal(args.apple_terminal or _in_apple_terminal())
    if not args.command:
        if wants_json(args):
            emit_json(
                {
                    "status": "error",
                    "code": "command_required",
                    "message": "a command is required; run 'notesctl help'",
                }
            )
            return 2
        try:
            show_splash()
            if sys.stdout.isatty():
                sys.stdout.flush()
            recent_notes, recent_unavailable = _load_splash_recent_notes(shared_parser("recent"))
            _print_splash_recent(
                recent_notes,
                columns=_splash_columns(),
                unavailable=recent_unavailable,
            )
            # Flush while a closed pipeline can still be handled here.
            sys.stdout.flush()
        except BrokenPipeError:
            # Python flushes stdout again at shutdown; detach the closed pipe.
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        return 0
    if args.command == "help":
        return run_help_command(
            shared_parser(),
            getattr(args, "topic", None),
            json_output=wants_json(args),
        )
    if args.command == "completion":
        from .shell_completion import script

        text = script(args.shell)
        emit_json({"status": "ok", "shell": args.shell, "script": text}) if wants_json(args) else print(text, end="")
        return 0
    if args.command == "mcp":
        from notesctl.mcp.cli import dispatch as run_mcp

        try:
            return run_mcp(args)
        except ValueError as exc:
            return _report_runtime_error(
                args,
                exc,
                code=getattr(exc, "code", "invalid_request"),
            )
        except OSError as exc:
            return _report_runtime_error(args, exc, code="os_error")
    if args.command == "export":
        try:
            _validate_export_arguments(args)
        except ValueError as exc:
            return _report_runtime_error(
                args,
                exc,
                code=getattr(exc, "code", "invalid_request"),
            )
    local_svg_analysis = bool(
        args.command == "paper" and getattr(args, "analyze_svg", None) is not None
    )
    host_eligible = (
        not local_svg_analysis and read_broker_mod.can_fallback_for_store(args)
    )
    if host_eligible and (
        read_broker_mod.force_requested() or read_broker_mod.routing_available()
    ):
        if args.command == "capabilities":
            try:
                data = read_broker_mod.hosted_private_capabilities()
            except read_broker_mod.ReadBrokerError as exc:
                return _report_runtime_error(args, exc, code=exc.code)
            emit_json(data) if wants_json(args) else emit_capabilities(data)
            return 0 if data.get("available") else 1
        try:
            return _run_in_host(argv, args)
        except read_broker_mod.ReadBrokerError as exc:
            # A failed hosted mutation can be indeterminate. Never retry it
            # directly; report the host result to the caller.
            if exc.code in _HOST_OUTCOME_UNKNOWN_CODES and _is_real_write(args):
                return _report_uncertain_host_write(args, exc)
            return _report_runtime_error(args, exc, code=exc.code)
    from .paper import PaperError
    from .svg_import import SVGImportError

    _load_store()
    try:
        return run_command(args)
    except (TemplateValidationError, TemplateStoreError) as exc:
        return _report_template_error(args, exc)
    except PrivateError as exc:
        if wants_json(args):
            emit_json(exc.to_json())
        else:
            print(C.red(str(exc)), file=sys.stderr)
            _print_uncertain_write_hint(exc.response, exc.indeterminate)
        return 1
    except SVGImportError as exc:
        if wants_json(args):
            emit_json(exc.as_dict())
        else:
            print(C.red(str(exc)), file=sys.stderr)
        return 1
    except PaperError as exc:
        return _report_runtime_error(args, exc, code="paper_error")
    except read_broker_mod.ReadBrokerError as exc:
        return _report_runtime_error(args, exc, code=exc.code)
    except NotesStoreAccessError as exc:
        if host_eligible:
            try:
                return _run_in_host(argv, args)
            except read_broker_mod.ReadBrokerError:
                # Preserve the direct TCC error when transparent fallback is
                # unavailable. A diagnostic forced run reports broker errors.
                pass
        return _report_runtime_error(args, exc, code="notes_store_error")
    except NotesStoreError as exc:
        return _report_runtime_error(args, exc, code="notes_store_error")
    except BridgeError as exc:
        if wants_json(args) and exc.response:
            emit_json(exc.response)
            return 1
        exit_code = _report_runtime_error(args, exc, code=exc.code)
        if not wants_json(args):
            _print_uncertain_write_hint(exc.response)
        return exit_code
    except ValueError as exc:
        return _report_runtime_error(
            args,
            exc,
            code=getattr(exc, "code", "invalid_request"),
        )
    except RecursionError:
        return _report_runtime_error(
            args,
            ValueError("input exceeds the supported nesting limit"),
            code="invalid_request",
        )
    except BrokenPipeError:
        raise
    except OSError as exc:
        return _report_runtime_error(args, exc, code="os_error")


def _report_runtime_error(
    args: argparse.Namespace,
    error: Exception,
    *,
    code: str,
) -> int:
    if wants_json(args):
        emit_json({"status": "error", "code": code, "message": str(error)})
    else:
        print(C.red(str(error)), file=sys.stderr)
    return 1


# Host errors raised once the command may have run: a lost connection, a
# timeout, the host stopping, or a reply that could not be read. Refusals
# before the run (busy, denied, bad request, protocol mismatch) are not here.
_HOST_OUTCOME_UNKNOWN_CODES = frozenset(
    {
        "read_broker_unavailable",
        "broker_command_timeout",
        "broker_output_too_large",
        "invalid_broker_response",
    }
)


def _is_real_write(args: argparse.Namespace) -> bool:
    if getattr(args, "dry_run", False):
        return False
    if args.command == "paper":
        # paper reads unless it imports a drawing into the note.
        return bool(getattr(args, "from_svg", None) or getattr(args, "drawing_json", None))
    return args.command in WRITE_COMMANDS


def _report_uncertain_host_write(
    args: argparse.Namespace, error: read_broker_mod.ReadBrokerError
) -> int:
    """Report a hosted write whose outcome is unknown, so nobody retries blindly."""

    if wants_json(args):
        emit_json(
            {
                "status": "error",
                "code": error.code,
                "message": str(error),
                "indeterminate": True,
            }
        )
    else:
        print(C.red(str(error)), file=sys.stderr)
        _print_uncertain_write_hint({}, True)
    return 1


def _report_template_error(
    args: argparse.Namespace,
    error: TemplateValidationError | TemplateStoreError,
) -> int:
    """Report a rejected template, listing each invalid path when there are any."""
    if wants_json(args):
        emit_json(error.to_json())
    else:
        print(C.red(str(error)), file=sys.stderr)
        for item in getattr(error, "errors", ()):
            print(C.red(f"  {item['path']}: {item['message']}"), file=sys.stderr)
    return 1


def _in_apple_terminal() -> bool:
    return os.environ.get("TERM_PROGRAM") == "Apple_Terminal"


def _run_in_host(argv: list[str], args: argparse.Namespace) -> int:
    """Run a parsed command in the Capability Host and report caller-side errors.

    The caller's input files are opened and its output files staged here, so the
    host never sees a path. A host failure is raised as ReadBrokerError, because
    the two callers treat it differently.
    """
    from .capability_plan import plan_explicit_input_files
    from .output_capability_plan import plan_output_destinations

    try:
        hosted_argv, capabilities = plan_explicit_input_files(list(argv), args)
        hosted_argv = plan_output_destinations(hosted_argv, args, capabilities)
        if _in_apple_terminal() and not wants_json(args):
            hosted_argv = ["--apple-terminal", *hosted_argv]
        return read_broker_mod.execute(hosted_argv, capabilities=capabilities)
    except (TemplateValidationError, TemplateStoreError) as exc:
        return _report_template_error(args, exc)
    except ValueError as exc:
        return _report_runtime_error(
            args,
            exc,
            code=getattr(exc, "code", "invalid_request"),
        )
    except OSError as exc:
        # Caller-side planning and output publication touch the caller's own
        # files; report those failures like the direct path does.
        return _report_runtime_error(args, exc, code="os_error")


def run_help_command(
    parser: argparse.ArgumentParser,
    topic: str | list[str] | None,
    *,
    json_output: bool = False,
) -> int:
    topic_path = [topic] if isinstance(topic, str) else list(topic or [])
    if not topic_path:
        help_text = parser.format_help()
        if json_output:
            emit_json({"status": "ok", "topic": None, "help": help_text})
        else:
            sys.stdout.write(help_text)
        return 0

    topic_parser = parser
    resolved_path: list[str] = []
    for segment in topic_path:
        sub = next(
            (
                action
                for action in topic_parser._actions
                if isinstance(action, argparse._SubParsersAction)
            ),
            None,
        )
        choices = list(sub.choices) if sub is not None else []
        if sub is not None and segment in sub.choices:
            topic_parser = sub.choices[segment]
            resolved_path.append(segment)
            continue

        import difflib

        suggestions = difflib.get_close_matches(segment, choices, n=3, cutoff=0.6)
        if resolved_path:
            parent_topic = " ".join(resolved_path)
            message = f"unknown command '{segment}' under '{parent_topic}'"
            guidance = f"Run 'notesctl help {parent_topic}' for the available commands."
        else:
            message = f"unknown command '{segment}'"
            guidance = "Run 'notesctl help' for the grouped command reference."
        if json_output:
            emit_json(
                {
                    "status": "error",
                    "code": "unknown_command",
                    "message": message,
                    "suggestions": suggestions,
                }
            )
            return 2
        print(C.red(message), file=sys.stderr)
        if suggestions:
            print(f"Did you mean: {', '.join(suggestions)}?", file=sys.stderr)
        print(guidance, file=sys.stderr)
        return 2

    topic_name = " ".join(topic_path)
    help_text = topic_parser.format_help()
    if json_output:
        emit_json({"status": "ok", "topic": topic_name, "help": help_text})
    else:
        sys.stdout.write(help_text)
    return 0


def run_command(args: argparse.Namespace) -> int:
    command = args.command

    if command == "doctor":
        from .doctor import run_doctor

        data = run_doctor(verbose=args.verbose)
        if wants_json(args):
            emit_json(data)
        elif args.verbose:
            emit_doctor(data)
        else:
            emit_doctor_summary(data)
        return 0 if data["status"] == "ok" else 1
    if command == "capabilities":
        data = private_mod.capabilities()
        emit_json(data) if wants_json(args) else emit_capabilities(data)
        return 0 if data.get("available") else 1
    if command == "onboard" or (
        command == "permissions" and args.target == "full-disk-access"
    ):
        from .permissions import open_full_disk_access

        data = open_full_disk_access(ai_apps=command == "onboard")
        json_mode = wants_json(args)
        if command == "onboard":
            from notesctl.mcp.installers import attach_onboard_mcp_step

            if not json_mode:
                print(data.get("message") or data.get("opened"))
            data = attach_onboard_mcp_step(
                data,
                yes=bool(getattr(args, "yes", False)),
                json_mode=json_mode,
                window=bool(data.get("aiApps")),
            )
            if json_mode:
                emit_json(data)
            return 0 if data.get("status") == "ok" else 1
        emit_json(data) if json_mode else print(data.get("message") or data.get("opened"))
        return 0 if data["status"] == "ok" else 1
    if command == "permissions":
        if args.target == "restart-host":
            data = read_broker_mod.restart_host()
            if wants_json(args):
                emit_json(data)
            elif data.get("status") == "ok":
                print(
                    "Capability Host restarted: "
                    + ", ".join(
                        f"{key}={data.get(key)}"
                        for key in ("fullDiskAccess", "automation", "speechRecognition")
                    )
                )
            else:
                print(f"Capability Host restart failed: {data.get('error')}")
            return 0 if data.get("status") == "ok" else 1
        if args.target == "status":
            data = read_broker_mod.permission_status()
            emit_json(data) if wants_json(args) else print(
                ", ".join(
                    f"{key}={data.get(key)}"
                    for key in ("fullDiskAccess", "fullDiskAccessScope", "automation", "speechRecognition")
                    if key != "fullDiskAccessScope" or data.get(key)
                )
            )
            return 0
        kind = {
            "automation": "automation",
            "speech-recognition": "speechRecognition",
        }[args.target]
        data = read_broker_mod.request_permission(kind)
        emit_json(data) if wants_json(args) else print(data.get(kind) or data.get("status"))
        return 0 if data.get(kind) == "authorized" else 1
    if command == "template":
        return run_template_command(args)
    if command == "config":
        return run_config_command(args)
    if command == "paragraph-link":
        return run_paragraph_link_command(args)
    if command == "url-handler":
        from . import url_handler as url_handler_mod

        data = url_handler_mod.status()
        emit_json(data) if wants_json(args) else emit_url_handler_status(data)
        return 0 if data.get("available") else 1
    if command == "workspace":
        from .workspace import run_workspace_command

        return run_workspace_command(args)

    _validate_read_arguments(args)
    if command in {"selection", "default-location"}:
        action = "default_location" if command == "default-location" else "selection"
        report = bridge_mod.ui_command(action)
        if report.get("notesAppRunning"):
            entries = [("note", item) for item in report.get("notes", [])]
            entries += [(kind, report[kind]) for kind in ("account", "folder") if isinstance(report.get(kind), dict)]
            for _kind, item in entries:
                item.update({"id": None, "identifier": None, "nativeIdentityResolved": False})
            try:
                with NotesStore() as store:
                    for kind, item in entries:
                        try:
                            mapped = store.scripting_object(kind, item["automationId"])
                            item.update({key: mapped[key] for key in ("id", "identifier")})
                            item["nativeIdentityResolved"] = True
                            if kind == "note":
                                item["deepLink"] = f"applenotes://showNote?identifier={mapped['identifier']}"
                        except (ValueError, NotesStoreError):
                            pass
            except NotesStoreError:
                report["warnings"] = ["Notes Automation returned the context, but local native identifiers could not be resolved."]
        if wants_json(args):
            emit_json(report)
        elif command == "selection":
            emit_table(report.get("notes", []), [("title", "Title"), ("identifier", "Identifier"), ("automationId", "Automation ID")])
        else:
            print(f"Default account: {report.get('account', {}).get('name', 'unavailable')}")
            print(f"Default folder: {report.get('folder', {}).get('name', 'unavailable')}")
        if not report.get("notesAppRunning") and not wants_json(args):
            print("Notes.app is not running; no app was launched.")
        return 0
    if command == "paper" and args.analyze_svg is not None:
        return run_paper_svg_analysis(args)
    if command == "paper" and (
        args.from_svg is not None or args.drawing_json is not None
    ):
        return run_paper_creation(args)

    if command in WRITE_COMMANDS:
        return run_write_command(args)

    if command == "export":
        _prepare_export_template(args)
    with NotesStore() as store:
        return run_read_command(store, args)


@functools.cache
def shared_parser(only: str | None = None) -> argparse.ArgumentParser:
    """Return the one parser this process reuses for every argv it parses.

    Building the parser takes about 10 ms and parsing never changes it, so the
    entry point, the Capability Host's argv check, and the MCP server share one
    instead of rebuilding it per call. Use build_parser() for a private copy.
    """
    return build_parser(only)


def parse_command_line(argv: list[str]) -> argparse.Namespace:
    """Parse argv, building the full parser only when one command is not enough.

    The one-command parser accepts exactly what the full parser accepts for that
    command. When it stops instead, for help or an error, the full parser runs
    and writes the message, so what the caller reads never changes.
    """
    names = {name for group in COMMAND_GROUPS.values() for name in group} | HIDDEN_COMMANDS
    command = next((item for item in argv if item in names), None)
    if command is not None:
        unused = io.StringIO()
        with (
            contextlib.suppress(SystemExit),
            contextlib.redirect_stdout(unused),
            contextlib.redirect_stderr(unused),
        ):
            return shared_parser(command).parse_args(argv)
    return shared_parser().parse_args(argv)


def _paragraph_create_selector(args: argparse.Namespace) -> dict[str, str | None]:
    selectors = [
        ("contains", getattr(args, "paragraph", None)),
        ("contains", getattr(args, "contains", None)),
        ("match", getattr(args, "match", None)),
    ]
    selected = [(kind, value) for kind, value in selectors if value is not None]
    if len(selected) != 1:
        raise ValueError(
            "provide exactly one paragraph selector: positional paragraph text, "
            "--contains, or --match"
        )
    kind, value = selected[0]
    return {
        "match": value if kind == "match" else None,
        "contains": value if kind == "contains" else None,
    }


def _execute_paragraph_link_native(request: dict) -> dict:
    """Use the narrow host RPC when installed, with a source-tree direct path."""

    from . import paragraph_link_native as paragraph_link_native_mod

    if read_broker_mod.paragraph_native_host_eligible() and (
        read_broker_mod.force_requested()
        or read_broker_mod.paragraph_native_routing_available()
    ):
        return read_broker_mod.execute_paragraph_link_native(request)
    return paragraph_link_native_mod.unwrap_envelope(
        paragraph_link_native_mod.execute_envelope(request)
    )


def run_paragraph_link_command(args: argparse.Namespace) -> int:
    from . import link_setup as link_setup_mod
    from . import paragraph_link_native as paragraph_link_native_mod
    from . import paragraph_links as paragraph_links_mod
    from . import resilient_links as resilient_links_mod

    action = args.paragraph_action
    anchor_store = paragraph_links_mod.AnchorStore()

    if action == "status":
        payload = resilient_links_mod.status(check_remote=True)
        emit_json(payload) if wants_json(args) else print(
            C.green("Resilient links: ready") if payload.get("available") else C.yellow("Resilient links: setup required")
        )
        return 0 if payload.get("available") else 1

    if action == "disable":
        payload = resilient_links_mod.disable()
        emit_json(payload) if wants_json(args) else print(C.green("Resilient links disabled"))
        return 0

    if action == "setup":
        if args.enable:
            payload = resilient_links_mod.enable()
        elif args.no_ui:
            payload = resilient_links_mod.status(check_remote=True)
        else:
            payload = link_setup_mod.launch(wait=True)
            if payload.get("status") == "completed":
                payload = resilient_links_mod.status(check_remote=True)
        emit_json(payload) if wants_json(args) else print(payload.get("baseUrl") or payload.get("status"))
        return 0 if payload.get("available") or payload.get("status") in {"completed", "enabled"} else 1

    if action == "list":
        records = anchor_store.list()
        payload = [
            {
                **record,
                "stableUrl": paragraph_links_mod.stable_url(record["id"]),
                "directUrl": paragraph_links_mod.direct_url(
                    record["noteIdentifier"], record["paragraphId"]
                ),
            }
            for record in records
        ]
        if wants_json(args):
            emit_json(payload)
        else:
            for record in payload:
                print(f"{record['id']}  {safe_display(record.get('label') or record.get('text') or '')}")
                print(f"  {record['stableUrl']}")
        return 0

    if action == "show":
        record = anchor_store.get(args.anchor)
        payload = {
            **record,
            "stableUrl": paragraph_links_mod.stable_url(record["id"]),
            "directUrl": paragraph_links_mod.direct_url(
                record["noteIdentifier"], record["paragraphId"]
            ),
        }
        emit_json(payload) if wants_json(args) else print(payload["stableUrl"])
        return 0

    if action == "delete":
        record = anchor_store.delete(args.anchor)
        payload = {"status": "deleted", "anchorId": record["id"]}
        emit_json(payload) if wants_json(args) else print(C.green(f"deleted: {record['id']}"))
        return 0

    if action == "create":
        selector = _paragraph_create_selector(args)
        link_type = "resilient" if args.resilient else (args.link_type or "apple")
        if link_type == "apple":
            if args.label:
                raise ValueError("--label is available only with --link-type resilient")
            existing_anchors = []
        else:
            setup = resilient_links_mod.status(check_remote=True)
            if not setup.get("available"):
                if args.no_onboard:
                    raise ValueError(
                        "resilient links require setup; run 'notesctl paragraph-link setup'"
                    )
                outcome = link_setup_mod.launch(wait=True)
                if outcome.get("status") != "completed":
                    raise ValueError("resilient-link setup was cancelled")
                setup = resilient_links_mod.status(check_remote=True)
                if not setup.get("available"):
                    raise ValueError("resilient-link setup did not complete successfully")
            existing_anchors = anchor_store.list()
        selector_kind = "match" if selector["match"] is not None else "contains"
        transaction = _execute_paragraph_link_native(
            {
                "schemaVersion": paragraph_link_native_mod.SCHEMA_VERSION,
                "action": "create",
                "noteRef": args.note_ref,
                "folder": args.folder,
                "selector": {
                    "kind": selector_kind,
                    "text": selector[selector_kind],
                },
                "occurrence": args.occurrence,
                "label": args.label,
                "linkType": link_type,
                "existingAnchors": existing_anchors,
            }
        )
        payload = transaction.get("result")
        if not isinstance(payload, dict):
            raise ValueError("Capability Host returned an invalid paragraph-link transaction")
        if link_type == "resilient":
            record = transaction.get("record")
            if not isinstance(record, dict):
                raise ValueError(
                    "Capability Host returned an invalid paragraph-link transaction"
                )
            if payload.get("status") == "created":
                anchor_store.save(record)
            local_url = payload["stableUrl"]
            resilient_url = resilient_links_mod.resilient_url(payload["anchorId"])
            payload.update(
                {
                    "linkType": "resilient",
                    "selectedUrl": resilient_url,
                    "appleUrl": payload["directUrl"],
                    "resilientUrl": resilient_url,
                    "localUrl": local_url,
                    "stableUrl": resilient_url,
                }
            )
    elif action in {"heal", "resolve", "open"}:
        payload = paragraph_links_mod.heal_anchor(
            anchor_store, args.anchor, _execute_paragraph_link_native
        )
        if action == "open":
            payload = paragraph_links_mod.open_healed(payload)
    else:
        raise ValueError(f"Unknown paragraph-link action: {action}")

    if wants_json(args):
        emit_json(payload)
    elif action == "open":
        print(C.green(f"opened: {payload['stableUrl']}"))
    else:
        print(payload.get("selectedUrl") or payload.get("stableUrl"))
        if payload.get("appleUrl") and payload.get("appleUrl") != payload.get("selectedUrl"):
            print(C.dim(payload["appleUrl"]))
    return 0


def emit_url_handler_status(data: dict) -> None:
    color = C.green if data.get("available") else C.red
    print(color(f"NotesCTL Link Service: {'ready' if data.get('available') else 'unavailable'}"))
    print(f"  App: {safe_display(data.get('appPath') or '')}")
    print(f"  Scheme: {'notesctl' if 'notesctl' in data.get('schemes', []) else 'missing'}")
    registration = {True: "registered", None: "unknown"}.get(data.get("registered", False), "not registered")
    print(f"  LaunchServices: {registration}")
    print(
        "  Resolver executable: "
        f"{'ready' if data.get('resolverExecutableReady') else 'missing'}"
    )
    print("  Notes permissions: not required")


def _read_template_input(path: str | None, *, label: str = "template") -> dict:
    if path not in (None, "-"):
        try:
            text = read_bounded_utf8_file(
                path,
                label=label,
                max_bytes=MAX_TEMPLATE_BYTES,
            )
        except ValueError as exc:
            raise TemplateStoreError(str(exc)) from exc
        return read_template_bytes(text.encode("utf-8"), label=label)

    if sys.stdin.isatty():
        raise TemplateStoreError(f"{label} requires --file PATH, --file -, or piped JSON", code="template_input_required")
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    data = stream.read(MAX_TEMPLATE_BYTES + 1)
    if isinstance(data, str):
        data = data.encode("utf-8")
    return read_template_bytes(data, label=label)


def _load_template_name(name: str, store) -> dict:
    if name == STANDARD_TEMPLATE_NAME:
        return standard_template()
    return store.load(name)


def _emit_service_status(data: dict) -> None:
    from . import preferences as preferences_mod

    editor = data["editor"]
    resolver = data["resolver"]
    auto_serve = data["preferences"][preferences_mod.TAILNET_AUTO_SERVE]
    print(C.bold("Tailnet services"))
    print(f"  tailnet.auto-serve: {'on' if auto_serve else 'off'}")
    for label, ready, origin in (
        ("template editor", editor["available"], editor["origin"] if editor["published"] else None),
        ("link resolver", resolver["available"], resolver.get("baseUrl")),
    ):
        mark = C.green("running") if ready else C.dim("stopped")
        print(f"  {label}: {mark}")
        if origin:
            print(f"    {safe_display(origin)}")
    if editor["available"]:
        print(C.dim("  Editor URL with its token: notesctl template editor --service-url"))
    elif auto_serve:
        print(C.dim("  Reconcile the editor: notesctl config set tailnet.auto-serve true"))


def _preference_text(value: object) -> str:
    """Render for a shell in the form ``config set`` accepts back."""

    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _keep_editor_off_mcp_port(port: object) -> None:
    """Refuse the MCP endpoint's port: pages there could read the editor's stored token."""

    from notesctl.mcp.tailscale import configured_https_port

    if port == configured_https_port():
        raise ValueError(
            f"port {port} serves NotesCTL's MCP endpoint to your other devices; choose another port for the editor"
        )


def run_config_command(args: argparse.Namespace) -> int:
    from . import preferences as preferences_mod
    from . import services as services_mod

    action = args.config_action

    if action == "list":
        entries = preferences_mod.describe()
        if wants_json(args):
            emit_json({"status": "ok", "preferences": entries})
        else:
            emit_table(
                [
                    {
                        **entry,
                        "value": _preference_text(entry["value"]),
                        "default": _preference_text(entry["default"]),
                    }
                    for entry in entries
                ],
                columns=[
                    ("name", "PREFERENCE"),
                    ("value", "VALUE"),
                    ("default", "DEFAULT"),
                    ("source", "SOURCE"),
                    ("summary", "WHAT IT DOES"),
                ],
            )
        return 0

    if action == "get":
        value = preferences_mod.get(args.name)
        if wants_json(args):
            emit_json({"status": "ok", "name": args.name, "value": value})
        else:
            print(_preference_text(value))
        return 0

    if action == "status":
        data = services_mod.status()
        emit_json(data) if wants_json(args) else _emit_service_status(data)
        return 0

    if action in {"set", "unset"}:
        if args.name == preferences_mod.TAILNET_EDITOR_PORT:
            _keep_editor_off_mcp_port(
                preferences_mod.parse_value(args.name, args.value)
                if action == "set"
                else preferences_mod.key_for(args.name).default
            )
        if action == "set":
            result = preferences_mod.set_value(args.name, args.value)
        else:
            result = preferences_mod.unset(args.name)
        # Only the tailnet preferences drive the services; any other key never
        # starts or stops a launchd job. Setting one again, even unchanged, is
        # how a user retries after Tailscale comes back.
        reconcile = args.name in {preferences_mod.TAILNET_AUTO_SERVE, preferences_mod.TAILNET_EDITOR_PORT}
        applied = None
        if reconcile:
            # Moving the editor's port strands the route on the old one.
            if args.name == preferences_mod.TAILNET_EDITOR_PORT and result["changed"]:
                services_mod.disable_editor(https_port=result["previous"])
            try:
                applied = services_mod.apply_preferences()
            except services_mod.ServiceError as exc:
                result = {**result, "applied": {"status": "error", "message": str(exc)}}
            else:
                result = {**result, "applied": applied}
        if wants_json(args):
            emit_json(result)
        else:
            print(C.green(f"{result['name']} = {_preference_text(result['value'])}"))
            if isinstance(applied, dict):
                _emit_service_status(services_mod.status())
            elif reconcile:
                print(C.yellow(result["applied"]["message"]))
        return 0

    raise ValueError(f"unknown config action: {action}")


def run_template_command(args: argparse.Namespace) -> int:
    from . import preferences as preferences_mod
    from . import services as services_mod
    from .template_store import TemplateStore

    action = args.template_action
    store = TemplateStore()

    if action == "list":
        templates = store.list()
        if wants_json(args):
            emit_json(templates)
        else:
            emit_table(
                templates,
                [("name", "Name"), ("description", "Description"), ("schemaVersion", "Version"), ("modified", "Modified")],
            )
        return 0

    if action == "show":
        emit_json(_load_template_name(args.name, store))
        return 0

    if action == "validate":
        if args.name and args.file is not None:
            raise ValueError("template validate accepts a saved NAME or --file, not both")
        if args.name:
            template = _load_template_name(args.name, store)
        else:
            template = _read_template_input(args.file, label="template")
        normalized = validate_template(template)
        payload = {
            "status": "ok",
            "valid": True,
            "schemaVersion": normalized["schemaVersion"],
            "warnings": [],
        }
        if wants_json(args):
            emit_json(payload)
        else:
            print(C.green(f"Template is valid (schema {normalized['schemaVersion']})."))
        return 0

    if action == "save":
        if args.name == STANDARD_TEMPLATE_NAME:
            raise TemplateStoreError("standard-markdown is built in and cannot be replaced", code="reserved_template_name")
        template = _read_template_input(args.file, label="template")
        result = store.save(args.name, template, force=args.force)
        if wants_json(args):
            emit_json(result)
        else:
            print(C.green(f"{result['status']}: {result['name']}"))
        return 0

    if action == "delete":
        if args.name == STANDARD_TEMPLATE_NAME:
            raise TemplateStoreError("standard-markdown is built in and cannot be deleted", code="reserved_template_name")
        result = store.delete(args.name)
        if wants_json(args):
            emit_json(result)
        else:
            print(C.green(f"deleted: {result['name']}"))
        return 0

    if action == "editor":
        if args.service_url:
            conflicting = [
                name
                for name, value in (
                    ("--file", args.file),
                    ("--tailnet", args.tailnet or None),
                    ("--tailnet-port", args.tailnet_port),
                )
                if value is not None
            ]
            if conflicting:
                raise ValueError(
                    f"--service-url reads the running service and cannot be combined with {', '.join(conflicting)}"
                )
            if args.editor_template and args.editor_template != STANDARD_TEMPLATE_NAME:
                store.load(args.editor_template)
            try:
                url = services_mod.editor_service_url(args.editor_template)
            except services_mod.ServiceError as exc:
                return _report_runtime_error(
                    args, exc, code="service_unavailable"
                )
            if wants_json(args):
                emit_json({"status": "ok", "url": url})
            else:
                print(url)
            return 0
        if args.editor_template and args.file is not None:
            raise ValueError("template editor accepts --template or --file, not both")
        if args.tailnet_port is not None and not args.tailnet:
            raise ValueError("--tailnet-port requires --tailnet")
        initial_name = None
        initial_template = None
        if args.editor_template:
            # Validate before starting the server; the UI can then fetch the
            # portable stored form by its name.
            if args.editor_template != STANDARD_TEMPLATE_NAME:
                store.load(args.editor_template)
            initial_name = args.editor_template
        elif args.file is not None:
            initial_template = _read_template_input(args.file, label="template")
        from .template_editor import run_editor

        tailnet_port = None
        if args.tailnet:
            tailnet_port = args.tailnet_port or preferences_mod.get(preferences_mod.TAILNET_EDITOR_PORT)
            _keep_editor_off_mcp_port(tailnet_port)

        try:
            return run_editor(
                port=args.port,
                idle_timeout=args.idle_timeout,
                open_browser=not args.no_open,
                json_output=wants_json(args),
                store=store,
                initial_template=initial_template,
                initial_name=initial_name,
                tailnet_port=tailnet_port,
            )
        # The Capability Host archive forbids importing tailnet from this
        # module, so name the error through the services module it allows.
        except services_mod.tailnet.TailnetError as exc:
            # Tailscale is missing or signed out, or the port is taken. The
            # editor served nothing, so report it like any unpublished service.
            return _report_runtime_error(args, exc, code="service_unavailable")

    raise ValueError(f"Unknown template action: {action}")


def _validate_export_arguments(args: argparse.Namespace) -> None:
    if args.note_id is not None and args.folder is not None:
        raise ValueError("export accepts --note or --folder, not both")
    if args.template and args.template_file is not None:
        raise ValueError("export accepts --template or --template-file, not both")

    has_template = bool(args.template or args.template_file is not None)
    if has_template and args.export_format not in (None, "markdown"):
        raise ValueError("export templates can only be used with Markdown")
    effective_format = args.export_format or ("markdown" if has_template else "json")
    if args.output and effective_format == "json":
        raise ValueError(
            "export --output requires --export-format markdown or html, or a Markdown template"
        )
    if args.no_embed_assets and effective_format != "html":
        raise ValueError("export --no-embed-assets requires --export-format html")
    if args.no_embed_assets and not args.output:
        raise ValueError("export --no-embed-assets requires --output")
    if args.no_header and (has_template or effective_format != "markdown"):
        raise ValueError("export --no-header requires --export-format markdown without a template")
    sidecar_html = effective_format == "html" and bool(args.no_embed_assets)
    if args.assets_dir and not (has_template or sidecar_html):
        raise ValueError(
            "export --assets-dir requires templated Markdown or non-embedded HTML"
        )


def _prepare_export_template(args: argparse.Namespace) -> None:
    _validate_export_arguments(args)

    args.loaded_template = None
    if args.template:
        from .template_store import TemplateStore

        args.loaded_template = validate_template(_load_template_name(args.template, TemplateStore()))
        # The storage slug is the stable CLI identity even when a portable
        # template omits its optional display name.
        args.loaded_template["name"] = args.template
    elif args.template_file is not None:
        args.loaded_template = validate_template(_read_template_input(args.template_file, label="template"))


def run_paper_svg_analysis(args: argparse.Namespace) -> int:
    """Emit one inert SVG normalization receipt without touching Notes."""

    from .svg_import import analyze_svg

    source = read_private_input_file(
        args.analyze_svg,
        label="paper --analyze-svg input",
    )
    plan = analyze_svg(source)
    receipt = {"status": "ok", **plan.as_dict()}
    if wants_json(args):
        emit_json(receipt)
    else:
        print(
            f"{plan.classification}: {plan.analysis_digest} "
            f"({plan.canonical_normalized_bytes} normalized bytes)"
        )
    return 0


def _raise_svg_policy_error(
    code: str,
    message: str,
    plan: SVGImportPlan,
    **details: object,
) -> None:
    from .svg_import import SVGImportError

    raise SVGImportError(
        code,
        message,
        {
            "analysisDigest": plan.analysis_digest,
            "classification": plan.classification,
            "requiredLosses": plan.required_losses,
            **details,
        },
    )


def _paper_svg_drawing(
    args: argparse.Namespace,
) -> tuple[dict, dict]:
    from .svg_import import analyze_svg

    source = read_private_input_file(args.from_svg, label="paper SVG")
    plan = analyze_svg(source)
    accepted_losses = list(dict.fromkeys(args.allow_svg_loss))

    if (
        args.if_svg_analysis is not None
        and args.if_svg_analysis != plan.analysis_digest
    ):
        _raise_svg_policy_error(
            "svg_analysis_conflict",
            "SVG analysis digest does not match the current source",
            plan,
            providedDigest=args.if_svg_analysis,
        )
    if not plan.importable:
        _raise_svg_policy_error(
            "svg_not_importable",
            "SVG contains no drawable output",
            plan,
        )
    if accepted_losses and args.if_svg_analysis is None:
        _raise_svg_policy_error(
            "svg_analysis_required",
            "--allow-svg-loss requires the exact --if-svg-analysis digest",
            plan,
            acceptedLosses=accepted_losses,
        )
    unexpected_losses = [
        loss for loss in accepted_losses if loss not in plan.required_losses
    ]
    if unexpected_losses:
        _raise_svg_policy_error(
            "svg_lossy_import_refused",
            "SVG import received unreported visible-loss modes",
            plan,
            acceptedLosses=accepted_losses,
            unexpectedLosses=unexpected_losses,
        )
    missing_losses = [
        loss for loss in plan.required_losses if loss not in accepted_losses
    ]
    if missing_losses:
        _raise_svg_policy_error(
            "svg_lossy_import_refused",
            "SVG import would require unaccepted visible-loss modes",
            plan,
            acceptedLosses=accepted_losses,
            missingLosses=missing_losses,
        )

    receipt = plan.as_dict()
    receipt["acceptedLosses"] = accepted_losses
    drawing = plan.drawing_for_write(
        analysis_digest=plan.analysis_digest,
        accepted_losses=accepted_losses,
    )
    return drawing, receipt


def run_paper_creation(args: argparse.Namespace) -> int:
    """Create Paper content after local source validation and SVG policy checks."""

    if not private_enabled(args):
        private_mod.require_private(False)
    if args.from_svg is not None:
        drawing, svg_receipt = _paper_svg_drawing(args)
        private_mod.require_private(True)
        payload = _add_private_scope_guard(
            {
                "action": "add_paper",
                "identifier": args.note_id,
                "drawing": drawing,
            },
            args,
        )
        result = private_mod.private_call_result(payload)
        return _emit_write(
            args,
            {
                "status": result.status,
                **result.data,
                "svgAnalysis": svg_receipt,
            },
        )

    spec = load_user_json(
        read_private_input_file(
            args.drawing_json,
            label="paper drawing JSON",
        ),
        label="paper drawing JSON",
    )
    if not isinstance(spec, dict):
        raise ValueError("paper drawing JSON must be an object")
    drawing = spec.get("drawing", spec)
    if not isinstance(drawing, dict):
        raise ValueError("paper drawing JSON 'drawing' must be an object")
    private_mod.require_private(True)
    payload = _add_private_scope_guard(
        {"action": "add_paper", "identifier": args.note_id, "drawing": drawing},
        args,
    )
    result = private_mod.private_call_result(payload)
    return _emit_write(args, {"status": result.status, **result.data})


def run_read_command(store: NotesStore, args: argparse.Namespace) -> int:
    from .notes_proto import GALLERY_UTI
    from .store import attachments_in_body_order

    command = args.command
    word_counts = bool(getattr(args, "word_counts", False))
    if command == "accounts":
        emit(store.accounts(), account_columns(), args)
    elif command == "folders":
        if getattr(args, "tree", False):
            data = store.folder_tree(include_deleted=args.include_deleted)
            emit_json(data) if wants_json(args) else emit_folder_tree(data)
        else:
            emit(store.folders(include_deleted=args.include_deleted), folder_columns(), args)
    elif command == "folder-tree":
        data = store.folder_tree()
        emit_json(data) if wants_json(args) else emit_folder_tree(data)
    elif command in {"notes", "recent"}:
        data = store.notes(
            limit=args.limit,
            folder=getattr(args, "folder", None),
            include_deleted=getattr(args, "include_deleted", False),
            since=getattr(args, "since", None),
            changed_after=getattr(args, "changed_after", None),
            word_counts=word_counts,
        )
        emit(data, note_columns(word_counts=word_counts), args)
    elif command == "pinned":
        data = store.pinned(limit=args.limit, word_counts=word_counts)
        emit(data, note_columns(word_counts=word_counts), args)
    elif command == "show":
        data = store.get_note(args.note_id)
        if wants_json(args):
            emit_json(data)
        elif getattr(args, "markdown", False):
            markdown = safe_display(data.get("markdown") or data.get("body") or "")
            print(_maybe_wrap(markdown, getattr(args, "wrap", 0)))
        else:
            emit_note(data, wrap=getattr(args, "wrap", 0))
    elif command == "search":
        structured = getattr(args, "structured_query", None)
        report = store.search_report(
            structured if structured is not None else args.query,
            structured=structured is not None, limit=args.limit,
            folder=getattr(args, "folder", None),
            scan_limit=10000 if args.all else args.scan_limit, word_counts=word_counts,
        )
        report["sync"] = store.sync_status()
        report["warnings"].extend(report["sync"]["warnings"])
        if args.report:
            emit_json(report)
        else:
            emit(report["notes"], note_columns(word_counts=word_counts), args)
            for warning in report["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
    elif command == "sync-status" and (args.note_id is not None or args.receipt is not None):
        from . import note_sync

        receipt = note_sync.Receipt.decode(args.receipt) if args.receipt is not None else None
        report = note_sync.observe(store, note=args.note_id, receipt=receipt, wait=args.wait or 0)
        if wants_json(args):
            emit_json(report)
        else:
            print(f"Sync state: {report['state']} ({report['reason']})")
            print(report["message"])
            if report["timedOut"]:
                print(f"Still pending after {args.wait} seconds.")
            if report["state"] == "upload_observed":
                print("This does not show that another device has the change.")
            for warning in report["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
    elif command == "sync-status":
        report = store.sync_status()
        if wants_json(args):
            emit_json(report)
        else:
            print(f"Local sync observation: {report['state']}")
            print("Upload and download completion are not verified.")
            for warning in report["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
    elif command == "fetch-attachment":
        emit_json(store.fetch_attachment(args.note_id, args.attachment_identifier, max_bytes=args.max_bytes))
    elif command == "attachments":
        if getattr(args, "first_image", False):
            first = store.first_image(args.note_id)
            if first and getattr(args, "export_dir", None):
                # Export the exact file the report named. Letting the exporter
                # re-resolve a source would let the copy disagree with `path`,
                # and `exportedKind` says plainly when the only file on disk was
                # the thumbnail rather than the image itself.
                source = first["path"]
                first["exportedTo"] = (
                    store.export_attachment(
                        first["attachmentId"], args.export_dir, source_path=source, note_id=args.note_id
                    )
                    if source
                    else None
                )
                first["exportedKind"] = (
                    None
                    if first["exportedTo"] is None
                    else "preview"
                    if source == first["previewPath"]
                    else "asset"
                )
            if wants_json(args):
                emit_json(first)
            elif first:
                emit_table([first], first_image_columns("exportedTo" in first))
            else:
                print(C.dim("No image attachment in this note."))
            return 0
        data = store.attachments(note_id=args.note_id)
        if getattr(args, "export_dir", None):
            # A gallery has no file of its own; its images are child rows the
            # listing hides. Each follows its gallery here so it is exported.
            children: dict[int, list[dict]] = {}
            for child in store.attachments(note_id=args.note_id, include_children=True):
                if child.get("parentAttachmentId") is not None:
                    children.setdefault(child["parentAttachmentId"], []).append(child)
            expanded: list[dict] = []
            for attachment in data:
                expanded.append(attachment)
                if attachment.get("uti") == GALLERY_UTI:
                    expanded.extend(sorted(children.get(attachment["id"], []), key=lambda child: child["id"]))
            data = expanded
            # One unexportable attachment is reported on its row and the rest
            # still export; the command then exits 1.
            failed = False
            for attachment in data:
                try:
                    written = store.export_attachment(attachment["id"], args.export_dir, note_id=attachment["noteId"])
                except (OSError, ValueError) as exc:
                    written = None
                    attachment["exportError"] = str(exc)
                    failed = True
                attachment["exportedTo"] = written
            emit(data, attachment_columns(), args)
            return 1 if failed else 0
        emit(data, attachment_columns(), args)
    elif command == "smart-folders":
        if wants_json(args):
            emit_json(store.smart_folders())
        else:
            emit_smart_folders(store.smart_folders())
    elif command == "tags":
        emit(store.tags(), tag_columns(), args)
    elif command == "quick-notes":
        data = store.quick_notes(limit=args.limit, word_counts=word_counts)
        emit(data, note_columns(word_counts=word_counts), args)
    elif command == "trash":
        emit(store.trash(limit=args.limit, include_tombstoned=getattr(args, "all", False)), note_columns(), args)
    elif command == "locked":
        emit(store.locked_notes(), note_columns(), args)
    elif command == "links":
        if getattr(args, "note_id", None):
            data = store.note_links(args.note_id)
        else:
            data = store.account_links(
                account=getattr(args, "account", None),
                folder=getattr(args, "folder", None),
                include_inline=getattr(args, "include_inline", False),
            )
        emit(data, link_columns(), args)
    elif command == "reveal":
        target = store.scripting_object(args.kind, args.identifier)
        fields = {"kind": args.kind, "id": target["automationId"], "separately": args.separately}
        if args.kind == "attachment":
            note = store.scripting_object("note", args.note_id)
            if target["noteId"] != note["id"]:
                raise ValueError("Attachment does not belong to the requested note")
            fields["noteId"] = note["automationId"]
        report = bridge_mod.ui_command("reveal_object", **fields)
        report["identifier"] = target["identifier"]
        emit_json(report) if wants_json(args) else print(f"Notes.app accepted reveal for {target['identifier']}")
    elif command == "open":
        note = store.get_note(args.note_id)
        link = note.get("deepLink") or f"applenotes://showNote?identifier={note.get('identifier')}"
        if getattr(args, "launch", False):
            launched = subprocess.run(
                ["/usr/bin/open", link],
                capture_output=True,
                text=True,
                check=False,
            )
            if launched.returncode != 0:
                detail = (launched.stderr or launched.stdout or "").strip()
                raise NotesStoreError(
                    f"could not launch Notes.app: {detail or 'open failed'}"
                )
        emit_json({"deepLink": link}) if wants_json(args) else print(link)
    elif command == "table":
        from . import table_decode

        note = store.get_note(args.note_id)
        tables = []
        for att in attachments_in_body_order(note):
            if att.get("kind") == "table":
                blob = store.attachment_mergeable_data(att["id"])
                decoded = table_decode.decode_table(blob) if blob else None
                if decoded:
                    tables.append(decoded)
        if wants_json(args):
            emit_json({"noteId": note["id"], "tables": tables})
        else:
            for tbl in tables:
                print(safe_display(table_decode.table_to_markdown(tbl)))
                print()
            if not tables:
                print(C.dim("No tables in this note."))
    elif command == "drawing":
        from . import drawing_svg, pencilkit

        note = store.get_note(args.note_id)
        drawings = []
        for att in attachments_in_body_order(note):
            uti = (att.get("uti") or "")
            if uti.lower().startswith("com.apple.drawing"):
                blob = store.attachment_mergeable_data(att["id"])
                if not blob:
                    continue
                entry: dict = {"attachmentId": att["id"], "attachmentIdentifier": att.get("identifier"), "uti": uti}
                try:
                    entry.update(pencilkit.decode_blob(blob))
                except pencilkit.PencilKitError as exc:
                    entry["error"] = str(exc)
                drawings.append(entry)
        if getattr(args, "svg", False):
            svg = drawing_svg.join_svg_documents(
                [drawing_svg.drawing_to_svg(d) for d in drawings if d.get("strokes")]
            )
            emit_json({"noteId": note["id"], "svg": svg, "drawingCount": len(drawings)}) if wants_json(args) else print(svg)
        else:
            emit_json({"noteId": note["id"], "drawings": drawings})
    elif command == "paper":
        from . import drawing_svg, paper as paper_mod

        payload = paper_mod.decode_note_papers(store, args.note_id)
        drawings = payload.get("drawings") or []
        png_out = getattr(args, "png_out", None)
        if png_out:
            if len(drawings) != 1:
                raise NotesStoreError("paper --png requires exactly one com.apple.paper attachment in the note")
            written = paper_mod.export_decoded_png(drawings[0], png_out)
            if wants_json(args):
                emit_json({"noteId": payload["noteId"], "png": str(written), "drawings": drawings})
            else:
                print(written)
        elif getattr(args, "svg", False):
            svg = drawing_svg.join_svg_documents([paper_mod.paper_drawing_to_svg(d) for d in drawings])
            if wants_json(args):
                emit_json({"noteId": payload["noteId"], "svg": svg, "drawingCount": len(drawings)})
            else:
                print(svg)
        else:
            emit_json(payload)
    elif command == "transcribe":
        return run_transcribe(store, args)
    elif command == "stats":
        data = store.stats()
        emit_json(data) if wants_json(args) else emit_stats(data)
    elif command == "export":
        return run_export(store, args)
    else:
        raise ValueError(f"Unknown command: {command}")
    return 0


def run_export(store: NotesStore, args: argparse.Namespace) -> int:
    from . import html_export

    if getattr(args, "note_id", None) is not None:
        data = [store.get_note(args.note_id)]
    else:
        data = store.export_notes(folder=args.folder, limit=args.limit)

    template = getattr(args, "loaded_template", None)
    if template is not None:
        from .template_render import render_template_export

        result = render_template_export(
            store,
            data,
            template,
            output_path=getattr(args, "output", None),
            assets_dir=getattr(args, "assets_dir", None),
        )
        payload_result = dict(result)
        if result.get("output"):
            payload_result.pop("markdown", None)
        payload = {"status": "ok", "format": "markdown", **payload_result}
        if wants_json(args):
            emit_json(payload)
        elif result.get("output"):
            print(f"Wrote {result['count']} notes to {result['output']}")
        else:
            print(safe_display(result.get("markdown") or ""), end="")
        if not wants_json(args):
            for warning in result.get("warnings") or []:
                code = warning.get("code") or "export_warning"
                detail = warning.get("message") or "Template export warning"
                context = []
                if warning.get("noteId") is not None:
                    context.append(f"note {warning['noteId']}")
                if warning.get("attachmentIdentifier"):
                    context.append(f"attachment {warning['attachmentIdentifier']}")
                suffix = f" ({', '.join(context)})" if context else ""
                print(C.yellow(f"warning[{code}]: {detail}{suffix}"), file=sys.stderr)
        return 0

    fmt = args.export_format or "json"
    if fmt == "html":
        no_embed_assets = bool(getattr(args, "no_embed_assets", False))
        if no_embed_assets:
            from .html_sidecar import HTMLSidecarWriter

            with HTMLSidecarWriter(
                args.output,
                getattr(args, "assets_dir", None),
            ) as sidecar:
                rendered = html_export.render_notes_html(
                    data,
                    store=store,
                    embed_assets=False,
                    asset_resolver=sidecar.resolve,
                )
                reported_output, _hosted = write_output_text(args.output, rendered)
        else:
            rendered = html_export.render_notes_html(
                data,
                store=store,
                embed_assets=True,
            )
            if getattr(args, "output", None):
                reported_output, _hosted = write_output_text(args.output, rendered)

        if getattr(args, "output", None):
            emit_json({"format": "html", "count": len(data), "output": reported_output}) if wants_json(args) else print(f"Wrote {len(data)} notes to {reported_output}")
        else:
            emit_json({"format": "html", "count": len(data), "html": rendered}) if wants_json(args) else print(safe_display(rendered), end="")
        return 0
    if fmt == "markdown":
        rendered = render_markdown_export(data, header=not args.no_header)
        if getattr(args, "output", None):
            reported_output, hosted = write_output_text(args.output, rendered)
            if wants_json(args):
                emit_json({
                    "format": "markdown",
                    "count": len(data),
                    "output": reported_output if hosted else os.path.abspath(reported_output),
                })
            else:
                print(f"Wrote {len(data)} notes to {reported_output}")
        elif wants_json(args):
            emit_json({"format": "markdown", "count": len(data), "markdown": rendered})
        else:
            print(rendered, end="")
        return 0
    emit_json({"format": "json", "count": len(data), "notes": data})
    return 0


def run_transcribe(store: NotesStore, args: argparse.Namespace) -> int:
    note = store.get_note(args.note_id)
    audio = [att for att in note.get("attachments", []) if att.get("kind") == "audio"]
    if not audio:
        raise NotesStoreError("No voice recordings found in this note.")

    if getattr(args, "stored", False):
        private_mod.require_private(private_enabled(args) or getattr(args, "stored", False))
        results = []
        for att in audio:
            res = private_mod.private_call_result({"action": "get_transcript", "attachmentIdentifier": att.get("identifier")})
            results.append({"attachment": att.get("identifier"), **res.data})
        emit_json({"noteId": note["id"], "transcripts": results}) if wants_json(args) else _print_transcripts(results)
        return 0

    helper = resolve_binary_path(__file__, "notesctl-transcribe", "NOTESCTL_TRANSCRIBE_PATH")
    if not helper or not helper.is_file() or not os.access(helper, os.X_OK):
        raise NotesStoreError(
            "notesctl-transcribe helper is not installed or executable. Run ./install.sh."
        )

    results = []
    for att in audio:
        attachment = att.get("identifier")
        paths = att.get("paths") or []
        if not paths:
            results.append(
                {
                    "attachment": attachment,
                    "status": "error",
                    "code": "asset_unavailable",
                    "message": "no asset file on disk",
                }
            )
            continue
        try:
            from .sealed_runtime import run_bundled_native

            proc = run_bundled_native(
                [str(helper), paths[0], "--locale", args.locale],
                expected_target="bin/notesctl-transcribe",
                capture_output=True,
                text=True,
                timeout=600,
            )
        except subprocess.TimeoutExpired:
            results.append(
                {
                    "attachment": attachment,
                    "status": "error",
                    "code": "transcription_timeout",
                    "message": "transcription timed out after 600 seconds",
                }
            )
            continue
        except OSError as exc:
            results.append(
                {
                    "attachment": attachment,
                    "status": "error",
                    "code": "helper_launch_failed",
                    "message": str(exc),
                }
            )
            continue
        payload = _transcribe_helper_payload(proc)
        results.append({**payload, "attachment": attachment})

    success_count = sum(item.get("status") == "ok" for item in results)
    if success_count == len(results):
        status = "ok"
    elif success_count:
        status = "partial"
    else:
        status = "error"
    response = {"status": status, "noteId": note["id"], "transcripts": results}
    emit_json(response) if wants_json(args) else _print_transcripts(results)
    return 0 if status == "ok" else 1


def _transcribe_helper_payload(proc: subprocess.CompletedProcess[str]) -> dict:
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, RecursionError):
        detail = stderr or "helper emitted invalid or empty JSON"
        return {
            "status": "error",
            "code": "invalid_helper_response",
            "message": detail[:500],
            "returnCode": proc.returncode,
        }

    if not isinstance(payload, dict):
        return {
            "status": "error",
            "code": "invalid_helper_response",
            "message": "transcription helper response must be a JSON object",
            "returnCode": proc.returncode,
        }

    helper_status = payload.get("status")
    if proc.returncode != 0:
        if helper_status == "error":
            result = dict(payload)
            if not isinstance(result.get("code"), str) or not result["code"]:
                result["code"] = "transcription_failed"
            if not isinstance(result.get("message"), str) or not result["message"]:
                result["message"] = stderr or "transcription helper failed"
            result["returnCode"] = proc.returncode
            return result
        return {
            "status": "error",
            "code": "invalid_helper_response",
            "message": (
                f"transcription helper exited {proc.returncode} without a valid error response"
            ),
            "returnCode": proc.returncode,
        }

    if helper_status == "error":
        result = dict(payload)
        if not isinstance(result.get("code"), str) or not result["code"]:
            result["code"] = "transcription_failed"
        if not isinstance(result.get("message"), str) or not result["message"]:
            result["message"] = stderr or "transcription helper reported an error"
        result["returnCode"] = proc.returncode
        return result
    if helper_status != "ok" or not isinstance(payload.get("transcript"), str):
        return {
            "status": "error",
            "code": "invalid_helper_response",
            "message": "transcription helper success requires status=ok and a transcript string",
            "returnCode": proc.returncode,
        }
    return payload


def _print_transcripts(results: list[dict]) -> None:
    for item in results:
        if item.get("transcript"):
            print(safe_display(item["transcript"]))
        else:
            print(C.yellow(f"[{item.get('attachment', '?')}] {item.get('message') or item.get('status') or 'no transcript'}"))


WRITE_COMMANDS = {
    "batch",
    "create", "append", "prepend", "import-markdown", "attach", "move", "delete", "mkfolder", "sync-nudge", "sync-push",
    "compose", "edit",
    "pin", "unpin", "add-tag", "remove-tag", "checklist", "check", "uncheck", "link", "link-section", "rename",
    "add-table", "highlight", "rmfolder", "smart-folder",
}


def _checklist_item_text(identifier: str, index: int, expected: str | None) -> str:
    """The text `show` gives the item at ``index``, refused when it is no longer ``expected``.

    A widget or workspace shown earlier sends the index it saw. If items were added or
    removed since, the same index names another item, which must not change instead.
    Items are numbered the way the native helper counts them: every checklist
    paragraph in body order, empty ones included. The helper gets the text too,
    and refuses a row that does not have it.
    """

    with NotesStore() as store:
        blocks = store.get_note(identifier).get("blocks") or []
    items = [
        block.get("text") or ""
        for block in blocks
        if isinstance(block, dict) and "checklist" in (block.get("style"), block.get("type"))
    ]
    actual = items[index] if index < len(items) else None
    if expected is not None and actual != expected:
        found = "no item" if actual is None else f"{actual!r}"
        raise PrivateError(
            f"Checklist item {index} is now {found}, not {expected!r}. The note changed; read it again and retry.",
            code="conflict",
        )
    if actual is None:
        raise PrivateError(f"The note has no checklist item {index}; items count from 0.", code="invalid_request")
    return actual


def _require_exactly_one(command: str, subject: str, choices: list[tuple[str, bool]]) -> None:
    selected = [label for label, present in choices if present]
    if len(selected) != 1:
        labels = " or ".join(label for label, _ in choices)
        raise ValueError(f"{command} requires exactly one {subject}: {labels}")


def _require_at_most_one(command: str, subject: str, choices: list[tuple[str, bool]]) -> None:
    selected = [label for label, present in choices if present]
    if len(selected) > 1:
        labels = " or ".join(label for label, _ in choices)
        raise ValueError(f"{command} accepts at most one {subject}: {labels}")


def _require_reviewed_write(args: argparse.Namespace, payload: dict) -> None:
    """Enforce plan/apply at the public CLI while keeping explicit advanced writes."""
    dry_run = bool(payload.get("dryRun"))
    revision = payload.get("ifRevision")
    unguarded = bool(getattr(args, "unguarded", False))
    if unguarded and (dry_run or revision is not None):
        raise ValueError("--unguarded cannot be combined with --dry-run or --if-revision")
    if not dry_run and not revision and not unguarded:
        raise PrivateError(
            "A reviewed revision is required. Run the identical command with --dry-run, "
            "then apply with --if-revision revisionBefore. --unguarded explicitly retains "
            "the advanced write path without that protection.", code="revision_required",
        )
    if revision is not None and (not isinstance(revision, str) or not revision.strip()):
        raise ValueError("--if-revision must not be empty")
    if unguarded:
        print("warning: Explicit unguarded write; changes since your last read are not protected.", file=sys.stderr)


def _guarded_private_write(payload: dict, timeout: int) -> private_mod.PrivateResult:
    """Run one single-note deep write and add the receipt sync-status --receipt checks."""
    from . import note_sync

    before = note_sync.before_write(payload)
    result = private_mod.private_call_result(payload, timeout=timeout)
    receipt = note_sync.after_write(before, result.data)
    if receipt is None:
        return result
    return private_mod.PrivateResult(result.status, {**result.data, "syncReceipt": receipt})


def _public_review_options(args: argparse.Namespace) -> dict:
    return {"dry_run": bool(args.dry_run), "if_revision": args.if_revision, "unguarded": bool(args.unguarded)}


def _rewrite_through_notes(
    args: argparse.Namespace, action: str, content: str, ref: str | None, title: str | None
) -> bridge_mod.BridgeResult:
    """Run append, prepend, or import-markdown --append-*, unless the note would lose something.

    Notes.app rebuilds the whole note from HTML for these, which drops checklists,
    tags, native styles, and more. Such a note is refused on the dry run too.
    """
    with NotesStore() as store:
        if not ref:
            matches = store.find_notes_by_exact_title(title or "", limit=1, scan_limit=sys.maxsize)
            if not matches:
                raise ValueError(f"No note is titled {title!r}")
            ref = matches[0]["identifier"]
        checked = store.html_rewrite_check(ref)
    if checked["locked"]:
        raise bridge_mod.BridgeError("Cannot modify a locked note", code="unsupported_note")
    if checked["losses"]:
        safe = f"notesctl compose --mode {'prepend' if action == 'prepend_note' else 'append'} --id {checked['identifier']}"
        if "attachments" in checked["losses"]:
            safe += " --preserve-attachments"
        elif action == "append_html":
            safe += f", or notesctl --private import-markdown --append-to {checked['identifier']}"
        raise bridge_mod.BridgeError(
            f"{args.command} changed nothing. It rebuilds the whole note, which would lose what "
            f"this note has: {', '.join(checked['losses'])}. Use a deep write, which keeps all of it: {safe}",
            code="unsupported_note",
        )
    return bridge_mod.rewrite_note(
        action, content, checked, _public_write_timeout(args),
        dry_run=bool(args.dry_run), if_revision=args.if_revision,
    )


def _write_review_flags(args: argparse.Namespace) -> dict:
    flags = {}
    if getattr(args, "dry_run", False):
        flags["dryRun"] = True
    if getattr(args, "if_revision", None) is not None:
        flags["ifRevision"] = args.if_revision
    return flags


def _validate_write_arguments(args: argparse.Namespace, use_private: bool) -> None:
    command = args.command
    has_scope_guard = getattr(args, "scope_guard", None) is not None
    has_direct_folder_guard = (
        getattr(args, "if_folder_identifier", None) is not None
    )
    if (has_scope_guard or has_direct_folder_guard) and command != "compose" and not use_private:
        raise ValueError(
            f"{command} scope guards require --private"
        )

    if command == "create" and args.account is not None and not use_private:
        raise ValueError("create --account requires --private")

    if command == "delete":
        if args.guard_note is not None and not use_private:
            raise ValueError("delete --guard-note requires --private")
        if args.if_guard_revision is not None and not use_private:
            raise ValueError("delete --if-guard-revision requires --private")
        if args.if_revision is not None and not args.if_revision.strip():
            raise ValueError("delete --if-revision cannot be empty")
        if args.guard_note is not None and not args.guard_note.strip():
            raise ValueError("delete --guard-note cannot be empty")
        if args.if_guard_revision is not None and not args.if_guard_revision.strip():
            raise ValueError("delete --if-guard-revision cannot be empty")
        if args.guard_note is not None and args.guard_note.strip() == args.note_ref.strip():
            raise ValueError("delete --guard-note must identify a different note")
        if args.if_guard_revision is not None and args.guard_note is None:
            raise ValueError("delete --if-guard-revision requires --guard-note")
        if args.guard_note is not None and not args.dry_run:
            if args.if_revision is None or args.if_guard_revision is None:
                raise ValueError(
                    "delete --guard-note apply requires both --if-revision and "
                    "--if-guard-revision"
                )
        if args.if_guard_revision is not None and args.dry_run:
            raise ValueError("delete --if-guard-revision is apply-only; remove --dry-run")

    if command == "edit" and not use_private:
        raise ValueError("edit requires --private")
    if command == "edit" and args.blocks is not None and args.blocks_file is not None:
        raise ValueError("edit accepts --blocks or --blocks-file, not both")

    if command in {"append", "prepend"}:
        if use_private:
            raise ValueError(f"{command} is public-only; remove --private")
        _require_exactly_one(
            command,
            "target",
            [("--id", bool(args.note_ref)), ("--title", bool(args.title))],
        )

    if command == "attach":
        _require_exactly_one(
            command,
            "source",
            [("--file", bool(args.file)), ("--from-pasteboard", args.from_pasteboard)],
        )
        if os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
            if args.file:
                if not args.file.startswith("notesctl-capability:"):
                    raise ValueError(
                        "attach --file requires a caller-provided file capability"
                    )
                from .capability_consumer import resolve_file_uri

                descriptor = resolve_file_uri(args.file, access="read")
                if descriptor is None:
                    raise ValueError(
                        "attach --file requires a caller-provided file capability"
                    )
                os.close(descriptor)
            if args.from_pasteboard:
                raise ValueError(
                    "attach --from-pasteboard requires a caller-provided file capability"
                )
        _require_exactly_one(
            command,
            "target",
            [("--id", bool(args.note_ref)), ("--title", bool(args.title))],
        )
        if args.folder and args.note_ref:
            raise ValueError("attach --folder is only valid with --title (a new note)")
        if has_direct_folder_guard and not args.note_ref:
            raise ValueError("attach --if-folder-identifier requires --id")
        if args.uti is not None and (
            not args.uti or "\0" in args.uti or len(args.uti.encode("utf-8")) > 512
        ):
            raise ValueError(
                "attach --uti must be non-empty and at most 512 UTF-8 bytes without NUL"
            )
        if args.filename is not None:
            validate_attachment_filename(args.filename, label="attach --filename")

    if command in {"check", "uncheck"}:
        _require_exactly_one(
            command,
            "selector",
            [("--index", args.index is not None), ("--match", bool(args.match))],
        )
        if args.expect_text is not None and args.index is None:
            raise ValueError(f"{command} --expect-text requires --index")

    if command == "link":
        if args.mode == "note":
            if args.url is not None:
                raise ValueError("link --mode note takes --to NOTE_UUID, not a URL")
            if not args.link_target:
                raise ValueError("link --mode note requires --to (the UUID of the note to link to)")
            if not compose_mod.NOTE_UUID_RE.match(args.link_target):
                raise ValueError("link --to must be a note UUID")
        else:
            if args.link_target is not None:
                raise ValueError("link --to is only valid with --mode note")
            if args.url is None:
                raise ValueError("link requires a URL")
            validate_note_url(args.url, rich=args.mode == "rich", label="link URL")
        _require_exactly_one(
            command,
            "target",
            [("--id", bool(args.note_ref)), ("--title", bool(args.title))],
        )
        if args.mode in {"raw", "hyperlink", "note"} and not args.note_ref:
            raise ValueError(f"link --mode {args.mode} requires --id (an existing note)")
        if args.mode == "hyperlink" and not args.text:
            raise ValueError("link --mode hyperlink requires --text (the display text)")
        if args.mode == "hyperlink" and not args.text.strip():
            raise ValueError("link --text cannot be empty")
        if args.text is not None and args.mode != "hyperlink":
            raise ValueError("link --text is only valid with --mode hyperlink")
        if args.after_match is not None and args.mode == "rich":
            raise ValueError("link --after-match requires --mode raw, hyperlink, or note")
        if args.after_match is not None and not args.after_match.strip():
            raise ValueError("link --after-match cannot be empty")
        if args.folder and args.note_ref:
            raise ValueError("link --folder is only valid with --title (a new note)")
        if has_direct_folder_guard and not args.note_ref:
            raise ValueError("link --if-folder-identifier requires --id")

    if command == "link-section":
        _require_at_most_one(
            command,
            "target selector",
            [("--heading", args.heading is not None), ("--paragraph-id", args.paragraph_id is not None)],
        )

    if command == "import-markdown":
        _require_at_most_one(
            command,
            "explicit input source",
            [("--file", args.file is not None), ("--text", args.text is not None)],
        )
        _require_at_most_one(
            command,
            "append target",
            [("--append-to", args.append_ref is not None), ("--append-title", args.append_title is not None)],
        )
        _require_at_most_one(
            command,
            "destination",
            [
                ("--title", args.title is not None),
                ("--append-to", args.append_ref is not None),
                ("--append-title", args.append_title is not None),
            ],
        )
        if args.folder and (args.append_ref is not None or args.append_title is not None):
            raise ValueError("import-markdown --folder is only valid when creating a new note")
        if use_private and args.append_title is not None:
            raise ValueError(
                "import-markdown --append-title is public-only; with --private, use --append-to NOTE_UUID"
            )
        if has_direct_folder_guard and not (use_private and args.append_ref):
            raise ValueError(
                "import-markdown --if-folder-identifier requires --private --append-to NOTE_UUID"
            )

    if command == "smart-folder":
        if args.action == "delete":
            current_query = load_user_json(
                args.if_current_query_json,
                label="smart-folder delete --if-current-query-json",
            )
            if not isinstance(current_query, dict):
                raise ValueError(
                    "smart-folder delete --if-current-query-json must be a JSON object"
                )
            if args.dry_run and args.if_revision:
                raise ValueError(
                    "smart-folder delete --if-revision is apply-only; remove --dry-run"
                )
            if not args.dry_run and not args.if_revision:
                raise ValueError(
                    "smart-folder delete apply requires --if-revision from a matching dry-run"
                )
            return
        _require_at_most_one(
            command,
            "destination selector",
            [("--account", bool(args.account)), ("--parent", bool(args.parent))],
        )
        query = load_user_json(
            args.query_json,
            label="smart-folder --query-json",
        )
        if not isinstance(query, dict):
            raise ValueError("smart-folder --query-json must be a JSON object")
        if bool(args.repair_existing) != bool(args.if_current_query_json):
            raise ValueError(
                "smart-folder --repair-existing and --if-current-query-json must be provided together"
            )
        if args.if_current_query_json:
            current_query = load_user_json(
                args.if_current_query_json,
                label="smart-folder --if-current-query-json",
            )
            if not isinstance(current_query, dict):
                raise ValueError(
                    "smart-folder --if-current-query-json must be a JSON object"
                )

    if command == "rmfolder":
        if args.dry_run and args.if_revision:
            raise ValueError("rmfolder --if-revision is apply-only; remove --dry-run")
        if not args.dry_run and not args.if_revision:
            raise ValueError(
                "rmfolder apply requires --if-revision from a matching dry-run"
            )

    if command == "highlight" and args.match is not None and not args.match.strip():
        raise ValueError("highlight --match cannot be empty")

    if command in {"append", "prepend", "move", "delete"} or (
        command == "import-markdown" and (args.append_ref or args.append_title)
    ):
        _require_reviewed_write(args, _write_review_flags(args))
        if not use_private and not args.unguarded:
            target = args.append_ref if command == "import-markdown" else args.note_ref
            if not target:
                raise ValueError("Guarded public writes require an exact Automation ID")
    if command == "import-markdown" and not (args.append_ref or args.append_title):
        if args.dry_run or args.if_revision is not None or args.unguarded:
            raise ValueError("Import creation does not accept existing-note revision flags")
    if command == "delete" and args.preserve_attachments and not use_private:
        raise ValueError("delete --preserve-attachments requires --private")



def _validate_read_arguments(args: argparse.Namespace) -> None:
    command = args.command

    if command == "search":
        _require_exactly_one(
            command,
            "query mode",
            [
                ("TERM", bool(args.query and args.query.strip())),
                ("--query", bool(args.structured_query and args.structured_query.strip())),
            ],
        )

    if command == "search" and not 0 <= args.scan_limit <= NotesStore.MAX_SEARCH_SCAN:
        raise ValueError("--scan-limit must be between 0 and 10000")
    if command == "sync-status" and args.wait is not None and args.note_id is None and args.receipt is None:
        raise ValueError("sync-status --wait requires --note or --receipt")
    if command == "fetch-attachment" and args.max_bytes > 25 * 1024 * 1024:
        raise ValueError("--max-bytes must not exceed 26214400")
    if command == "reveal" and ((args.kind == "attachment") != (args.note_id is not None)):
        raise ValueError("reveal --note is required only for --kind attachment")

    if command == "attachments" and args.first_image and args.note_id is None:
        raise ValueError("attachments --first-image requires --note-id")

    if command in {"notes", "recent"} and args.changed_after is not None:
        if args.since is not None:
            raise ValueError(f"{command} accepts --since or --changed-after, not both")
        from .store import parse_change_cursor

        parse_change_cursor(args.changed_after)

    if command == "links" and args.note_id is not None:
        incompatible = [
            label
            for label, present in (
                ("--account", args.account is not None),
                ("--folder", args.folder is not None),
                ("--include-inline", args.include_inline),
            )
            if present
        ]
        if incompatible:
            raise ValueError(
                "links --note-id cannot be combined with " + ", ".join(incompatible)
            )

    if command == "paper":
        if args.analyze_svg is not None:
            incompatible = [
                label
                for label, present in (
                    ("NOTE_ID", args.note_id is not None),
                    ("--private", private_enabled(args)),
                    ("--svg", args.svg),
                    ("--png", args.png_out is not None),
                    ("--from-svg", args.from_svg is not None),
                    ("--drawing-json", args.drawing_json is not None),
                    ("--scope-guard", args.scope_guard is not None),
                    (
                        "--if-folder-identifier",
                        args.if_folder_identifier is not None,
                    ),
                    ("--if-svg-analysis", args.if_svg_analysis is not None),
                    ("--allow-svg-loss", bool(args.allow_svg_loss)),
                )
                if present
            ]
            if incompatible:
                raise ValueError(
                    "paper --analyze-svg is non-mutating and cannot be combined with "
                    + ", ".join(incompatible)
                )
            return

        if args.note_id is None:
            raise ValueError("paper requires NOTE_ID unless --analyze-svg is used")
        _require_at_most_one(
            command,
            "read output",
            [("--svg", args.svg), ("--png", args.png_out is not None)],
        )
        creation_sources = [
            ("--from-svg", args.from_svg is not None),
            ("--drawing-json", args.drawing_json is not None),
        ]
        _require_at_most_one(command, "creation source", creation_sources)
        if any(present for _, present in creation_sources) and (args.svg or args.png_out is not None):
            raise ValueError(
                "paper creation sources cannot be combined with read-only --svg or --png"
            )
        svg_policy_flags = [
            label
            for label, present in (
                ("--if-svg-analysis", args.if_svg_analysis is not None),
                ("--allow-svg-loss", bool(args.allow_svg_loss)),
            )
            if present
        ]
        if svg_policy_flags and args.from_svg is None:
            verb = "requires" if len(svg_policy_flags) == 1 else "require"
            raise ValueError(
                f"paper {', '.join(svg_policy_flags)} {verb} --from-svg"
            )
        if any(present for _, present in creation_sources):
            try:
                UUID(args.note_id)
            except ValueError as exc:
                raise ValueError(
                    "paper creation NOTE_ID must be a valid Notes UUID"
                ) from exc
        has_scope_guard = getattr(args, "scope_guard", None) is not None
        has_direct_folder_guard = (
            getattr(args, "if_folder_identifier", None) is not None
        )
        if has_scope_guard or has_direct_folder_guard:
            if not any(present for _, present in creation_sources):
                raise ValueError("paper scope guards require a creation source")
            if not private_enabled(args):
                raise ValueError("paper scope guards require --private")


def private_ready() -> bool:
    if not private_mod.private_available():
        return False
    probe = private_mod.probe_protocol_version()
    return bool(probe.get("compatible"))


SYNC_NUDGE_TITLE_PREFIX = "sync-nudge"
SYNC_NUDGE_POLL_ATTEMPTS = 10
SYNC_NUDGE_POLL_INTERVAL = 0.5
SYNC_NUDGE_TRASH_LIMIT = 100


def _sync_nudge_matches(title: str) -> tuple[list[dict], list[dict]]:
    """Return exact active and Recently Deleted matches for one nudge title."""
    with NotesStore() as store:
        active = [
            note
            for note in store.find_notes_by_exact_title(title, limit=2)
            if str(note.get("title") or "").strip() == title
        ]
        trashed = [
            note
            for note in store.trash(limit=SYNC_NUDGE_TRASH_LIMIT)
            if str(note.get("title") or "").strip() == title
        ][:2]
    return active, trashed


def _sync_nudge_cleanup_payload(
    state: str,
    *,
    identifier: str | None = None,
    trash_method: str | None = None,
    private_fallback_attempted: bool = False,
) -> dict:
    trash_verified = state == "trashed"
    return {
        "state": state,
        "trashVerified": trash_verified,
        "trashMethod": trash_method if trash_verified else None,
        "identifier": identifier,
        "privateFallbackAttempted": private_fallback_attempted,
    }


def _poll_sync_nudge_matches(title: str) -> tuple[list[dict], list[dict]]:
    active: list[dict] = []
    trashed: list[dict] = []
    for attempt in range(SYNC_NUDGE_POLL_ATTEMPTS):
        active, trashed = _sync_nudge_matches(title)
        if len(trashed) == 1 and not active:
            break
        if attempt + 1 < SYNC_NUDGE_POLL_ATTEMPTS:
            time.sleep(SYNC_NUDGE_POLL_INTERVAL)
    return active, trashed


def _sync_nudge_cleanup(
    title: str,
    automation_id: str,
    *,
    timeout: int,
) -> tuple[dict, list[str]]:
    """Move one nudge note to trash and report only read-verified cleanup."""
    warnings: list[str] = []
    private_fallback_attempted = False

    try:
        bridge_mod.delete_note(automation_id, timeout=timeout)
    except BridgeError as exc:  # Cleanup must not mask an interrupted wait.
        detail = str(exc).strip() or type(exc).__name__
        warnings.append(f"sync-nudge public cleanup reported an error: {detail}")

    try:
        active, trashed = _poll_sync_nudge_matches(title)
    except NotesStoreError as exc:
        detail = str(exc).strip() or type(exc).__name__
        warnings.append(f"sync-nudge cleanup verification failed: {detail}")
        return (
            _sync_nudge_cleanup_payload("unverified"),
            warnings,
        )

    total_matches = len(active) + len(trashed)
    if total_matches > 1:
        warnings.append(
            "sync-nudge cleanup title matched multiple notes; no private fallback was attempted"
        )
        return (
            _sync_nudge_cleanup_payload("ambiguous"),
            warnings,
        )

    if len(trashed) == 1:
        identifier = trashed[0].get("identifier")
        return (
            _sync_nudge_cleanup_payload(
                "trashed",
                identifier=identifier if isinstance(identifier, str) else None,
                trash_method="public",
            ),
            warnings,
        )

    if len(active) != 1:
        warnings.append(
            "sync-nudge cleanup was not found in active notes or Recently Deleted; "
            "inspect Notes before retrying"
        )
        return (
            _sync_nudge_cleanup_payload("not_found"),
            warnings,
        )

    identifier = active[0].get("identifier")
    if not isinstance(identifier, str) or not identifier:
        warnings.append(
            "sync-nudge temporary note remains active and has no usable UUID; delete it manually"
        )
        return (
            _sync_nudge_cleanup_payload("active"),
            warnings,
        )

    if private_ready():
        private_fallback_attempted = True
        try:
            private_mod.private_call_result(
                {"action": "delete_note", "identifier": identifier},
                timeout=timeout,
            )
        except PrivateError as exc:
            detail = str(exc).strip() or type(exc).__name__
            warnings.append(f"sync-nudge private trash fallback failed: {detail}")
        try:
            active, trashed = _poll_sync_nudge_matches(title)
        except NotesStoreError as exc:
            detail = str(exc).strip() or type(exc).__name__
            warnings.append(f"sync-nudge cleanup verification failed: {detail}")
            return (
                _sync_nudge_cleanup_payload(
                    "unverified",
                    identifier=identifier,
                    private_fallback_attempted=True,
                ),
                warnings,
            )
        if len(active) + len(trashed) > 1:
            warnings.append(
                "sync-nudge cleanup title matched multiple notes after private fallback"
            )
            return (
                _sync_nudge_cleanup_payload(
                    "ambiguous",
                    identifier=identifier,
                    private_fallback_attempted=True,
                ),
                warnings,
            )
        if len(trashed) == 1 and not active:
            trash_identifier = trashed[0].get("identifier")
            return (
                _sync_nudge_cleanup_payload(
                    "trashed",
                    identifier=(
                        trash_identifier
                        if isinstance(trash_identifier, str)
                        else identifier
                    ),
                    trash_method="privateFallback",
                    private_fallback_attempted=True,
                ),
                warnings,
            )
        if not active and not trashed:
            warnings.append(
                "sync-nudge private fallback completed but the note was not found in "
                "Recently Deleted; inspect Notes before retrying"
            )
            return (
                _sync_nudge_cleanup_payload(
                    "not_found",
                    identifier=identifier,
                    private_fallback_attempted=True,
                ),
                warnings,
            )

    warnings.append("sync-nudge temporary note remains active; delete it manually")
    return (
        _sync_nudge_cleanup_payload(
            "active",
            identifier=identifier,
            private_fallback_attempted=private_fallback_attempted,
        ),
        warnings,
    )


def run_sync_nudge(args: argparse.Namespace) -> int:
    nudge_title = f"{SYNC_NUDGE_TITLE_PREFIX} {uuid4().hex}"
    # No folder: Notes uses the default account's default folder, whatever its
    # localized name, instead of the first folder named "Notes" in any account.
    created = bridge_mod.create_note(nudge_title, ".", folder=None, timeout=args.timeout)
    created_id = created.data.get("automationId")
    if not isinstance(created_id, str) or not created_id:
        raise BridgeError(
            "sync-nudge create returned no Automation ID; inspect Notes before retrying"
        )
    cleanup: dict
    warnings: list[str]
    try:
        if args.wait:
            time.sleep(args.wait)
    finally:
        cleanup, warnings = _sync_nudge_cleanup(
            nudge_title,
            created_id,
            timeout=args.timeout,
        )

    payload = {
        "status": "nudged",
        "created": created_id,
        "cleanup": cleanup,
        "warnings": warnings,
    }
    if wants_json(args):
        emit_json(payload)
    else:
        if cleanup["trashVerified"]:
            print(C.green("Notes sync nudged — temporary note moved to Recently Deleted."))
        else:
            print(C.yellow(f"Notes sync nudged — cleanup state: {cleanup['state']}."))
        for warning in warnings:
            print(C.yellow(warning), file=sys.stderr)
    return 0


NOTES_BUNDLE_ID = "com.apple.Notes"


def _notes_is_running() -> bool:
    return (
        subprocess.run(
            ["/usr/bin/pgrep", "-x", "Notes"], capture_output=True, text=True
        ).returncode
        == 0
    )


def run_sync_push(args: argparse.Namespace) -> int:
    """Schedule a Notes.app sweep for eligible helper-written changes.

    Bumping an object's change count makes it *eligible* to upload, but the
    engine pushes from ICCloudContext.objectIDsToProcess, an in-memory set fed
    by Core Data save/merge notifications inside Notes.app. A cross-process
    write reaches Notes.app through persistent history, but that merge only
    covers objects its context already registered, so a note it never faulted
    in stays eligible-but-unscheduled indefinitely. The sweep that ignores
    registration is the full sync Notes.app runs at launch, so restarting it is
    the one trigger available to an unentitled caller.
    """
    # Resolve every --verify-folder identifier before touching Notes.app, so a
    # typo fails without a relaunch and the local read proves "saved".
    verify_folders = _resolve_verify_folders(getattr(args, "verify_folders", None) or [])

    was_running = _notes_is_running()
    restarted = False

    if was_running:
        # Quit through Automation rather than a signal so Notes.app runs its
        # normal termination path and no in-flight save is lost.
        try:
            result = subprocess.run(
                ["/usr/bin/osascript", "-e", f'tell application id "{NOTES_BUNDLE_ID}" to quit'],
                capture_output=True,
                text=True,
                timeout=args.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise BridgeError(
                f"timed out after {args.timeout}s while asking Notes.app to quit; "
                "inspect Notes before retrying"
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or "").strip()
            raise BridgeError(f"could not quit Notes.app: {detail or 'osascript failed'}")
        for _ in range(int(args.timeout * 2)):
            if not _notes_is_running():
                break
            time.sleep(0.5)
        else:
            raise BridgeError("Notes.app did not quit; not forcing it")
        restarted = True

    # -g keeps the relaunch out of the user's face; the full sync runs regardless.
    try:
        launched = subprocess.run(
            ["/usr/bin/open", "-g", "-a", "Notes"],
            capture_output=True,
            text=True,
            timeout=args.timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise BridgeError(
            f"timed out after {args.timeout}s while launching Notes.app; it may remain closed"
        ) from exc
    if launched.returncode != 0:
        detail = (launched.stderr or launched.stdout or "").strip()
        raise BridgeError(
            f"could not launch Notes.app: {detail or 'open failed'}; it may remain closed"
        )
    for _ in range(int(args.timeout * 2)):
        if _notes_is_running():
            break
        time.sleep(0.5)
    else:
        raise BridgeError(
            "Notes.app did not launch; pending changes were not scheduled for upload"
        )

    warnings: list[str] = []
    verification = [
        _verify_folder_adopted(folder, timeout=args.timeout) for folder in verify_folders
    ]
    for entry in verification:
        if not entry["adoptedByNotes"]:
            warnings.append(
                f"folder {entry['name']!r} ({entry['identifier']}) is saved in the local store "
                f"but Notes.app did not show it in account {entry['account']!r} within "
                f"{args.timeout}s; quit and reopen Notes.app, then check again"
            )
    verification_failed = bool(warnings)

    payload = {
        "status": "verification_failed" if verification_failed else "scheduled",
        "sweepStarted": True,
        "uploadVerified": False,
        "notesWasRunning": was_running,
        "notesRestarted": restarted,
        "warnings": warnings,
    }
    if verify_folders:
        payload["folderVerification"] = verification
    if wants_json(args):
        emit_json(payload)
    else:
        if restarted:
            action = "Restarted Notes.app"
        else:
            action = "Launched Notes.app"
        print(C.green(f"{action} and started its launch-time sync sweep."))
        print("Upload is not verified; verify the change on another device.")
        for entry in verification:
            print(_verify_folder_line(entry))
        for warning in warnings:
            print(C.yellow(f"warning: {warning}"), file=sys.stderr)
    return 1 if verification_failed else 0


def _resolve_verify_folders(identifiers: list[str]) -> list[dict]:
    """Look up each --verify-folder identifier as an active folder in the local store."""
    if not identifiers:
        return []
    with NotesStore() as store:
        folders = store.folders()
    by_identifier = {
        str(folder.get("identifier") or "").upper(): folder
        for folder in folders
        if folder.get("kind") == "folder"
    }
    resolved: list[dict] = []
    for identifier in identifiers:
        folder = by_identifier.get(identifier.strip().upper())
        if folder is None:
            raise ValueError(
                f"--verify-folder {identifier!r} is not an active folder in the local Notes "
                "store; run 'notesctl folders' to list identifiers"
            )
        resolved.append(folder)
    return resolved


def _applescript_string_literal(value: str) -> str:
    """Quote a string for an AppleScript literal (same rules as the Swift bridge)."""
    return json.dumps(value, ensure_ascii=False)


def _verify_folder_script(name: str, account: str, parent: str | None) -> str:
    """AppleScript that counts exact-name matches for a folder in one account.

    Returns "<flat>,<nested>": matches directly under the account, and matches
    under a same-named parent folder when a parent is known.
    """
    name_literal = _applescript_string_literal(name)
    account_literal = _applescript_string_literal(account)
    lines = [
        f'tell application id "{NOTES_BUNDLE_ID}"',
        "  considering case",
        f"    set targetAccount to first account whose name is {account_literal}",
        f"    set flatCount to count of (every folder of targetAccount whose name is {name_literal})",
        "    set nestedCount to 0",
    ]
    if parent:
        parent_literal = _applescript_string_literal(parent)
        lines += [
            f"    repeat with parentFolder in (every folder of targetAccount whose name is {parent_literal})",
            f"      set nestedCount to nestedCount + (count of (every folder of parentFolder whose name is {name_literal}))",
            "    end repeat",
        ]
    lines += [
        '    return (flatCount as text) & "," & (nestedCount as text)',
        "  end considering",
        "end tell",
    ]
    return "\n".join(lines)


def _verify_folder_adopted(folder: dict, *, timeout: int) -> dict:
    """Poll Notes.app until the folder appears by exact name, or the timeout passes."""
    name = folder["name"]
    account = folder["account"]
    parent = folder.get("parent")
    script = _verify_folder_script(name, account, parent)
    adopted = False
    parent_verified: bool | None = None if not parent else False
    deadline = time.monotonic() + timeout
    for _ in range(max(1, int(timeout * 2))):
        try:
            result = subprocess.run(
                ["/usr/bin/osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            break
        counts = (result.stdout or "").strip().split(",")
        if result.returncode == 0 and len(counts) == 2:
            try:
                flat, nested = int(counts[0]), int(counts[1])
            except ValueError:
                flat, nested = 0, 0
            if parent:
                parent_verified = nested > 0
            if flat > 0 or nested > 0:
                adopted = True
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    return {
        "identifier": folder["identifier"],
        "name": name,
        "account": account,
        "parent": parent,
        "saved": True,
        "adoptedByNotes": adopted,
        "parentVerified": parent_verified,
        "uploadVerified": False,
    }


def _verify_folder_line(entry: dict) -> str:
    """One text-mode line that keeps saved, adopted, and uploaded apart."""
    where = f"in account {entry['account']!r}"
    if entry["parent"]:
        where += f" under {entry['parent']!r}"
    states = ["saved locally"]
    if entry["adoptedByNotes"]:
        states.append("adopted by Notes.app")
        if entry["parent"] and not entry["parentVerified"]:
            states.append("parent placement not verified")
    else:
        states.append("NOT adopted by Notes.app")
    states.append("upload not verified")
    label = f"Folder {entry['name']!r} ({entry['identifier']}) {where}: " + ", ".join(states)
    return C.green(label) if entry["adoptedByNotes"] else C.yellow(label)


def _public_write_timeout(args: argparse.Namespace) -> int:
    timeout = getattr(args, "timeout", None)
    return PUBLIC_WRITE_DEFAULT_TIMEOUT if timeout is None else timeout


def _private_write_timeout(args: argparse.Namespace) -> int:
    timeout = getattr(args, "timeout", None)
    return private_mod.DEFAULT_TIMEOUT if timeout is None else timeout


def _has_rich_link(value: object) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            if item.get("type") == "link" and item.get("linkMode", "rich") == "rich":
                return True
            stack.extend(item.values())
    return False


def _link_preview_timeout(args: argparse.Namespace, payload: dict, *, rich: bool = False) -> int:
    """Leave room for the helper's bounded link-preview fetch before it saves."""
    timeout = getattr(args, "timeout", None)
    if timeout is not None:
        return timeout
    if rich or _has_rich_link(payload):
        return private_mod.DEFAULT_TIMEOUT + private_mod.LINK_PREVIEW_BUDGET_SECONDS
    return private_mod.DEFAULT_TIMEOUT


def run_batch_command(args: argparse.Namespace) -> int:
    """Validate the whole input, then run independent native transactions once."""
    if not private_enabled(args):
        raise ValueError("batch requires --private")
    if len(args.items.encode("utf-8")) > 40 * 1024:
        raise ValueError("batch --items exceeds 40 KiB")
    items = load_user_json(args.items, label="batch --items")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("batch --items must contain 1-100 objects")
    if (args.operation == "move") != bool(args.folder):
        raise ValueError("batch --folder is required only for move")
    if args.folder:
        with NotesStore() as store:
            destinations = [folder for folder in store.folders() if folder["identifier"] == args.folder and folder["kind"] == "folder"]
        if len(destinations) != 1:
            raise ValueError("batch move requires one exact active physical folder identifier from folders --json")
    seen = set()
    payloads = []
    for item in items:
        if not isinstance(item, dict) or set(item) - {"identifier", "ifRevision", "ifFolderIdentifier"}:
            raise ValueError("Each batch item accepts only identifier, ifRevision, and ifFolderIdentifier")
        identifier = item.get("identifier")
        try:
            if not isinstance(identifier, str):
                raise ValueError
            canonical = str(UUID(identifier)).upper()
        except ValueError as exc:
            raise ValueError("Each batch identifier must be an exact Notes UUID") from exc
        if canonical in seen:
            raise ValueError("A note can appear only once in a batch")
        seen.add(canonical)
        for key in ("ifRevision", "ifFolderIdentifier"):
            value = item.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 1024):
                raise ValueError(f"batch {key} must be a non-empty string of at most 1024 characters")
        if args.dry_run and item.get("ifRevision") is not None:
            raise ValueError("batch dry-run does not accept apply-only ifRevision")
        if not args.dry_run and not all(item.get(key) for key in ("ifRevision", "ifFolderIdentifier")):
            raise ValueError("Every batch apply item requires ifRevision and ifFolderIdentifier from its reviewed plan")
        payload = {"action": f"{args.operation}_note", **item, "identifier": canonical}
        if args.dry_run:
            payload["dryRun"] = True
        if args.folder:
            payload["folder"] = args.folder
        else:
            payload["preserveAttachments"] = True
        payloads.append(payload)
    private_mod.require_private(True)
    deadline = time.monotonic() + args.timeout
    # Every item gets the full per-call time: an item started with less can be
    # killed after it saved, which leaves an indeterminate note and halts the batch.
    # The first item always fits, since per_call never exceeds the whole budget.
    per_call = min(30, args.timeout)
    results = []
    reviewed = []
    stopped = None
    for payload in payloads:
        identifier = payload["identifier"]
        if results and deadline - time.monotonic() < per_call:
            stopped = stopped or "batch_deadline"
        if stopped:
            results.append({"identifier": identifier, "status": "skipped", "code": stopped})
            continue
        try:
            result = private_mod.private_call_result(payload, timeout=per_call)
            receipt = {**result.data, "status": result.status, "identifier": identifier}
            if args.dry_run:
                revision, folder = receipt.get("revisionBefore"), receipt.get("folderIdentifier")
                if result.status != "planned" or not revision or not folder:
                    raise PrivateError("Native plan omitted a revision or source folder", code="invalid_response")
                reviewed.append({"identifier": identifier, "ifRevision": revision, "ifFolderIdentifier": folder})
            elif not all(receipt.get(key) is True for key in ("persisted", "locationVerified", "attachmentsPreserved")):
                raise PrivateError("Native write did not prove its content and location", code="verification_failed", indeterminate=True)
            results.append(receipt)
        except PrivateError as exc:
            receipt = {**exc.to_json(), "identifier": identifier}
            results.append(receipt)
            # A helper crash/malformed reply may follow a save. Never retry it or
            # start another item after an outcome we cannot classify.
            if not args.dry_run and (exc.indeterminate or exc.response.get("committed") or exc.code not in {"revision_conflict", "scope_conflict", "invalid_request", "unsupported_note", "unsupported_folder", "ambiguous_folder", "cloud_incomplete", "helper_unavailable"}):
                receipt["indeterminate"] = True
                stopped = "prior_item_indeterminate"
    failures = sum(item["status"] in {"error", "skipped"} for item in results)
    report = {
        "status": "partial" if failures else "planned" if args.dry_run else "completed",
        "operation": args.operation, "atomic": False, "results": results,
        "succeeded": len(results) - failures, "failed": sum(item["status"] == "error" for item in results),
        "skipped": sum(item["status"] == "skipped" for item in results),
    }
    if args.dry_run:
        report["items"] = reviewed
    if args.folder:
        report["destinationFolderIdentifier"] = args.folder
    if wants_json(args):
        emit_json(report)
    else:
        for item in results:
            print(f"{item['identifier']}: {item['status']}" + (f" ({item['code']})" if item.get("code") else ""))
        if args.dry_run:
            print("Use --json for the reusable reviewed items.")
    return 1 if failures else 0


def run_write_command(args: argparse.Namespace) -> int:
    from .markdown_html import markdown_below_title, markdown_to_html

    command = args.command
    use_private = private_enabled(args)
    _validate_write_arguments(args, use_private)

    if command == "batch":
        return run_batch_command(args)
    if command == "sync-nudge":
        return run_sync_nudge(args)
    if command == "sync-push":
        return run_sync_push(args)

    if command == "compose":
        doc_json = None
        if args.file is not None:
            doc_json = read_private_input_file(
                args.file,
                label="compose --file input",
            )
        stdin_text = None
        if args.file is None and args.blocks is None and not sys.stdin.isatty():
            stdin_text = read_bounded_utf8_stream(
                sys.stdin,
                label="compose stdin input",
                max_bytes=private_mod.MAX_INPUT_BYTES,
            )
        insert_before_values = (
            args.insert_before_heading,
            args.insert_before_occurrence,
            args.insert_before_expected_count,
        )
        insert_before = None
        if any(value is not None for value in insert_before_values):
            insert_before = {
                "kind": "text",
                "text": args.insert_before_heading,
                "scope": "body",
                "match": "equals",
                "occurrence": args.insert_before_occurrence,
                "expectedCount": args.insert_before_expected_count,
                "expectedStyle": "heading",
            }
        flags = {
            "mode": args.mode,
            "title": args.title,
            "folder": args.folder,
            "account": args.account,
            "id": args.note_ref,
            "dryRun": args.dry_run,
            "ifRevision": args.if_revision,
            "ifAttachmentSnapshotDigest": args.if_attachment_snapshot_digest,
            "preserveAttachments": args.preserve_attachments,
            "insertBefore": insert_before,
            "requireNonSystemPaper": args.require_non_system_paper,
        }
        payload = compose_mod.parse_compose_input(
            doc_json=doc_json,
            blocks_json=args.blocks,
            stdin_text=stdin_text,
            flags=flags,
        )
        if payload["mode"] != "create":
            _require_reviewed_write(args, payload)
        elif args.unguarded:
            raise ValueError("compose create does not accept --unguarded")
        _add_private_scope_guard(payload, args)
        private_mod.require_private(True)
        result = _guarded_private_write(payload, _link_preview_timeout(args, payload))
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "edit":
        document_json = None
        if args.file is not None:
            document_json = editing_mod.read_bounded_file(args.file)
        blocks_json = args.blocks
        if args.blocks_file is not None:
            blocks_json = editing_mod.read_bounded_file(
                args.blocks_file,
                label="--blocks-file input",
            )
            load_user_json(blocks_json, label="--blocks-file")
        explicit_source = any(
            value is not None
            for value in (
                args.old,
                args.new,
                args.file,
                args.operations,
                args.insert_after,
                args.insert_after_style,
                blocks_json,
            )
        )
        stdin_text = None
        if not explicit_source and not sys.stdin.isatty():
            stdin_text = editing_mod.read_bounded_stream(sys.stdin)
        payload = editing_mod.build_edit_payload(
            args.identifier,
            document_json=document_json,
            operations_json=args.operations,
            stdin_text=stdin_text,
            old=args.old,
            new=args.new,
            insert_after=args.insert_after,
            insert_after_style=args.insert_after_style,
            blocks_json=blocks_json,
            scope=args.scope,
            expected_count=args.expected_count,
            match=args.match,
            occurrence=args.occurrence,
            if_revision=args.if_revision,
            dry_run=args.dry_run,
            require_non_system_paper=args.require_non_system_paper,
        )
        _require_reviewed_write(args, payload)
        _add_private_scope_guard(payload, args)
        private_mod.require_private(use_private)
        result = _guarded_private_write(payload, _link_preview_timeout(args, payload))
        return _emit_write(args, {"status": result.status, **result.data})

    if command in {"pin", "unpin"}:
        private_mod.require_private(use_private)
        payload = _add_private_scope_guard(
            {"action": "set_pinned", "identifier": args.identifier, "pinned": command == "pin"},
            args,
        )
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "create":
        if use_private:
            private_mod.require_private(use_private)
            payload = {"action": "create_note", "title": args.title, "body": args.body}
            if args.folder:
                payload["folder"] = args.folder
            if args.account:
                payload["account"] = args.account
            _add_private_scope_guard(payload, args)
            result = private_mod.private_call_result(
                payload,
                timeout=_private_write_timeout(args),
            )
            return _emit_write(args, {"status": result.status, **result.data})
        res = bridge_mod.create_note(
            args.title,
            args.body,
            args.folder,
            _public_write_timeout(args),
        )
        return _emit_write(args, {"status": res.status, "message": res.message, **res.data})

    if command in {"append", "prepend"}:
        res = _rewrite_through_notes(args, f"{command}_note", args.text, args.note_ref, args.title)
        return _emit_write(args, {"status": res.status, **res.data})

    if command == "import-markdown":
        markdown = _read_markdown_input(args)
        if use_private:
            private_mod.require_private(use_private)
            payload: dict = {"markdown": markdown}
            if args.line_breaks:
                payload["lineBreaks"] = args.line_breaks
            if args.append_ref or args.append_title:
                payload["action"] = "append_rich"
                payload["identifier"] = args.append_ref or args.append_title
                payload.update(_write_review_flags(args))
            else:
                title = args.title or "Imported note"
                payload["action"] = "set_rich_body"
                payload["title"] = title
                payload["markdown"] = markdown_below_title(markdown, title)
                if args.folder:
                    payload["folder"] = args.folder
            _add_private_scope_guard(payload, args)
            result = _guarded_private_write(payload, _private_write_timeout(args))
            return _emit_write(args, {"status": result.status, **result.data})
        warnings: list[str] = []
        if args.append_ref or args.append_title:
            res = _rewrite_through_notes(
                args, "append_html", markdown_to_html(markdown, warnings, args.line_breaks), args.append_ref, args.append_title
            )
        else:
            title = args.title or "Imported note"
            body_html = markdown_to_html(markdown_below_title(markdown, title), warnings, args.line_breaks)
            res = bridge_mod.create_note_html(
                title,
                body_html,
                args.folder,
                _public_write_timeout(args),
            )
        return _emit_write(args, {"status": res.status, **res.data, **({"warnings": warnings} if warnings else {})})

    if command == "attach":
        private_mod.require_private(use_private)
        payload = {"action": "add_attachment"}
        if args.file:
            if args.file.startswith("notesctl-capability:"):
                payload["filePath"] = args.file
            elif os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
                raise PrivateError(
                    "attach --file requires a caller-provided file capability",
                    code="invalid_request",
                )
            else:
                payload["filePath"] = os.path.abspath(os.path.expanduser(args.file))
        elif args.from_pasteboard:
            if os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
                raise PrivateError(
                    "attach --from-pasteboard requires a caller-provided file capability",
                    code="invalid_request",
                )
            payload["fromPasteboard"] = True
        else:
            raise PrivateError("attach requires --file or --from-pasteboard")
        if args.filename:
            payload["filename"] = args.filename
        if args.uti:
            payload["uti"] = args.uti
        if args.note_ref:
            payload["identifier"] = args.note_ref
        elif args.title:
            payload["title"] = args.title
            if args.folder:
                payload["folder"] = args.folder
        else:
            raise PrivateError("attach requires --id (existing note) or --title (new note)")
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command in {"add-tag", "remove-tag"}:
        private_mod.require_private(use_private)
        tags = [t.lstrip("#") for t in args.tags]
        action = "add_tags" if command == "add-tag" else "remove_tags"
        payload = _add_private_scope_guard(
            {"action": action, "identifier": args.identifier, "tags": tags},
            args,
        )
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "checklist":
        private_mod.require_private(use_private)
        payload = {
            "action": "add_checklist",
            "identifier": args.identifier,
            "items": args.items,
            "mode": "replace" if args.replace else "append",
        }
        if args.checked:
            payload["checked"] = [True] * len(args.items)
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command in {"check", "uncheck"}:
        private_mod.require_private(use_private)
        payload = {"action": "set_checklist_item", "identifier": args.identifier, "done": command == "check"}
        if args.index is not None:
            payload["index"] = args.index
            payload["expectText"] = _checklist_item_text(args.identifier, args.index, args.expect_text)
        elif args.match:
            payload["match"] = args.match
        else:
            raise PrivateError(f"{command} requires --index or --match")
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "link":
        private_mod.require_private(use_private)
        mode = getattr(args, "mode", "rich")
        if mode == "note":
            if not args.note_ref:
                raise PrivateError("link --mode note requires --id (an existing note)")
            payload = {
                "action": "add_link",
                "identifier": args.note_ref,
                "linkMode": "note",
                "target": args.link_target,
            }
            if args.after_match is not None:
                payload["afterMatch"] = args.after_match
            _add_private_scope_guard(payload, args)
            result = private_mod.private_call_result(payload, timeout=_private_write_timeout(args))
            return _emit_write(args, {"status": result.status, **result.data})
        if mode in {"raw", "hyperlink"}:
            if not args.note_ref:
                raise PrivateError(f"link --mode {mode} requires --id (an existing note)")
            if mode == "hyperlink" and not args.text:
                raise PrivateError("link --mode hyperlink requires --text (the display text)")
            payload = {
                "action": "add_link",
                "identifier": args.note_ref,
                "url": args.url,
                "linkMode": mode,
            }
            if mode == "hyperlink":
                payload["text"] = args.text
            if args.after_match is not None:
                payload["afterMatch"] = args.after_match
            _add_private_scope_guard(payload, args)
            result = private_mod.private_call_result(payload, timeout=_private_write_timeout(args))
            return _emit_write(args, {"status": result.status, **result.data})
        payload = {"action": "add_url_attachment", "url": args.url}
        if args.note_ref:
            payload["identifier"] = args.note_ref
        elif args.title:
            payload["title"] = args.title
            if args.folder:
                payload["folder"] = args.folder
        else:
            raise PrivateError("link requires --id (existing note) or --title (new note)")
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload, timeout=_link_preview_timeout(args, payload, rich=True))
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "link-section":
        private_mod.require_private(use_private)
        payload = {
            "action": "add_section_link",
            "identifier": args.identifier,
            "target": args.target or args.identifier,
        }
        if args.heading:
            payload["heading"] = args.heading
        if getattr(args, "paragraph_id", None):
            payload["paragraphId"] = args.paragraph_id
        if not args.heading and not getattr(args, "paragraph_id", None):
            payload["heading"] = None
        if args.position != "end":
            payload["position"] = "belowTitle" if args.position == "below-title" else args.position
        if args.clear_existing_section_links:
            payload["clearExistingSectionLinks"] = True
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "rename":
        private_mod.require_private(use_private)
        payload = _add_private_scope_guard(
            {"action": "rename_folder", "identifier": args.identifier, "title": args.title},
            args,
        )
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "add-table":
        payload = {"action": "add_table", "identifier": args.identifier}
        if args.rows is not None:
            rows = load_user_json(args.rows, label="add-table --rows")
            if not isinstance(rows, list) or not rows or not all(
                isinstance(row, list) for row in rows
            ):
                raise ValueError(
                    "add-table --rows must be a non-empty JSON array of arrays"
                )
            # Same cell rules as a compose table block, so objects and arrays
            # are refused instead of reaching the helper as empty cells.
            payload["rows"] = compose_mod.normalize_table_rows(rows, "add-table --rows")
        private_mod.require_private(use_private)
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "highlight":
        private_mod.require_private(use_private)
        payload = {"action": "highlight_text", "identifier": args.identifier, "color": args.color}
        if args.match is not None:
            payload["match"] = args.match
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "rmfolder":
        private_mod.require_private(use_private)
        payload = {
            "action": "delete_folder",
            "identifier": args.identifier,
            "ifTitle": args.if_title,
            "ifAccountIdentifier": args.if_account_identifier,
            "ifParentIdentifier": None if args.if_root else args.if_parent_identifier,
            "dryRun": bool(args.dry_run),
        }
        if args.if_revision:
            payload["ifRevision"] = args.if_revision
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "smart-folder":
        private_mod.require_private(use_private)
        if args.action == "delete":
            payload = {
                "action": "delete_smart_folder",
                "identifier": args.identifier,
                "ifTitle": args.if_title,
                "ifCurrentQueryJSON": args.if_current_query_json,
                "ifAccountIdentifier": args.if_account_identifier,
                "ifParentIdentifier": (
                    None if args.if_root else args.if_parent_identifier
                ),
                "dryRun": bool(args.dry_run),
            }
            if args.if_revision:
                payload["ifRevision"] = args.if_revision
            result = private_mod.private_call_result(payload)
            return _emit_write(args, {"status": result.status, **result.data})
        payload = {"action": "create_smart_folder", "title": args.title, "queryJSON": args.query_json}
        if args.account:
            payload["account"] = args.account
        if args.parent:
            payload["parent"] = args.parent
        if args.repair_existing:
            payload["repairExisting"] = True
            payload["ifCurrentQueryJSON"] = args.if_current_query_json
        _add_private_scope_guard(payload, args)
        result = private_mod.private_call_result(payload)
        return _emit_write(args, {"status": result.status, **result.data})

    if command == "move":
        if use_private:
            private_mod.require_private(use_private)
            payload = _add_private_scope_guard(
                {
                    "action": "move_note",
                    "identifier": args.note_ref,
                    "folder": args.folder,
                },
                args,
            )
            payload.update(_write_review_flags(args))
            result = _guarded_private_write(payload, _private_write_timeout(args))
            return _emit_write(args, {"status": result.status, **result.data})
        res = bridge_mod.move_note(
            args.note_ref,
            args.folder,
            _public_write_timeout(args),
            **_public_review_options(args),
        )
        return _emit_write(args, {"status": res.status, **res.data})

    if command == "delete":
        if use_private:
            private_mod.require_private(use_private)
            payload = {"action": "delete_note", "identifier": args.note_ref}
            payload.update(_write_review_flags(args))
            if args.guard_note is not None:
                payload["guardIdentifier"] = args.guard_note
            if args.if_guard_revision is not None:
                payload["ifGuardRevision"] = args.if_guard_revision
            if args.preserve_attachments:
                payload["preserveAttachments"] = True
            _add_private_scope_guard(payload, args)
            result = _guarded_private_write(payload, _private_write_timeout(args))
            return _emit_write(args, {"status": result.status, **result.data})
        res = bridge_mod.delete_note(
            args.note_ref,
            _public_write_timeout(args),
            **_public_review_options(args),
        )
        return _emit_write(args, {"status": res.status, **res.data})

    if command == "mkfolder":
        if use_private:
            private_mod.require_private(use_private)
            payload = {"action": "create_folder", "title": args.name}
            if args.parent:
                payload["parent"] = args.parent
            if args.account:
                payload["account"] = args.account
            _add_private_scope_guard(payload, args)
            result = private_mod.private_call_result(
                payload,
                timeout=_private_write_timeout(args),
            )
            return _emit_write(args, {"status": result.status, **result.data})
        if args.parent:
            raise BridgeError("--parent requires --private (sub-folders use the NotesShared helper)")
        res = bridge_mod.create_folder(
            args.name,
            args.account,
            _public_write_timeout(args),
        )
        return _emit_write(args, {"status": res.status, **res.data})

    raise ValueError(f"Unknown write command: {command}")


_WRITE_SUCCESS_STATUSES = {"ok", "created", "updated", "deleted", "planned", "scheduled"}


def _is_guard_value(key: str, value: object) -> bool:
    if not isinstance(value, (str, int)) or isinstance(value, bool) or value == "":
        return False
    return key in {"revisionBefore", "guardRevisionBefore", "currentQueryJSON"} or key.endswith(
        ("Digest", "Identifier")
    )


def _emit_write(args: argparse.Namespace, payload: dict) -> int:
    status = payload.get("status", "ok")
    if wants_json(args):
        emit_json(payload)
    else:
        detail = safe_display(payload.get("identifier") or payload.get("automationId") or "")
        print(C.green(f"{status}: {detail}".strip().rstrip(":")))
        if status == "planned":
            # The apply step needs these exact values (--if-revision and the
            # other --if-* guards), so a text-mode dry run must show them.
            for key, value in payload.items():
                if _is_guard_value(key, value):
                    print(f"  {key}: {safe_display(str(value))}")
        if payload.get("syncReceipt"):
            print(f"  syncReceipt: {payload['syncReceipt']}")
        # Helper warnings (e.g. "Notes.app is running and will not show this
        # folder") are plain strings; JSON mode already carries them verbatim.
        for warning in payload.get("warnings") or []:
            print(C.yellow(f"warning: {safe_display(warning)}"), file=sys.stderr)
    return 0 if status in _WRITE_SUCCESS_STATUSES else 1


def _print_uncertain_write_hint(response: dict, indeterminate: bool = False) -> None:
    if indeterminate or response.get("indeterminate") is True or response.get("committed") is True:
        print(
            C.yellow("The write may have been saved; inspect the note before retrying."),
            file=sys.stderr,
        )


def _read_markdown_input(args: argparse.Namespace) -> str:
    if getattr(args, "text", None) is not None:
        return args.text
    if getattr(args, "file", None) is not None:
        return read_bounded_utf8_file(
            args.file,
            label="import-markdown --file input",
            max_bytes=private_mod.MAX_INPUT_BYTES,
        )
    if not sys.stdin.isatty():
        data = read_bounded_utf8_stream(
            sys.stdin,
            label="import-markdown stdin input",
            max_bytes=private_mod.MAX_INPUT_BYTES,
        )
        if data.strip():
            return data
    raise ValueError("import-markdown requires --file, --text, or piped stdin")


def _maybe_wrap(text: str, width: int) -> str:
    if not width:
        return text
    wrapped = []
    for line in text.split("\n"):
        if len(line) <= width or not line.strip():
            wrapped.append(line)
        else:
            wrapped.append("\n".join(textwrap.wrap(line, width=width, break_long_words=False, break_on_hyphens=False)))
    return "\n".join(wrapped)


def emit(data: list[dict], columns: list[tuple[str, str]], args: argparse.Namespace) -> None:
    if wants_json(args):
        emit_json(data)
    else:
        emit_table(data, columns)


def note_columns(word_counts: bool = False) -> list[tuple[str, str]]:
    columns = [("id", "ID"), ("title", "Title"), ("folder", "Folder"), ("modified", "Modified"), ("attachmentCount", "Att")]
    if word_counts:
        columns.append(("wordCount", "Words"))
    return columns


def first_image_columns(exported: bool = False) -> list[tuple[str, str]]:
    columns = [
        ("attachmentId", "ID"),
        ("kind", "Kind"),
        ("uti", "UTI"),
        ("path", "Path"),
        ("previewPath", "Preview"),
    ]
    if exported:
        columns.extend([("exportedTo", "Exported"), ("exportedKind", "As")])
    return columns


def folder_columns() -> list[tuple[str, str]]:
    return [("id", "ID"), ("name", "Folder"), ("kind", "Kind"), ("path", "Path"), ("noteCount", "Notes")]


def account_columns() -> list[tuple[str, str]]:
    return [("id", "ID"), ("name", "Account"), ("identifier", "Identifier")]


def attachment_columns() -> list[tuple[str, str]]:
    return [("id", "ID"), ("uti", "UTI"), ("folder", "Folder"), ("noteId", "Note"), ("fileSize", "Bytes")]


def tag_columns() -> list[tuple[str, str]]:
    return [("id", "ID"), ("name", "Tag"), ("standardized", "Standardized")]


def link_columns() -> list[tuple[str, str]]:
    return [("kind", "Kind"), ("title", "Title"), ("url", "URL"), ("folder", "Folder"), ("noteTitle", "Note")]


def _body_with_token_text(note: dict) -> str:
    """The body for plain `show`: tags, mentions, and note links read as their text.

    `body` spells every inline item "[attachment]". The runs in `blocks` cover
    the same text in the same order and know each token's text, so this walks
    both together and swaps a token's placeholder for its text. An image,
    table, or drawing stays "[attachment]", and so does that text when the
    user typed it. If the two ever disagree, the body is returned unchanged.
    """

    from .notes_proto import INLINE_TOKEN_UTI_PREFIX

    placeholder = "[attachment]"
    body = note.get("body") or ""
    out: list[str] = []
    position = 0
    for block in note.get("blocks") or []:
        for run in block.get("runs") or []:
            shown = str(run.get("text") or "")
            token = bool(run.get("attachmentMarker")) and str(run.get("attachmentUti") or "").startswith(
                INLINE_TOKEN_UTI_PREFIX
            )
            stored = placeholder if token else shown
            # `body` is trimmed. Before its first character the runs can hold
            # whitespace it lacks, and after its last one too.
            if not token and position == 0 and not out:
                stored = shown = stored.lstrip()
                if not stored:
                    continue
            # Paragraph breaks sit between runs and belong to neither. A run
            # can itself start with a "\n": a soft line break.
            while body.startswith("\n", position) and not (stored[:1] == "\n" and body.startswith(stored, position)):
                out.append("\n")
                position += 1
            if not body.startswith(stored, position):
                trimmed = stored.rstrip()
                if token or body[position:] != trimmed:
                    return body
                stored = shown = trimmed
                if not stored:
                    continue
            out.append(shown)
            position += len(stored)
    return "".join(out) + body[position:]


def emit_note(note: dict, wrap: int = 0) -> None:
    print(C.bold(safe_display(note["title"])))
    folder = safe_display(note.get("folder") or "-")
    modified = safe_display(note.get("modified") or "-")
    meta = f'ID {note["id"]}  Folder {folder}  Modified {modified}'
    print(C.dim(meta))
    if note.get("tags"):
        print(C.dim("Tags: " + ", ".join(safe_display(tag) for tag in note["tags"])))
    if note.get("links"):
        print(C.dim("Links: " + ", ".join(safe_display(link.get("url", "")) for link in note["links"])))
    print()
    body = _body_with_token_text(note)
    print(_maybe_wrap(safe_display(body), wrap) if body else C.dim("(No decoded body text.)"))
    if note.get("attachments"):
        print()
        print(C.bold("Attachments"))
        emit_table(note["attachments"], attachment_columns())


def emit_smart_folders(folders: list[dict]) -> None:
    if not folders:
        print(C.dim("No smart folders."))
        return
    for folder in folders:
        print(C.bold(safe_display(folder["name"])) + C.dim(f'  ({folder.get("noteCount", 0)} notes)'))
        match = folder.get("match")
        filters = folder.get("filters") or []
        if match:
            print(C.dim(f"  match: {match}"))
        for filt in filters:
            print(f"  - {safe_display(_describe_filter(filt))}")
        print()


def _describe_filter(filt: dict) -> str:
    if "raw" in filt:
        return f"raw: {filt['raw']}"
    parts = [str(filt.get("type", "?"))]
    if filt.get("excluded"):
        parts.insert(0, "exclude")
    for key in ("value", "name", "from", "to"):
        if key in filt and filt[key] is not None:
            parts.append(f"{key}={filt[key]}")
    return " ".join(parts)


def emit_folder_tree(tree: list[dict], depth: int = 0) -> None:
    # Iterative DFS so a deep folder chain cannot blow the Python stack.
    stack: list[tuple[dict, int]] = [(folder, depth) for folder in reversed(tree)]
    while stack:
        folder, level = stack.pop()
        indent = "  " * level
        marker = "•" if folder.get("kind") == "folder" else "◇"
        print(f"{indent}{marker} {safe_display(folder['name'])} " + C.dim(f"({folder.get('noteCount', 0)})"))
        children = folder.get("children") or []
        stack.extend((child, level + 1) for child in reversed(children))


def emit_stats(data: dict) -> None:
    for key, value in data.items():
        print(f"{key}: {safe_display(value)}")


def emit_capabilities(data: dict) -> None:
    available = data.get("available")
    print(
        C.green("Core deep writes available")
        if available
        else C.yellow("Core deep writes unavailable")
    )
    for key in ("frameworkLoaded", "contextInitialized", "bootstrapPath", "reason", "error"):
        if key in data and data[key] is not None:
            print(f"  {key}: {safe_display(data[key])}")
    features = data.get("features")
    if isinstance(features, dict):
        print(C.bold("Features:"))
        for name, info in features.items():
            if not isinstance(info, dict):
                continue
            state = "available" if info.get("available") is True else "unavailable"
            reason = info.get("reason")
            detail = f" ({safe_display(reason)})" if reason else ""
            print(f"  {safe_display(name)}: {state}{detail}")


def _body_without_title_line(body: str, title: str) -> str:
    """Drop the body's first line when it repeats the export heading.

    Notes takes a note's title from its first line, so the body starts with
    the title again: as ``# title`` when that line has the Title style, or as
    plain text otherwise.
    """
    first = re.match(r"([^\r\n]*)(\r\n|\r|\n|$)", body)
    if not title or first is None or first.group(1) not in (f"# {title}", title):
        return body
    rest = body[first.end():]
    blank = re.match(r"\r\n|\r|\n", rest)
    return rest[blank.end():] if blank else rest


def render_markdown_export(notes: list[dict], *, header: bool = True) -> str:
    """Each note as a title and its Markdown, with its ID, folder, and dates in between."""
    chunks = []
    for note in notes:
        lines = [f"# {safe_display(note['title'])}"]
        if header:
            lines += [
                "",
                f"- ID: {note['id']}",
                f"- Folder: {safe_display(note.get('folder') or '')}",
                f"- Modified: {safe_display(note.get('modified') or '')}",
            ]
            if note.get("attachments"):
                lines.append(f"- Attachments: {len(note['attachments'])}")
        body = _body_without_title_line(
            note.get("markdown") or note.get("body") or "", note.get("title") or ""
        )
        lines.extend(["", safe_display(body)])
        chunks.append("\n".join(lines))
    return "\n\n---\n\n".join(chunks) + ("\n" if chunks else "")


def emit_doctor_summary(data: dict) -> None:
    host = data["capabilityHost"]
    labels = {True: "yes", False: "no", None: "unknown"}
    print(f"Store schema: {data['status']}")
    print(f"Ready for reads: {labels[host['ready']]}")
    print(f"Fully ready: {labels[host['fullReady']]}")
    from .permissions import notes_data_label

    print(f"Notes data: {notes_data_label(host['permissions']['fullDiskAccess'], host.get('fullDiskAccessScope'))}")
    for key, name in (
        ("automation", "Notes Automation"),
        ("speechRecognition", "Speech Recognition"),
    ):
        print(f"{name}: {labels[host['permissions'][key]]}")
    if host.get("hint"):
        print(f"Hint: {host['hint']}")


def emit_doctor(data: dict) -> None:
    store = data["store"]
    print(C.bold("NotesCTL Doctor"))
    print(f"Store: {store['path']}")
    print(f"Readable: {store['readable']}")
    print(f"Schema: {'ok' if store['schemaOk'] else 'error'}")
    print(f"Notes.app: {'found' if data['notesApp']['exists'] else 'missing'}")
    helpers = data.get("helpers", {})
    for name, info in helpers.items():
        state = "installed" if info.get("installed") else "missing"
        print(f"Helper {name}: {state}")
        build = info.get("build")
        if isinstance(build, dict) and build.get("reason"):
            print(f"  Build reason: {safe_display(build['reason'])}")
        if not info.get("installed") and info.get("hint"):
            print(f"  {safe_display(info['hint'])}")
    helper_build = data.get("helperBuild")
    if isinstance(helper_build, dict):
        toolchain = helper_build.get("toolchain")
        if isinstance(toolchain, dict):
            selection = toolchain.get("selection")
            selected = toolchain.get("selected")
            details: list[str] = []
            if isinstance(selected, dict):
                for key in ("xcodeVersion", "sdkVersion"):
                    value = selected.get(key)
                    if value:
                        details.append(safe_display(value))
            suffix = f" ({', '.join(details)})" if details else ""
            print(f"PaperKit toolchain: {safe_display(selection or 'unknown')}{suffix}")
    caps = data.get("privateCapabilities", {})
    print(f"Core deep writes: {'available' if caps.get('available') else 'unavailable'}")
    host = data.get("capabilityHost")
    if isinstance(host, dict):
        permissions = host.get("permissions")
        if isinstance(permissions, dict):
            scope = {"folders": " (Choose Folders: Notes folder)", "full": " (all files)"}.get(
                permissions.get("fullDiskAccessScope"), ""
            )
            print(
                "Capability Host Full Disk Access: "
                f"{safe_display(permissions.get('fullDiskAccess') or 'unknown')}{scope}"
            )
        if host.get("hint"):
            print(f"  {safe_display(host['hint'])}")


if __name__ == "__main__":
    raise SystemExit(main())
