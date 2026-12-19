"""Absolute NotesCTL launcher used in every MCP client config.

GUI hosts such as Claude Desktop start servers with a minimal PATH, so configs
never store a bare ``python`` / ``python3`` interpreter. The installed
``notesctl`` launcher already pins its interpreter.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
import shutil
import sys

from . import SERVER_NAME
from .clients import RENAMED_CLIENTS

LAUNCHER_ENV = "NOTESCTL_MCP_LAUNCHER"
SERVE_SUBCOMMAND = "mcp"
SERVE_ACTION = "serve"
_SHELL_SAFE = re.compile(r"^[A-Za-z0-9_./:@%+=,-]+$")


def launcher_path() -> Path:
    """Return the absolute ``notesctl`` launcher every client should exec."""

    override = os.environ.get(LAUNCHER_ENV, "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            path = path.resolve()
        return _validated_launcher(path)

    running = None
    if sys.argv and sys.argv[0]:
        candidate = Path(sys.argv[0]).expanduser()
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved.name == "notesctl":
            running = resolved
    if running is not None and _is_usable_launcher(running):
        return _validated_launcher(running)

    from ..permissions import cli_path as installed_cli_path

    installed = installed_cli_path()
    if installed is not None:
        return _validated_launcher(installed)

    found = shutil.which("notesctl")
    if found:
        return _validated_launcher(Path(found))

    raise FileNotFoundError(
        "cannot locate the notesctl launcher; reinstall with ./install.sh "
        f"or set {LAUNCHER_ENV} to an absolute path"
    )


def _is_usable_launcher(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _validated_launcher(path: Path) -> Path:
    resolved = path if path.is_absolute() else path.resolve()
    try:
        resolved = resolved.resolve()
    except OSError:
        pass
    if resolved.name.lower().startswith("python"):
        raise ValueError(
            f"MCP configs must use the notesctl launcher, not {resolved}"
        )
    if not resolved.is_absolute():
        raise ValueError(f"MCP launcher must be an absolute path, not {resolved}")
    if "\x00" in str(resolved) or "\n" in str(resolved) or "\r" in str(resolved):
        raise ValueError("MCP launcher path contains invalid characters")
    return resolved


def serve_args(client_id: str) -> list[str]:
    if not client_id or not isinstance(client_id, str):
        raise ValueError("client id is required")
    return [SERVE_SUBCOMMAND, SERVE_ACTION, "--client", client_id]


def server_command(client_id: str, *, launcher: Path | None = None) -> tuple[str, list[str]]:
    path = str(launcher if launcher is not None else launcher_path())
    return path, serve_args(client_id)


def server_entry(client_id: str, *, launcher: Path | None = None) -> dict[str, object]:
    command, args = server_command(client_id, launcher=launcher)
    return {"command": command, "args": args}


def grok_build_config_json(launcher: str) -> str:
    """Compact JSON Grok Build's install link must decode to, byte-for-byte.

    The args array has no spaces after commas; object keys keep a space after
    each colon. ``json.dumps`` would insert spaces inside the array.
    """

    encoded_command = json.dumps(launcher, ensure_ascii=False)
    return (
        '{"command": ' + encoded_command + ', "args": ["mcp","serve","--client","grok-build"]}'
    )


def grok_build_deeplink(launcher: str) -> str:
    """Grok Build's install link. The app still answers to cursor:// and Cursor's extension name."""

    import base64

    encoded = base64.b64encode(grok_build_config_json(launcher).encode("utf-8")).decode(
        "ascii"
    )
    return (
        "cursor://anysphere.cursor-deeplink/mcp/install"
        f"?name={SERVER_NAME}&config={encoded}"
    )


def shell_quote(value: str) -> str:
    if _SHELL_SAFE.fullmatch(value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def claude_add_argv(launcher: str, *, client_id: str = "claude-code") -> list[str]:
    command, args = server_command(client_id, launcher=Path(launcher))
    return [
        "claude",
        "mcp",
        "add",
        "--scope",
        "user",
        "--transport",
        "stdio",
        SERVER_NAME,
        "--",
        command,
        *args,
    ]


def claude_add_command(launcher: str, *, client_id: str = "claude-code") -> str:
    return " ".join(shell_quote(item) for item in claude_add_argv(launcher, client_id=client_id))


def claude_remove_argv() -> list[str]:
    return ["claude", "mcp", "remove", "--scope", "user", SERVER_NAME]


def claude_get_argv() -> list[str]:
    return ["claude", "mcp", "get", SERVER_NAME]


def codex_add_argv(launcher: str, *, client_id: str = "codex") -> list[str]:
    command, args = server_command(client_id, launcher=Path(launcher))
    return ["codex", "mcp", "add", SERVER_NAME, "--", command, *args]


def codex_add_command(launcher: str, *, client_id: str = "codex") -> str:
    return " ".join(shell_quote(item) for item in codex_add_argv(launcher, client_id=client_id))


def codex_remove_argv() -> list[str]:
    return ["codex", "mcp", "remove", SERVER_NAME]


def codex_get_argv() -> list[str]:
    return ["codex", "mcp", "get", SERVER_NAME]


def same_command(configured: object, expected_command: str, expected_args: list[str]) -> bool:
    """Whether an entry runs this launcher with the required args first; flags after them, such as --verbose, are the user's."""

    if not isinstance(configured, dict):
        return False
    command = configured.get("command")
    args = configured.get("args")
    if isinstance(command, list) and command:
        command, args = command[0], list(command[1:]) + list(args or [])
    if command != expected_command:
        return False
    # An entry written before the app was renamed still runs the same server.
    current = [RENAMED_CLIENTS.get(item, item) if isinstance(item, str) else item for item in args or []]
    return current[: len(expected_args)] == list(expected_args)


def extra_serve_args(args: list[str]) -> list[str]:
    """The flags a user added to a ``mcp serve`` entry (--verbose, say), without the ``--client`` pair NotesCTL writes."""

    if list(args[:2]) != [SERVE_SUBCOMMAND, SERVE_ACTION]:
        return []
    extras: list[str] = []
    rest = iter(args[2:])
    for item in rest:
        if item == "--client":
            next(rest, None)
        elif not item.startswith("--client="):
            extras.append(item)
    return extras
