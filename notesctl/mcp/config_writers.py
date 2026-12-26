"""Atomic JSON/TOML merges for MCP client config files.

Writers back the file up (``.bak``, then ``.bak.1``, ``.bak.2``: an existing backup is never
overwritten), write a sibling temp file, and ``os.replace`` into place. A JSON file that needs
comments or trailing commas stripped to parse (JSONC) is never rewritten: the caller gets an
error with the entry to paste by hand. The TOML writer only replaces or appends the
``[mcp_servers.notesctl]`` table so unrelated tables and their comments keep their order.
"""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from . import SERVER_NAME

# A top-level `key = ...` line inside a TOML table: a bare, "basic", or 'literal' key.
_TOML_KEY = re.compile(r"""\s*(?:"([^"\\]*)"|'([^']*)'|([A-Za-z0-9_-]+))\s*=""")


def _read_text(path: Path) -> str:
    """A config file's text. A UTF-8 byte order mark, which some editors add, is dropped."""

    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8 text: {exc}") from exc


def read_json_object(path: Path) -> dict[str, Any]:
    return _read_json_object(path)[0]


def _read_json_object(path: Path) -> tuple[dict[str, Any], bool]:
    """Return the object and whether JSONC comments or trailing commas had to be stripped to parse it."""

    if not path.exists():
        return {}, False
    text = _read_text(path)
    if not text.strip():  # Antigravity leaves its config as an empty file until a server is added.
        return {}, False
    relaxed = False
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        try:
            payload = json.loads(loads_jsonc(text))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} is not valid JSON: {exc}") from exc
        relaxed = True
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return payload, relaxed


def loads_jsonc(text: str) -> str:
    """Strip ``//`` and ``/* */`` comments plus trailing commas for JSONC files."""

    result: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False
    while i < n:
        ch = text[i]
        if in_string:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            continue
        result.append(ch)
        i += 1
    return _drop_trailing_commas("".join(result))


def _drop_trailing_commas(text: str) -> str:
    """Remove a comma that comes right before ``}`` or ``]``, leaving commas inside strings alone."""

    result: list[str] = []
    in_string = False
    escaped = False
    for index, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "," and text[index + 1 :].lstrip()[:1] in ("}", "]"):
            continue
        result.append(ch)
    return "".join(result)


def dump_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def unified_diff(before: str, after: str, *, from_path: str, to_path: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=from_path,
            tofile=to_path,
        )
    )


def _backup(path: Path, suffix: str) -> Path:
    """Copy ``path`` to the first free ``<name><suffix>``, ``<name><suffix>.1``, ... and return it.

    An existing backup is never overwritten, so the file as it was before NotesCTL's first write
    survives later writes. When the newest backup already holds these exact bytes, it is reused.
    """

    stem = path.name + suffix
    pattern = re.compile(re.escape(stem) + r"(?:\.([1-9]\d*))?")
    numbers = [
        int(match.group(1) or 0)
        for match in (pattern.fullmatch(item.name) for item in path.parent.iterdir())
        if match
    ]
    if numbers:
        newest = path.with_name(stem if max(numbers) == 0 else f"{stem}.{max(numbers)}")
        if newest.read_bytes() == path.read_bytes():
            return newest
        backup = path.with_name(f"{stem}.{max(numbers) + 1}")
    else:
        backup = path.with_name(stem)
    shutil.copy2(path, backup)
    return backup


def atomic_write_text(path: Path, text: str, *, backup_suffix: str | None = ".bak") -> Path | None:
    path = Path(path)
    # Write through a symlink (a config kept in a dotfiles repository) instead of replacing the link.
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = None
    if backup_suffix and path.exists():
        backup = _backup(path, backup_suffix)
    fd, temporary = tempfile.mkstemp(prefix=".notesctl-mcp.", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return backup


def merge_json_server(
    path: Path,
    *,
    root_key: str,
    entry: dict[str, Any],
    server_name: str = SERVER_NAME,
    backup_suffix: str | None = ".bak",
    dry_run: bool = False,
    keep_other_keys: bool = True,
    drop_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Write ``entry`` as the server, updating an existing entry in place so keys ``entry`` does
    not name (``env``, for example) stay as the user set them, except ``drop_keys``.
    ``keep_other_keys=False`` replaces it.

    Raises ValueError, changing nothing, when ``root_key`` holds something other than an object,
    or when the file has JSONC comments or trailing commas and the entry is not already there.
    """

    before = _read_text(path) if path.exists() else ""
    payload, relaxed = _read_json_object(path) if path.exists() else ({}, False)
    servers = payload.get(root_key)
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError(f'{path}: "{root_key}" is not a JSON object. Fix it by hand, then try again.')
    previous = servers.get(server_name)
    kept = previous if keep_other_keys and isinstance(previous, dict) else {}
    server = {**{key: value for key, value in kept.items() if key not in drop_keys}, **entry}
    if relaxed and previous != server:
        snippet = json.dumps({server_name: server}, indent=2, ensure_ascii=False)
        raise ValueError(
            f"{path} has comments or trailing commas, so NotesCTL will not rewrite it (they would be lost). "
            f'Add this inside "{root_key}" yourself:\n{snippet}'
        )
    servers[server_name] = server
    payload[root_key] = servers
    after = before if relaxed else dump_json(payload)
    backup = None
    if not dry_run and before != after:
        backup = atomic_write_text(path, after, backup_suffix=backup_suffix)
    return {
        "path": str(path),
        "rootKey": root_key,
        "backup": str(backup) if backup else None,
        "written": not dry_run,
        "changed": before != after,
        "idempotent": previous == server,
        "diff": unified_diff(before, after, from_path=str(path), to_path=str(path)),
        "server": servers[server_name],
    }


def remove_json_server(
    path: Path,
    *,
    root_key: str,
    server_name: str = SERVER_NAME,
    backup_suffix: str | None = ".bak",
    dry_run: bool = False,
) -> dict[str, Any]:
    if not path.exists():
        return {
            "path": str(path),
            "written": False,
            "changed": False,
            "note": "config file does not exist",
        }
    before = _read_text(path)
    payload, relaxed = _read_json_object(path)
    servers = payload.get(root_key)
    if not isinstance(servers, dict) or server_name not in servers:
        return {
            "path": str(path),
            "written": False,
            "changed": False,
            "note": f"{server_name} was not configured",
        }
    if relaxed:
        raise ValueError(
            f"{path} has comments or trailing commas, so NotesCTL will not rewrite it (they would be lost). "
            f'Delete the "{server_name}" entry inside "{root_key}" yourself.'
        )
    del servers[server_name]
    payload[root_key] = servers
    after = dump_json(payload)
    backup = None
    if not dry_run:
        backup = atomic_write_text(path, after, backup_suffix=backup_suffix)
    return {
        "path": str(path),
        "backup": str(backup) if backup else None,
        "written": not dry_run,
        "changed": True,
        "diff": unified_diff(before, after, from_path=str(path), to_path=str(path)),
    }


def read_json_server(
    path: Path, *, root_key: str, server_name: str = SERVER_NAME, strict: bool = False
) -> dict[str, Any] | None:
    """The configured server entry, or None. An unreadable file reads as None unless ``strict``, which raises."""

    if not path.exists():
        return None
    try:
        payload = read_json_object(path)
    except (OSError, ValueError):
        if strict:
            raise
        return None
    servers = payload.get(root_key)
    if not isinstance(servers, dict):
        return None
    server = servers.get(server_name)
    return server if isinstance(server, dict) else None


def _toml_header_path(line: str) -> tuple[str, ...] | None:
    """The key path of a ``[table]`` or ``[[array]]`` header, parsed by TOML's own rules; None when malformed."""

    import tomllib

    try:
        node: Any = tomllib.loads(line.strip())
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        path.append(key)
        if isinstance(node, list):  # [[array.of.tables]]
            node = node[-1] if node else None
    return tuple(path) or None


def _toml_line_state(line: str, string: str | None, depth: int) -> tuple[str | None, int]:
    """Scan one TOML line and return the multi-line string and bracket depth still open after it.

    ``string`` is the open multi-line string delimiter carried from the previous line, and
    ``depth`` the count of open ``[``/``{``. Quoted text and comments are skipped.
    """

    i, n = 0, len(line)
    while i < n:
        if string is not None:
            if string == '"""' and line[i] == "\\":
                i += 2
            elif line.startswith(string, i):
                i += 3
                while i < n and line[i] == string[0]:  # up to two quotes end the content itself
                    i += 1
                string = None
            else:
                i += 1
            continue
        char = line[i]
        if char == "#":
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            string = line[i : i + 3]
            i += 3
        elif char in "\"'":
            i += 1
            while i < n and line[i] != char:
                i += 2 if char == '"' and line[i] == "\\" else 1
            i += 1
        else:
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth = max(depth - 1, 0)
            i += 1
    return string, depth


def _toml_lines(text: str) -> list[str]:
    """``text`` split after each newline. ``str.splitlines`` also splits at characters such as
    U+2028, which TOML allows inside a string."""

    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _split_toml_blocks(text: str) -> list[tuple[tuple[str, ...] | None, str]]:
    """Split TOML text at table headers into ``(key path, text)`` blocks; the preamble has no path.

    Every line that starts with ``[`` outside a multi-line string or array starts a block, even a
    header this module cannot parse (its path is None), so it never merges into the block above it.
    """

    if not text:
        return []
    blocks: list[tuple[tuple[str, ...] | None, list[str]]] = []
    current_path: tuple[str, ...] | None = None
    current: list[str] = []
    string: str | None = None
    depth = 0
    for line in _toml_lines(text):
        if string is None and depth == 0 and line.lstrip().startswith("["):
            if current:
                blocks.append((current_path, current))
            current_path = _toml_header_path(line)
            current = [line]
            continue
        current.append(line)
        string, depth = _toml_line_state(line, string, depth)
    if current:
        blocks.append((current_path, current))
    return [(path, "".join(body)) for path, body in blocks]


def _table_path(table: str) -> tuple[str, ...]:
    return tuple(table.split("."))


def _belongs_to_table(path: tuple[str, ...] | None, table: tuple[str, ...]) -> bool:
    return path is not None and path[: len(table)] == table


def _leading_comment_of_next(block: str) -> str:
    """The comment lines at the end of ``block`` that sit directly above the next table's header.

    They describe that next table, so they stay when ``block`` is removed or replaced.
    """

    lines = _toml_lines(block)
    outside: list[bool] = []  # whether each line starts outside a multi-line string or array
    string: str | None = None
    depth = 0
    for line in lines:
        outside.append(string is None and depth == 0)
        string, depth = _toml_line_state(line, string, depth)
    start = len(lines)
    while start > 1 and outside[start - 1] and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    return "".join(lines[start:])


def _drop_table(
    blocks: list[tuple[tuple[str, ...] | None, str]], table: tuple[str, ...]
) -> tuple[list[tuple[tuple[str, ...] | None, str]], int | None]:
    """``blocks`` without ``table`` and its subtables, and the index where the first one was.

    Comment lines directly above a table that follows a dropped block are kept.
    """

    kept: list[tuple[tuple[str, ...] | None, str]] = []
    position: int | None = None
    for index, (name, block) in enumerate(blocks):
        if not _belongs_to_table(name, table):
            kept.append((name, block))
            continue
        if position is None:
            position = len(kept)
        if index + 1 < len(blocks) and not _belongs_to_table(blocks[index + 1][0], table):
            kept.append((None, _leading_comment_of_next(block)))
    return kept, position


def _toml_string(value: str) -> str:
    """``value`` as a TOML basic string. JSON's rules fit, except that TOML refuses surrogate-pair
    escapes, so characters such as emoji stay as they are, and refuses a raw DEL."""

    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_strings(values: list[str]) -> str:
    return f"[{', '.join(map(_toml_string, values))}]"


def render_notesctl_toml_table(
    command: str,
    args: list[str],
    *,
    table: str = f"mcp_servers.{SERVER_NAME}",
) -> str:
    return (
        f"[{table}]\n"
        f"command = {_toml_string(command)}\n"
        f"args = {_toml_strings(args)}\n"
    )


def upsert_toml_table(text: str, table: str, body: str) -> str:
    """Replace or append ``table`` (and nested ``table.*``) without reordering others."""

    if not body.endswith("\n"):
        body = body + "\n"
    if not text.strip():
        return body
    path = _table_path(table)
    kept, insert_at = _drop_table(_split_toml_blocks(text), path)
    rendered = body
    if insert_at is None:
        pieces = [block for _name, block in kept]
        if pieces and not pieces[-1].endswith("\n"):
            pieces[-1] += "\n"
        if pieces and not pieces[-1].endswith("\n\n") and pieces[-1].strip():
            if not pieces[-1].endswith("\n\n"):
                pieces.append("\n")
        pieces.append(rendered)
        return "".join(pieces)
    if insert_at < len(kept):
        rendered += "\n"  # keep a blank line before the table (or its comment) that follows
    kept.insert(insert_at, (path, rendered))
    return "".join(block for _name, block in kept)


def remove_toml_table(text: str, table: str) -> str:
    kept, _position = _drop_table(_split_toml_blocks(text), _table_path(table))
    return "".join(block for _name, block in kept)


def set_toml_table_keys(text: str, table: str, values: dict[str, str]) -> str | None:
    """Rewrite the ``key = value`` lines of ``[table]`` in place, keeping its other keys, comments, and subtables.

    ``values`` maps bare keys to rendered TOML values; a key the table lacks is added under its
    header. Returns None when ``text`` has no ``[table]`` header.
    """

    blocks = _split_toml_blocks(text)
    path = _table_path(table)
    position = next((index for index, (name, _block) in enumerate(blocks) if name == path), None)
    if position is None:
        return None
    header, *lines = _toml_lines(blocks[position][1])
    pending = dict(values)
    kept: list[str] = []
    string: str | None = None
    depth = 0
    replacing = False
    for line in lines:
        if string is None and depth == 0:
            match = _TOML_KEY.match(line)
            key = next((group for group in match.groups() if group is not None), None) if match else None
            replacing = key is not None and key in pending
            if replacing:
                kept.append(f"{key} = {pending.pop(key)}\n")
        string, depth = _toml_line_state(line, string, depth)
        if not replacing:
            kept.append(line)
    if not header.endswith("\n"):
        header += "\n"
    added = [f"{key} = {value}\n" for key, value in pending.items()]
    blocks[position] = (path, "".join([header, *added, *kept]))
    return "".join(block for _name, block in blocks)


def merge_toml_server(
    path: Path,
    *,
    command: str,
    args: list[str],
    server_name: str = SERVER_NAME,
    backup_suffix: str | None = ".bak",
    dry_run: bool = False,
    keep_other_keys: bool = True,
) -> dict[str, Any]:
    """Write ``[mcp_servers.<name>]``. When the table exists, only its ``command`` and ``args`` lines
    are rewritten, so ``env`` and other keys and subtables stay as the user set them;
    ``keep_other_keys=False`` replaces the whole table."""

    import tomllib

    table = f"mcp_servers.{server_name}"
    before = _read_text(path) if path.exists() else ""
    try:
        tomllib.loads(before)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path} is not valid TOML: {exc}") from exc
    after = None
    if keep_other_keys:
        after = set_toml_table_keys(before, table, {"command": _toml_string(command), "args": _toml_strings(args)})
    if after is None:
        after = upsert_toml_table(before, table, render_notesctl_toml_table(command, args, table=table))
    parsed = tomllib.loads(after)
    servers = parsed.get("mcp_servers")
    if not isinstance(servers, dict) or server_name not in servers:
        raise ValueError(f"TOML merge did not produce [{table}]")
    backup = None
    if not dry_run and before != after:
        backup = atomic_write_text(path, after, backup_suffix=backup_suffix)
    return {
        "path": str(path),
        "backup": str(backup) if backup else None,
        "written": not dry_run,
        "changed": before != after,
        "diff": unified_diff(before, after, from_path=str(path), to_path=str(path)),
        "server": servers[server_name],
        "toml": after,
    }


def read_toml_server(path: Path, *, server_name: str = SERVER_NAME, strict: bool = False) -> dict[str, Any] | None:
    """The configured server table, or None. An unreadable file reads as None unless ``strict``, which raises."""

    import tomllib

    if not path.exists():
        return None
    try:
        payload = tomllib.loads(_read_text(path))
    except (OSError, ValueError) as exc:
        if not strict:
            return None
        if isinstance(exc, tomllib.TOMLDecodeError):
            raise ValueError(f"{path} is not valid TOML: {exc}") from exc
        raise
    servers = payload.get("mcp_servers")
    if not isinstance(servers, dict):
        return None
    server = servers.get(server_name)
    return server if isinstance(server, dict) else None


def remove_toml_server(
    path: Path,
    *,
    server_name: str = SERVER_NAME,
    backup_suffix: str | None = ".bak",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove ``[mcp_servers.<name>]``. TOML also allows an entry as dotted keys or an inline table,
    which this module does not edit: that raises, with the file untouched, instead of reporting a removal."""

    import tomllib

    if not path.exists():
        return {"path": str(path), "written": False, "changed": False}
    before = _read_text(path)
    after = remove_toml_table(before, f"mcp_servers.{server_name}")
    servers = tomllib.loads(after).get("mcp_servers")
    if isinstance(servers, dict) and server_name in servers:
        raise ValueError(
            f"{path} has the {server_name} entry in a form NotesCTL does not edit, so nothing was changed. "
            f"Delete the {server_name} entry under mcp_servers yourself."
        )
    backup = None
    if not dry_run and before != after:
        backup = atomic_write_text(path, after, backup_suffix=backup_suffix)
    return {
        "path": str(path),
        "backup": str(backup) if backup else None,
        "written": (not dry_run) and before != after,
        "changed": before != after,
        "diff": unified_diff(before, after, from_path=str(path), to_path=str(path)),
    }


def configured_entry_from_file(
    path: Path,
    *,
    root_key: str | None,
    kind: str,
) -> dict[str, Any] | None:
    if kind == "toml":
        return read_toml_server(path)
    if root_key is None:
        return None
    return read_json_server(path, root_key=root_key)

